package localgoose

import (
	"os"
	"path/filepath"
	"testing"
)

func TestCheckFolder(t *testing.T) {
	dir, _ := filepath.EvalSymlinks(t.TempDir())
	own := filepath.Join(dir, "home", "RTQEN")
	good := filepath.Join(dir, "home", "资料 2026")
	for _, d := range []string{filepath.Join(own, "goose", "u"), good, filepath.Join(dir, "home", "RTQEN资料夹")} {
		os.MkdirAll(d, 0o700)
	}
	file := filepath.Join(good, "a.txt")
	os.WriteFile(file, nil, 0o600)
	link := filepath.Join(dir, "绕路")
	os.Symlink(filepath.Join(own, "goose"), link)
	for p, want := range map[string]bool{
		good: true,
		filepath.Join(dir, "home", "RTQEN资料夹"): true, // 名字开头一样的不是里面
		"/":                              false,
		own:                              false,
		filepath.Join(own, "goose", "u"): false, // 下级
		filepath.Join(dir, "home"):       false, // 上级
		dir:                              false,
		link:                             false, // 软链接绕进去
		file:                             false,
		filepath.Join(dir, "没有"):         false,
		"资料":                             false, // 不是完整路径
		good + "\n":                      false,
		"":                               false,
	} {
		if err := checkFolder(p, []string{own}); (err == nil) != want {
			t.Errorf("%q 应该 %v：%v", p, want, err)
		}
	}
}

func TestFolderAnswer(t *testing.T) {
	a, _ := filepath.EvalSymlinks(t.TempDir())
	b, _ := filepath.EvalSymlinks(t.TempDir())
	never, _ := filepath.EvalSymlinks(t.TempDir())
	s := settings{Folder: b, Folders: []string{a, b}}
	is := func(name string, got map[string]any, want string) {
		t.Helper()
		if got["ok"] == true && got["path"] != want || got["ok"] == false && got["code"] != want {
			t.Errorf("%s：%v，应该是 %s", name, got, want)
		}
	}
	is("新对话", s.answer(nil, nil), b)
	is("老对话在以前挑过的里", s.answer(&a, nil), a)
	is("后端给了一个没挑过的", s.answer(&never, nil), "FOLDER_GONE")
	is("还没挑", settings{}.answer(nil, nil), "FOLDER_REQUIRED")
	os.RemoveAll(b)
	is("现在用的不在了", s.answer(nil, nil), "FOLDER_GONE")
	is("老对话的不在了", s.answer(&b, nil), "FOLDER_GONE")
}
