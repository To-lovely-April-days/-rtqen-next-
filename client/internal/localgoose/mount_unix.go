//go:build !windows

package localgoose

import (
	"os"
	"syscall"
)

// isMount 是不是一块盘的根（移动硬盘、网络盘挂在 /Volumes/… 下面，看路径看不出来）。
func isMount(dir, up string) bool {
	a, err1 := os.Stat(dir)
	b, err2 := os.Stat(up)
	if err1 != nil || err2 != nil {
		return false
	}
	x, ok1 := a.Sys().(*syscall.Stat_t)
	y, ok2 := b.Sys().(*syscall.Stat_t)
	return ok1 && ok2 && x.Dev != y.Dev
}
