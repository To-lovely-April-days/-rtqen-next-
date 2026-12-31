package localgoose

import (
	"archive/tar"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func newFetch(t *testing.T, h http.HandlerFunc) (*fetcher, []byte) {
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	body := []byte(strings.Repeat("goose 的程序。", 20000))
	p := &pin{platform: "win32-x64", bin: "goose.exe", size: int64(len(body)), sha256: sumOf(body), packed: 123}
	return &fetcher{dir: filepath.Join(t.TempDir(), "缓存", Version), pin: p, wait: time.Millisecond, logf: t.Logf,
		source: func(context.Context) (Source, error) {
			return Source{Client: http.DefaultClient, Base: srv.URL, Token: "tok", Terminal: "term"}, nil
		}}, body
}

func serve(pkg *[]byte) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		http.ServeContent(w, r, "x.tgz", time.Time{}, bytes.NewReader(*pkg))
	}
}

func (f *fetcher) all(t *testing.T) error {
	t.Helper()
	if err := f.download(context.Background()); err != nil {
		return err
	}
	return f.unpack(context.Background())
}

func (f *fetcher) left(t *testing.T) []string {
	t.Helper()
	var names []string
	list, _ := os.ReadDir(f.dir)
	for _, e := range list {
		names = append(names, e.Name())
	}
	return names
}

func TestDownloadResumes(t *testing.T) {
	var pkg []byte
	var asked []string
	f, body := newFetch(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/local-goose/package/1.64.0/win32-x64" || r.Header.Get("Authorization") != "Bearer tok" || r.Header.Get("X-Terminal-Id") != "term" {
			t.Error(r.URL.Path, r.Header)
		}
		asked = append(asked, r.Header.Get("Range"))
		if len(asked) < 3 { // 前两次发到一半就断
			hw := &halfWriter{ResponseWriter: w, left: len(pkg) / 3}
			serve(&pkg)(hw, r)
			return
		}
		serve(&pkg)(w, r)
	})
	pkg = pack(t, "package/bin/goose.exe", body, tar.TypeReg)
	if err := f.download(context.Background()); err != nil {
		t.Fatal(err)
	}
	if done, total := f.progress(); done != int64(len(pkg)) || total != done {
		t.Error(done, total)
	}
	if err := f.unpack(context.Background()); err != nil {
		t.Fatal(err)
	}
	third := len(pkg) / 3
	if want := fmt.Sprint([]string{"", fmt.Sprintf("bytes=%d-", third), fmt.Sprintf("bytes=%d-", 2*third)}); fmt.Sprint(asked) != want {
		t.Errorf("应该接着下：%v", asked)
	}
	if !f.ready() || f.verifyBin(context.Background()) != nil {
		t.Error("下好了却用不了")
	}
	if got := f.left(t); fmt.Sprint(got) != "[goose.exe]" {
		t.Error("压缩包没有删：", got)
	}
	// 以后程序又没了（被杀毒软件删了）：重新从零说起，不能还说下齐了
	if done, _ := f.progress(); done != 0 {
		t.Error("还说下了", done)
	}
}

type halfWriter struct {
	http.ResponseWriter
	left int
}

func (h *halfWriter) Write(b []byte) (int, error) {
	if len(b) >= h.left {
		h.ResponseWriter.Write(b[:h.left])
		h.ResponseWriter.(http.Flusher).Flush()
		panic(http.ErrAbortHandler)
	}
	h.left -= len(b)
	return h.ResponseWriter.Write(b)
}

func TestDownloadedAlready(t *testing.T) {
	var pkg []byte
	f, body := newFetch(t, serve(&pkg))
	pkg = pack(t, "package/bin/goose.exe", body, tar.TypeReg)
	// 上次下齐了、还没来得及解
	os.MkdirAll(f.dir, 0o700)
	os.WriteFile(f.part(), pkg, 0o600)
	if done, total := f.progress(); total != 123 || done != 123 {
		t.Error("还没问到大小时，用包该有的大小", done, total)
	}
	if err := f.all(t); err != nil {
		t.Fatal(err)
	}
}

func TestDownloadMismatchIsThrownAway(t *testing.T) {
	var pkg []byte
	f, body := newFetch(t, serve(&pkg))
	bad := bytes.Clone(body)
	bad[100] ^= 1
	good := pack(t, "package/bin/goose.exe", body, tar.TypeReg)
	for name, p := range map[string][]byte{
		"内容被改过一位":  pack(t, "package/bin/goose.exe", bad, tar.TypeReg),
		"短了":       pack(t, "package/bin/goose.exe", body[1:], tar.TypeReg),
		"长了":       pack(t, "package/bin/goose.exe", append(bytes.Clone(body), 'x'), tar.TypeReg),
		"是个链接":     pack(t, "package/bin/goose.exe", nil, tar.TypeSymlink),
		"里面没有":     pack(t, "package/bin/other.exe", body, tar.TypeReg),
		"不是压缩包":    []byte("<html>502</html>"),
		"压缩包坏了一段":  good[:len(good)-200],
		"程序名字带了点点": pack(t, "package/bin/../bin/goose.exe", body, tar.TypeReg),
	} {
		pkg = p
		err := f.all(t)
		if !errors.Is(err, errMismatch) || !strings.HasPrefix(err.Error(), "下载的程序核对不上，没有使用") {
			t.Errorf("%s：%v", name, err)
		}
		if left := f.left(t); len(left) != 0 {
			t.Errorf("%s：没删干净：%v", name, left)
		}
	}
	pkg = good
	if err := f.all(t); err != nil {
		t.Fatal("重新下应该能好：", err)
	}
}

func TestDownloadRefused(t *testing.T) {
	n := 0
	code, body := 404, `{"code":"LOCAL_GOOSE_NOT_ON_SERVER","message":"公司服务器上还没有放本机助手的程序，请联系管理员"}`
	f, _ := newFetch(t, func(w http.ResponseWriter, r *http.Request) { n++; w.WriteHeader(code); io.WriteString(w, body) })
	if err := f.download(context.Background()); err == nil || err.Error() != "公司服务器上还没有放本机助手的程序，请联系管理员" || n != 1 {
		t.Error("服务器说的话要原样给用户看，也不用再试", n, err)
	}
	body = "not found"
	if err := f.download(context.Background()); err == nil || !strings.Contains(err.Error(), "还不支持") {
		t.Error("老后端没有这个地址", err)
	}
	n, code = 0, 502
	if err := f.download(context.Background()); err == nil || n != giveUp {
		t.Error("一直不行，试几次就停", n, err)
	}
}

func TestDownloadCancelKeepsHalf(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	f, _ := newFetch(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Length", "1000")
		w.Write(make([]byte, 400))
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	})
	go func() {
		for f.done.Load() < 400 {
			time.Sleep(time.Millisecond)
		}
		cancel()
	}()
	if err := f.download(ctx); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if st, err := os.Stat(f.part()); err != nil || st.Size() != 400 {
		t.Error("下了一半的要留着", err)
	}
}

func TestVerifyBinCatchesSwap(t *testing.T) {
	f, body := newFetch(t, nil)
	os.MkdirAll(f.dir, 0o700)
	os.WriteFile(f.bin(), body, 0o700)
	if err := f.verifyBin(context.Background()); err != nil {
		t.Fatal(err)
	}
	swapped := bytes.Clone(body)
	swapped[7] ^= 1 // 大小一样
	os.WriteFile(f.bin(), swapped, 0o700)
	if err := f.verifyBin(context.Background()); !errors.Is(err, errSwapped) {
		t.Fatal(err)
	}
	if _, err := os.Stat(f.bin()); err == nil {
		t.Error("被换过的要删掉")
	}
}

func TestPins(t *testing.T) {
	names := map[string]bool{}
	for k, p := range pins {
		if !sha256Text.MatchString(p.sha256) || p.size < 100<<20 || p.packed < 50<<20 {
			t.Error(k, p)
		}
		names[p.platform] = true
		if (p.bin == "goose.exe") != strings.HasPrefix(k, "windows/") {
			t.Error(k, p.bin)
		}
	}
	if len(names) != 3 || !names["win32-x64"] || !names["darwin-arm64"] || !names["darwin-x64"] {
		t.Error(names)
	}
}
