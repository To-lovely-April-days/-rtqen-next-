package localgoose

// isMount：Windows 上盘的根就是 D:\ 这样，上一级还是自己，看路径就够了。
func isMount(string, string) bool { return false }
