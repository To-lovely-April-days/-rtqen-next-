package localgoose

import (
	"os/exec"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

// procGroup 是 goose 和它起的那些命令：放在一个「作业」里，关掉作业就一起关；
// 本软件崩了、被任务管理器结束了，系统会替我们关掉作业，不会留下没人管的 goose。
// 没在 Windows 上跑过，只核对过能编译。
type procGroup struct {
	job windows.Handle
	cmd *exec.Cmd
}

func (g *procGroup) start(cmd *exec.Cmd) error {
	job, err := windows.CreateJobObject(nil, nil)
	if err != nil {
		return err
	}
	info := windows.JOBOBJECT_EXTENDED_LIMIT_INFORMATION{}
	info.BasicLimitInformation.LimitFlags = windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
	if _, err := windows.SetInformationJobObject(job, windows.JobObjectExtendedLimitInformation,
		uintptr(unsafe.Pointer(&info)), uint32(unsafe.Sizeof(info))); err != nil {
		windows.CloseHandle(job)
		return err
	}
	// 不弹黑窗口：goose 有一个看不见的控制台，它起的 PowerShell 用的也是这一个
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: windows.CREATE_NO_WINDOW}
	if err := cmd.Start(); err != nil {
		windows.CloseHandle(job)
		return err
	}
	h, err := windows.OpenProcess(windows.PROCESS_SET_QUOTA|windows.PROCESS_TERMINATE, false, uint32(cmd.Process.Pid))
	if err == nil {
		err = windows.AssignProcessToJobObject(job, h)
		windows.CloseHandle(h)
	}
	if err != nil { // 放不进作业就没法保证关干净，不用它
		cmd.Process.Kill()
		cmd.Wait()
		windows.CloseHandle(job)
		return err
	}
	g.job, g.cmd = job, cmd
	return nil
}

// terminate：Windows 上没有「请你退出」这种信号给没有窗口的程序，直接关作业。
func (g *procGroup) terminate() { g.kill() }

func (g *procGroup) kill() {
	if g.job != 0 {
		windows.TerminateJobObject(g.job, 1)
		windows.CloseHandle(g.job)
		g.job = 0
	}
}

// reapStale：作业会跟着本软件一起没，不会有留下来的。
func reapStale(string, string, func(string, ...any)) {}

// family：Windows 上命令都在同一个作业里，关作业就全关了，不用自己记。
type family struct{}

func watchFamily(int, <-chan struct{}) *family { return &family{} }

func (*family) look() int { return 0 }

// settle 给 goose 一点时间把命令停下来、把对话存好，再关作业。
func (*family) settle(limit time.Duration, exited <-chan struct{}) {
	select {
	case <-exited:
	case <-time.After(limit / 2):
	}
}

func (*family) kill() {}
