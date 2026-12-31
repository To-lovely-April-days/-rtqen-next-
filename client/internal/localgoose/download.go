package localgoose

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

const (
	stallAfter = 60 * time.Second // 这么久一个字节都没来就当断了，接着下
	giveUp     = 6                // 连着这么多次没下到东西就停下来说
)

// Source 是从哪下：能直连公司内网就直连，不能就走通道，由调用的人定。
type Source struct {
	Client          *http.Client
	Base            string
	Token, Terminal string
}

var errMismatch = errors.New("下载的程序核对不上，没有使用")

// fetcher 把 goose 弄到这台电脑上：下包（能接着下）、取出程序、核对、改名成正式的。
type fetcher struct {
	dir    string
	pin    *pin
	source func(context.Context) (Source, error)
	wait   time.Duration // 第一次重试前等多久；测试里调小
	done   atomic.Int64
	total  atomic.Int64
	logf   func(string, ...any)
}

func (f *fetcher) bin() string  { return filepath.Join(f.dir, f.pin.bin) }
func (f *fetcher) part() string { return filepath.Join(f.dir, "goose-"+f.pin.platform+".tgz.part") }

// ready 程序在不在、大小对不对。内容每次启动前再核对，见 verifyBin。
func (f *fetcher) ready() bool {
	st, err := os.Lstat(f.bin())
	return err == nil && st.Mode().IsRegular() && st.Size() == f.pin.size
}

// progress 下了多少、一共多少。还没问到一共多少时用压缩包该有的大小。
func (f *fetcher) progress() (done, total int64) {
	if done, total = f.done.Load(), f.total.Load(); total == 0 {
		total = f.pin.packed
		if st, err := os.Stat(f.part()); err == nil {
			done = st.Size()
		}
	}
	return min(done, total), total
}

// refused 是公司服务器明说不给，再试也没用。
type refused struct{ msg string }

func (e refused) Error() string { return e.msg }

func (f *fetcher) download(ctx context.Context) error {
	if err := os.MkdirAll(f.dir, 0o700); err != nil {
		return fmt.Errorf("下载的文件夹建不了：%s", explain(err))
	}
	wait := f.wait
	for tries := 0; ; {
		before := f.done.Load()
		full, err := f.once(ctx)
		if full {
			return nil
		}
		var no refused
		if ctx.Err() != nil {
			return ctx.Err()
		} else if errors.As(err, &no) {
			return err
		}
		if f.done.Load() > before { // 这次下到了一些，不算白试
			tries, wait = 0, f.wait
		}
		f.logf("本机助手：下载断了：%v", err)
		if tries++; tries >= giveUp {
			return errors.New("下载一直断，过一会儿再试。已经下好的留着，会接着下。")
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(wait):
		}
		wait = min(wait*2, 15*time.Second)
	}
}

// once 从现在有的地方接着下一次。返回 true 是下齐了。
func (f *fetcher) once(ctx context.Context) (bool, error) {
	src, err := f.source(ctx)
	if err != nil {
		return false, err
	}
	file, err := os.OpenFile(f.part(), os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return false, refused{"下载的文件写不了：" + explain(err)}
	}
	defer file.Close()
	have, err := file.Seek(0, io.SeekEnd)
	if err != nil {
		return false, err
	}
	if have > f.pin.size { // 压缩包不会比里面的程序还大
		if have = 0; file.Truncate(0) != nil {
			return false, refused{"下载的文件写不了"}
		}
	}
	f.done.Store(have)

	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	stall := time.AfterFunc(stallAfter, cancel)
	defer stall.Stop()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, src.Base+apiPrefix+"/package/"+Version+"/"+f.pin.platform, nil)
	if err != nil {
		return false, err
	}
	req.Header.Set("Authorization", "Bearer "+src.Token)
	if src.Terminal != "" {
		req.Header.Set("X-Terminal-Id", src.Terminal)
	}
	if have > 0 {
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-", have))
	}
	resp, err := src.Client.Do(req)
	if err != nil {
		return false, err
	}
	defer resp.Body.Close()
	total := int64(-1)
	switch {
	case resp.StatusCode == http.StatusOK: // 从头给的
		if have = 0; file.Truncate(0) != nil {
			return false, refused{"下载的文件写不了"}
		}
		total = resp.ContentLength
	case resp.StatusCode == http.StatusPartialContent && strings.HasPrefix(resp.Header.Get("Content-Range"), fmt.Sprintf("bytes %d-", have)):
		total = rangeTotal(resp.Header.Get("Content-Range"))
	case resp.StatusCode == http.StatusRequestedRangeNotSatisfiable:
		if n := rangeTotal(resp.Header.Get("Content-Range")); n > 0 && n == have {
			return true, nil // 上次就下齐了
		}
		file.Truncate(0)
		return false, errors.New("接不上，从头下")
	case resp.StatusCode == http.StatusPartialContent:
		file.Truncate(0)
		return false, errors.New("给的不是要的那一段，从头下")
	default:
		return false, sayRefused(resp)
	}
	if total > f.pin.size {
		return false, refused{errMismatch.Error()}
	}
	f.total.Store(max(total, 0))
	f.done.Store(have)
	if _, err := file.Seek(have, io.SeekStart); err != nil {
		return false, err
	}
	buf := make([]byte, 128<<10)
	for {
		n, err := resp.Body.Read(buf)
		if n > 0 {
			stall.Reset(stallAfter)
			if _, werr := file.Write(buf[:n]); werr != nil {
				return false, refused{"下载的文件写不了：" + explain(werr)}
			}
			if have += int64(n); have > f.pin.size {
				return false, refused{errMismatch.Error()}
			}
			f.done.Store(have)
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return false, err
		}
	}
	if total >= 0 && have != total {
		return false, io.ErrUnexpectedEOF
	}
	return true, nil
}

// rangeTotal 读 Content-Range 最后的总大小：「bytes 5-9/10」「bytes */10」「*/10」。
func rangeTotal(h string) int64 {
	_, t, ok := strings.Cut(h, "/")
	if n, err := strconv.ParseInt(strings.TrimSpace(t), 10, 64); ok && err == nil {
		return n
	}
	return -1
}

func sayRefused(resp *http.Response) error {
	if resp.StatusCode >= 500 || resp.StatusCode == http.StatusTooManyRequests {
		return fmt.Errorf("公司服务器回了 %d", resp.StatusCode)
	}
	var v struct{ Code, Message string }
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 16<<10))
	json.Unmarshal(raw, &v)
	switch {
	case v.Code != "" && v.Message != "":
		return refused{v.Message}
	case resp.StatusCode == http.StatusNotFound:
		return refused{"公司服务器还不支持本机助手，请联系管理员更新公司服务器"}
	}
	return refused{fmt.Sprintf("公司服务器不给下载（%d），请联系管理员", resp.StatusCode)}
}

// unpack 从包里只取那一个程序，边解边算；和钉死的一致才改名成正式的。不一致就全删掉。
func (f *fetcher) unpack(ctx context.Context) error {
	tmp := f.bin() + ".new"
	defer os.Remove(tmp)
	defer f.total.Store(0) // 这一趟完了：以后再问下到哪，看文件夹里剩的
	defer f.done.Store(0)
	err := f.extract(ctx, tmp)
	if err != nil {
		if errors.Is(err, errMismatch) {
			os.Remove(f.part())
		}
		return err
	}
	if err := patient(ctx, func() error { return os.Rename(tmp, f.bin()) }); err != nil {
		return fmt.Errorf("本机助手的程序放不好：%s", explain(err))
	}
	os.Remove(f.part())
	return nil
}

func (f *fetcher) extract(ctx context.Context, to string) error {
	pack, err := os.Open(f.part())
	if err != nil {
		return fmt.Errorf("下载的文件打不开：%s", explain(err))
	}
	defer pack.Close()
	z, err := gzip.NewReader(ctxReader{ctx, pack})
	if err != nil {
		return whySpoiled(ctx, err)
	}
	// 多出来的部分最多解 16 MB：正常的包里除了程序只有一个几百字节的说明
	t := tar.NewReader(io.LimitReader(z, f.pin.size+16<<20))
	for {
		h, err := t.Next()
		if err != nil { // 包括找到底都没有
			return whySpoiled(ctx, err)
		}
		if h.Name != f.pin.inTar() {
			continue
		}
		if h.Typeflag != tar.TypeReg || h.Size != f.pin.size {
			return errMismatch
		}
		break
	}
	os.Remove(to)
	out, err := os.OpenFile(to, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o700)
	if err != nil {
		return fmt.Errorf("本机助手的程序写不了：%s", explain(err))
	}
	defer out.Close()
	sum := sha256.New()
	w := &errWriter{w: io.MultiWriter(out, sum)}
	n, err := io.Copy(w, io.LimitReader(t, f.pin.size))
	if w.err != nil {
		return fmt.Errorf("本机助手的程序写不了：%s", explain(w.err))
	}
	if err != nil {
		return whySpoiled(ctx, err)
	}
	if n != f.pin.size || hex.EncodeToString(sum.Sum(nil)) != f.pin.sha256 {
		return errMismatch
	}
	if err := out.Sync(); err != nil {
		return fmt.Errorf("本机助手的程序写不了：%s", explain(err))
	}
	return out.Close()
}

// whySpoiled 解不开：是我们自己喊停的，还是包本身不对。
func whySpoiled(ctx context.Context, err error) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	return fmt.Errorf("%w（%v）", errMismatch, err)
}

type errWriter struct {
	w   io.Writer
	err error
}

func (e *errWriter) Write(b []byte) (int, error) {
	n, err := e.w.Write(b)
	if err != nil {
		e.err = err
	}
	return n, err
}

type ctxReader struct {
	ctx context.Context
	r   io.Reader
}

func (c ctxReader) Read(b []byte) (int, error) {
	if err := c.ctx.Err(); err != nil {
		return 0, err
	}
	return c.r.Read(b)
}

var errSwapped = errors.New("本机助手的程序被改过，没有使用，已经删掉。点「重试」重新下载。")

// verifyBin 每次启动前再核对一次。被换过的删掉，返回 errSwapped。
func (f *fetcher) verifyBin(ctx context.Context) error {
	var sum string
	err := patient(ctx, func() error {
		st, err := os.Lstat(f.bin())
		if err != nil {
			return err
		}
		if !st.Mode().IsRegular() || st.Size() != f.pin.size {
			return errSwapped
		}
		file, err := os.Open(f.bin())
		if err != nil {
			return err
		}
		defer file.Close()
		h := sha256.New()
		if _, err := io.Copy(h, ctxReader{ctx, file}); err != nil {
			return err
		}
		sum = hex.EncodeToString(h.Sum(nil))
		return nil
	})
	switch {
	case ctx.Err() != nil:
		return ctx.Err()
	case err == nil && sum != f.pin.sha256, errors.Is(err, errSwapped):
		os.Remove(f.bin())
		return errSwapped
	case err != nil:
		return fmt.Errorf("本机助手的程序读不了：%s", explain(err))
	}
	return nil
}
