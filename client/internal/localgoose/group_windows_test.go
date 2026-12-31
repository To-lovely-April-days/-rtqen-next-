package localgoose

import "os/exec"

// 测试没有在 Windows 上跑过，这里只让它们编得过。
func ownGroup(*exec.Cmd) {}
func alive(int) bool     { return false }
func childOf(int) int    { return 0 }
