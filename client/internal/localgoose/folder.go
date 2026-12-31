package localgoose

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"
)

// settings 是一个账号在这台电脑上记住的几样。
type settings struct {
	Enabled bool     `json:"enabled"`
	Folder  string   `json:"folder"`  // 现在用的（新对话用它）
	Folders []string `json:"folders"` // 挑过的（老对话可能在里面的某一个）
}

func loadSettings(path string) settings {
	var s settings
	if raw, err := os.ReadFile(path); err == nil && json.Unmarshal(raw, &s) != nil {
		return settings{}
	}
	return s
}

func (s settings) save(path string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	raw, _ := json.MarshalIndent(s, "", "  ")
	return writeAtomic(path, raw)
}

// checkFolder 这个文件夹能不能当工作文件夹。own 是 RTQEN 自己放东西的地方：它们自己、上级、下级都不行。
// 这不是围墙：同意了的命令照样能碰别处，把关的是每次的那一问。
func checkFolder(path string, own []string) error {
	if !filepath.IsAbs(path) || utf8.RuneCountInString(path) > 1024 || !utf8.ValidString(path) || strings.ContainsFunc(path, unicode.IsControl) {
		return errors.New("这个文件夹的名字或路径用不了，换一个")
	}
	st, err := os.Stat(path)
	if err != nil || !st.IsDir() {
		return errors.New("这个文件夹打不开，换一个")
	}
	real, err := filepath.EvalSymlinks(path)
	if err != nil {
		real = path
	}
	if up := filepath.Dir(real); up == real || isMount(real, up) {
		return errors.New("不能选整个盘，在里面选一个文件夹")
	}
	for _, dir := range own {
		if within(dir, real) || within(real, dir) {
			return errors.New("RTQEN 自己的文件放在这里面，换一个文件夹（个人文件夹、文稿里新建一个都行）")
		}
	}
	return nil
}

// within 看 child 是不是 dir 自己或者在它里面。按「是不是同一个文件夹」认，不比字：大小写、软链接都不影响。
func within(child, dir string) bool {
	want, err := os.Stat(dir)
	if err != nil {
		return false
	}
	if real, err := filepath.EvalSymlinks(child); err == nil {
		child = real
	}
	for {
		if st, err := os.Stat(child); err == nil && os.SameFile(st, want) {
			return true
		}
		up := filepath.Dir(child)
		if up == child {
			return false
		}
		child = up
	}
}

// answer 后端问用哪个文件夹：asked 是空的就是新对话，用现在的；不空是老对话存着的那个，只认挑过的。
func (s settings) answer(asked *string, own []string) map[string]any {
	path := s.Folder
	if asked != nil {
		path = *asked
	} else if path == "" {
		return map[string]any{"ok": false, "code": "FOLDER_REQUIRED"}
	}
	if !slices.Contains(s.Folders, path) || checkFolder(path, own) != nil {
		return map[string]any{"ok": false, "code": "FOLDER_GONE"}
	}
	return map[string]any{"ok": true, "path": path}
}
