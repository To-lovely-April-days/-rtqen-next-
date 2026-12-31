package localgoose

import (
	"context"
	"os"
	"strings"
	"syscall"
	"testing"
	"time"
)

// Windows 的错误号在别的系统上也造得出来，所以这几句话在这里就能核对；真的被杀毒软件拦没有在 Windows 上试过。
func TestExplainWindows(t *testing.T) {
	for code, want := range map[syscall.Errno]string{225: "杀毒软件拦下", 226: "杀毒软件拦下", 5: "占着", 32: "占着", 33: "占着", 2: "不见了", 112: "磁盘满", 1260: "系统设置"} {
		err := &os.PathError{Op: "open", Path: `C:\Users\张三\goose.exe`, Err: code}
		if got := explainOn("windows", err); !strings.Contains(got, want) {
			t.Errorf("%d：%s", code, got)
		}
	}
	if got := explainOn("darwin", syscall.ENOSPC); got != sayFull {
		t.Error(got)
	}
}

func TestPatientWaitsForLockedFiles(t *testing.T) {
	n := 0
	locked := func() error {
		if n++; n < 3 {
			return &os.PathError{Op: "rename", Err: syscall.Errno(32)}
		}
		return nil
	}
	if err := patientOn(context.Background(), "windows", 5*time.Second, locked); err != nil || n != 3 {
		t.Fatal(n, err)
	}
	n = 0
	if err := patientOn(context.Background(), "darwin", 5*time.Second, locked); err == nil || n != 1 {
		t.Fatal("别的系统上不用等", n, err)
	}
	if err := patientOn(context.Background(), "windows", 300*time.Millisecond, func() error { return syscall.Errno(32) }); err == nil {
		t.Fatal("一直占着要报错")
	}
}
