//go:build !windows && !darwin

package localgoose

// 别的系统只在开发时用，不发给人：查不了后代。
func listProcs() []proc { return nil }
