//go:build !windows

package localgoose

import (
	"os/exec"
	"syscall"
)

func ownGroup(c *exec.Cmd) { c.SysProcAttr = &syscall.SysProcAttr{Setpgid: true} }

func alive(pid int) bool {
	for _, p := range listProcs() {
		if p.pid == pid {
			return true
		}
	}
	return false
}

func childOf(pid int) int {
	for _, p := range listProcs() {
		if p.ppid == pid {
			return p.pid
		}
	}
	return 0
}
