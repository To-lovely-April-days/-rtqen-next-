// Package localgoose 管这台电脑上自带的那份 goose：找到它、起来、看它活着没有、关掉。
//
// goose 是助手的内核，平时跑在公司服务器上；桌面版的「本机助手」要让它跑在同事自己的电脑上（能直接用本机的文件）。
// 这个包只管进程这一头：一个账号一个数据文件夹，每次启动换一个新的密钥和端口，只听 127.0.0.1，软件退出时一起关掉。
// 怎么和公司服务器接上（对话、工具、模型）还没有做，方案在 docs/桌面端方案.md；接上之前这个包默认是关着的（见 cmd/rtqen/gooseui.go）。
package localgoose

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
)

// ErrNotBundled 这个版本的软件里没有带 goose。
var ErrNotBundled = errors.New("这个版本没有带本机助手")

// binName 程序文件叫什么。
func binName(goos string) string {
	if goos == "windows" {
		return "goose.exe"
	}
	return "goose"
}

// bundled 是打包时 goose 放在哪（exe 是本软件自己的程序文件）：
//
//	macOS    RTQEN.app/Contents/Helpers/goose-arm64、goose-amd64（两种芯片各一份，按现在跑的是哪种挑）
//	Windows  RTQEN.exe 旁边的 goose\goose.exe
//	其他     程序旁边的 goose/goose（只在开发时用）
func bundled(exe, goos, goarch string) string {
	dir := filepath.Dir(exe)
	if goos == "darwin" && filepath.Base(dir) == "MacOS" {
		return filepath.Join(filepath.Dir(dir), "Helpers", "goose-"+goarch)
	}
	return filepath.Join(dir, "goose", binName(goos))
}

func usable(path, goos string) bool {
	st, err := os.Stat(path)
	return err == nil && st.Mode().IsRegular() && (goos == "windows" || st.Mode()&0o111 != 0)
}

// find 找 goose。override 是开发时另指的（RTQEN_GOOSE_BIN），指了就只认它，指错了不悄悄换成别的。
// 不去 PATH 里找：同事电脑上自己装的 goose 版本不一定对，数据也不能混在一起。
func find(override, exe, goos, goarch string) (string, error) {
	path := override
	if path == "" {
		path = bundled(exe, goos, goarch)
	}
	if !usable(path, goos) {
		return "", ErrNotBundled
	}
	return path, nil
}

// Find 找这个软件自带的 goose；没带返回 ErrNotBundled。
func Find() (string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	if real, err := filepath.EvalSymlinks(exe); err == nil {
		exe = real
	}
	return find(os.Getenv("RTQEN_GOOSE_BIN"), exe, runtime.GOOS, runtime.GOARCH)
}
