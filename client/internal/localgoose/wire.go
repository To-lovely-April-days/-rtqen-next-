package localgoose

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"golang.org/x/net/websocket"
)

const (
	maxFrame   = 1 << 20  // 线上一帧最多这么大
	maxACP     = 16 << 20 // 一条对话消息最多这么大
	pieceChars = 131072   // 长消息切成每段最多这么多个字符
	queueMax   = 32 << 20 // 每个方向最多攒这么多，满了就停读，让 TCP 自己堵住
)

// inFrame 是后端发来的一条。各种消息的字段放在一起，用哪几个看 Ch 和 T。
type inFrame struct {
	Ch string `json:"ch"`
	T  string `json:"t"`
	ID string `json:"id"`
	// acp
	D    *string `json:"d"`
	More bool    `json:"more"`
	// ctl
	LinkID    string  `json:"linkId"`
	LinkToken string  `json:"linkToken"`
	Model     model   `json:"model"`
	Code      string  `json:"code"`
	Message   string  `json:"message"`
	Path      *string `json:"path"` // folder 和 file/put 都用
	// file
	Files []wantFile `json:"files"`
	Text  string     `json:"text"`
}

type model struct {
	Provider     string `json:"provider"`
	Name         string `json:"name"`
	ContextLimit int64  `json:"contextLimit"`
}

type welcome struct {
	LinkID, LinkToken string
	Model             model
}

type acpFrame struct {
	Ch   string `json:"ch"`
	D    string `json:"d"`
	More bool   `json:"more,omitempty"`
}

func encode(v any) []byte {
	var b bytes.Buffer
	e := json.NewEncoder(&b)
	e.SetEscapeHTML(false)
	e.Encode(v)
	return bytes.TrimRight(b.Bytes(), "\n")
}

func ctl(t string, more map[string]any) []byte {
	m := map[string]any{"ch": "ctl", "t": t}
	for k, v := range more {
		m[k] = v
	}
	return encode(m)
}

// pieces 把一条消息切成几段，按字符切，不会切断一个字。
func pieces(msg string, size int) []string {
	var out []string
	for {
		cut, n := 0, 0
		for cut < len(msg) && n < size {
			_, w := utf8.DecodeRuneInString(msg[cut:])
			cut += w
			n++
		}
		out = append(out, msg[:cut])
		if msg = msg[cut:]; msg == "" {
			return out
		}
	}
}

// joiner 把几段拼回一条。
type joiner struct{ buf strings.Builder }

var errTooBig = errors.New("一条消息超过了 16 MB")

func (j *joiner) add(d string, more bool) (msg string, done bool, err error) {
	if j.buf.Len()+len(d) > maxACP {
		return "", false, errTooBig
	}
	j.buf.WriteString(d)
	if more {
		return "", false, nil
	}
	msg = j.buf.String()
	j.buf = strings.Builder{}
	return msg, true, nil
}

// queue 是一头放、一头取的队。放满了，放的一方就等着（于是不再从网上读）。
type queue struct {
	mu     sync.Mutex
	cond   *sync.Cond
	items  [][]byte
	size   int
	max    int
	urgent [][]byte // 先发的（ctl）；不算在 max 里
	closed bool     // 不收新的了
	drop   bool     // 剩下的也不要了
}

func newQueue(max int) *queue {
	q := &queue{max: max}
	q.cond = sync.NewCond(&q.mu)
	return q
}

func (q *queue) push(b []byte) bool {
	q.mu.Lock()
	defer q.mu.Unlock()
	for !q.closed && q.size > 0 && q.size+len(b) > q.max {
		q.cond.Wait()
	}
	if q.closed {
		return false
	}
	q.items = append(q.items, b)
	q.size += len(b)
	q.cond.Broadcast()
	return true
}

// first 插到前面去，不等。
func (q *queue) first(b []byte) {
	q.mu.Lock()
	defer q.mu.Unlock()
	if !q.closed {
		q.urgent = append(q.urgent, b)
		q.cond.Broadcast()
	}
}

func (q *queue) pop() ([]byte, bool) {
	q.mu.Lock()
	defer q.mu.Unlock()
	for {
		if len(q.urgent) > 0 {
			b := q.urgent[0]
			q.urgent = q.urgent[1:]
			return b, true
		}
		if len(q.items) > 0 && !q.drop {
			b := q.items[0]
			q.items[0] = nil
			q.items = q.items[1:]
			q.size -= len(b)
			q.cond.Broadcast()
			return b, true
		}
		if q.closed {
			return nil, false
		}
		q.cond.Wait()
	}
}

// close 不再收新的，排着的也不要了，只把 last 和已经插队的交完。
func (q *queue) close(last []byte) {
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.closed {
		return
	}
	q.closed, q.drop, q.items = true, true, nil
	if last != nil {
		q.urgent = append(q.urgent, last)
	}
	q.cond.Broadcast()
}

// ---- WebSocket ----

// errNotText 线上只许有文本帧。
var errNotText = errors.New("收到的不是文字")

var textCodec = websocket.Codec{
	Unmarshal: func(data []byte, kind byte, v any) error {
		if kind != websocket.TextFrame {
			return errNotText
		}
		*v.(*[]byte) = data
		return nil
	},
}

func recvText(ws *websocket.Conn) ([]byte, error) {
	var b []byte
	err := textCodec.Receive(ws, &b)
	return b, err
}

func sendText(ws *websocket.Conn, b []byte) error { return websocket.Message.Send(ws, string(b)) }

// statusConn 顺手看一眼对面握手时回了几号：websocket 包只说「不对」，不说是几号。
type statusConn struct {
	net.Conn
	head []byte
}

func (c *statusConn) Read(b []byte) (int, error) {
	n, err := c.Conn.Read(b)
	if want := 32 - len(c.head); want > 0 {
		c.head = append(c.head, b[:min(n, want)]...)
	}
	return n, err
}

func (c *statusConn) status() int {
	line, _, _ := bufio.NewReader(bytes.NewReader(c.head)).ReadLine()
	if parts := strings.Fields(string(line)); len(parts) >= 2 {
		n, _ := strconv.Atoi(parts[1])
		return n
	}
	return 0
}

// openWS 在一条连好的连接上握手。不成的话返回对面回了几号（没回就是 0）。出错的话里不带地址（goose 的地址里有密钥）。
func openWS(ctx context.Context, conn net.Conn, url, origin string, header http.Header) (*websocket.Conn, int, error) {
	cfg, err := websocket.NewConfig(url, origin)
	if err != nil {
		conn.Close()
		return nil, 0, errors.New("地址不对")
	}
	for k, v := range header {
		cfg.Header[k] = v
	}
	stop := context.AfterFunc(ctx, func() { conn.Close() })
	defer stop()
	conn.SetDeadline(time.Now().Add(20 * time.Second))
	sc := &statusConn{Conn: conn}
	ws, err := websocket.NewClient(cfg, sc)
	if err != nil {
		conn.Close()
		if ctx.Err() != nil {
			return nil, 0, ctx.Err()
		}
		code := sc.status()
		if errors.Is(err, io.EOF) {
			err = errors.New("对面把连接关了")
		}
		return nil, code, fmt.Errorf("握手没成（回了 %d）：%w", code, err)
	}
	conn.SetDeadline(time.Time{})
	return ws, http.StatusSwitchingProtocols, nil
}
