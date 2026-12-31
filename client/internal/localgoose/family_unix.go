//go:build !windows

package localgoose

import (
	"sync"
	"syscall"
	"time"
)

// proc 是系统里的一个进程。编号会被重复用，所以连启动时间一起认。
type proc struct {
	pid, ppid int
	start     int64
}

// family 一直记着 goose 起过哪些命令（后代），关的时候一个不留。
// 命令在自己的进程组里，goose 退了它们就没了爹、查不出来是谁起的，所以要在 goose 活着的时候就记下来。
// 两次查看之间（1 秒）起了就脱离父进程的，可能漏掉。
type family struct {
	root int
	mu   sync.Mutex
	seen map[int]int64 // 编号 → 启动时间
}

func watchFamily(root int, exited <-chan struct{}) *family {
	f := &family{root: root, seen: map[int]int64{}}
	go func() {
		t := time.NewTicker(time.Second)
		defer t.Stop()
		for {
			select {
			case <-exited:
				return
			case <-t.C:
				f.look()
			}
		}
	}()
	return f
}

// look 看一眼现在还活着的有哪些，返回个数。
func (f *family) look() int {
	all := listProcs()
	kids, start := map[int][]proc{}, map[int]int64{}
	for _, p := range all {
		kids[p.ppid] = append(kids[p.ppid], p)
		start[p.pid] = p.start
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	todo := []int{f.root}
	for pid, at := range f.seen {
		if start[pid] != at { // 退了（或者编号已经是别人的了）
			delete(f.seen, pid)
			continue
		}
		todo = append(todo, pid)
	}
	done := map[int]bool{}
	for len(todo) > 0 {
		pid := todo[0]
		todo = todo[1:]
		if done[pid] {
			continue
		}
		done[pid] = true
		for _, k := range kids[pid] {
			f.seen[k.pid] = k.start
			todo = append(todo, k.pid)
		}
	}
	return len(f.seen)
}

// settle 等命令自己停下来，最多等 limit。
func (f *family) settle(limit time.Duration, exited <-chan struct{}) {
	for end := time.Now().Add(limit); f.look() > 0 && time.Now().Before(end); {
		select {
		case <-exited:
			return
		case <-time.After(50 * time.Millisecond):
		}
	}
}

// kill 把还活着的都关掉；它们在这当口又起了新的，再来一遍。
func (f *family) kill() {
	for range 5 {
		if f.look() == 0 {
			return
		}
		f.mu.Lock()
		for pid := range f.seen {
			syscall.Kill(pid, syscall.SIGKILL)
		}
		f.mu.Unlock()
		time.Sleep(20 * time.Millisecond)
	}
}
