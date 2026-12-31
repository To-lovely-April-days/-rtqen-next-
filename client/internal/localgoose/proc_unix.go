//go:build !windows

package localgoose

import (
	"os"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// procGroup 是 goose 和它起的那些命令：放在自己的一组里，要关一起关。
type procGroup struct{ pid int }

func (g *procGroup) start(cmd *exec.Cmd) error {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		return err
	}
	g.pid = cmd.Process.Pid
	return nil
}

func (g *procGroup) terminate() { syscall.Kill(-g.pid, syscall.SIGTERM) }
func (g *procGroup) kill()      { syscall.Kill(-g.pid, syscall.SIGKILL) }

// reapStale 上次本软件被强行关掉（没来得及关 goose）时，把留下的那一份关掉。
// 编号可能已经被别的程序用上了，所以先核对那个编号现在跑的确实是我们这个 goose。
func reapStale(pidFile, bin string, logf func(string, ...any)) {
	raw, err := os.ReadFile(pidFile)
	if err != nil {
		return
	}
	defer os.Remove(pidFile)
	pid, err := strconv.Atoi(strings.TrimSpace(string(raw)))
	if err != nil || pid <= 1 {
		return
	}
	out, err := exec.Command("ps", "-p", strconv.Itoa(pid), "-o", "command=").Output()
	if err != nil || !strings.HasPrefix(strings.TrimSpace(string(out)), bin+" serve ") {
		return
	}
	logf("本机助手：上次留下的一份还在（%d），关掉", pid)
	syscall.Kill(-pid, syscall.SIGTERM)
	for range 20 {
		if syscall.Kill(pid, 0) != nil {
			return
		}
		time.Sleep(100 * time.Millisecond)
	}
	syscall.Kill(-pid, syscall.SIGKILL)
}
