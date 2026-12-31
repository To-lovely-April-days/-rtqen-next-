package localgoose

import (
	"context"
	"errors"
	"io/fs"
	"runtime"
	"syscall"
	"time"
)

// 系统报的错换成同事看得懂的话。Windows 上最常见的是杀毒软件：goose 和 RTQEN 都没有签名。
const (
	sayVirus = "被这台电脑的杀毒软件拦下了。请联系管理员，把 RTQEN 加进杀毒软件的信任名单再试。"
	sayBusy  = "正被别的程序占着，多半是杀毒软件在检查。过一两分钟再试；一直不行请联系管理员，把 RTQEN 加进杀毒软件的信任名单。"
	sayFull  = "这台电脑的磁盘满了，腾出 500 MB 再试。"
)

func explain(err error) string { return explainOn(runtime.GOOS, err) }

func explainOn(goos string, err error) string {
	var no syscall.Errno
	if goos == "windows" && errors.As(err, &no) {
		switch uintptr(no) {
		case 225, 226: // ERROR_VIRUS_INFECTED、ERROR_VIRUS_DELETED
			return sayVirus
		case 5, 32, 33: // 拒绝访问、共享冲突、锁着
			return sayBusy
		case 2, 3: // 文件、路径不在了
			return "程序文件不见了，多半是被杀毒软件删掉了。请联系管理员，把 RTQEN 加进杀毒软件的信任名单再试。"
		case 39, 112:
			return sayFull
		case 1260, 4551: // 组策略、智能应用控制不让运行
			return "这台电脑的系统设置不让运行它，请联系管理员。"
		case 193, 216:
			return "这台电脑运行不了它，请联系管理员。"
		}
	}
	switch {
	case errors.Is(err, syscall.ENOSPC):
		return sayFull
	case errors.Is(err, fs.ErrPermission):
		return "没有权限，请联系管理员。"
	}
	return err.Error()
}

func isLocked(goos string, err error) bool {
	var no syscall.Errno
	if goos != "windows" || !errors.As(err, &no) {
		return false
	}
	return no == 5 || no == 32 || no == 33
}

// patient 做一件动文件的事；Windows 上文件正被杀毒软件看着时，等一等再来，最多 10 秒。
func patient(ctx context.Context, f func() error) error {
	return patientOn(ctx, runtime.GOOS, 10*time.Second, f)
}

func patientOn(ctx context.Context, goos string, limit time.Duration, f func() error) error {
	for end := time.Now().Add(limit); ; {
		err := f()
		if err == nil || !isLocked(goos, err) || time.Now().After(end) {
			return err
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(200 * time.Millisecond):
		}
	}
}
