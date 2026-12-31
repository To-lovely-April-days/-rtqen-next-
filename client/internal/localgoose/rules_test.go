package localgoose

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func newRules(t *testing.T) *rules {
	return &rules{dir: filepath.Join(t.TempDir(), "config"), name: "rtqen-0123456789abcdef.md"}
}

func item(p, text string) wantFile {
	return wantFile{Path: p, SHA256: sumOf([]byte(text)), Size: int64(len(text))}
}

func fill(t *testing.T, r *rules, id string, files map[string]string) []string {
	t.Helper()
	var list []wantFile
	for p, x := range files {
		list = append(list, item(p, x))
	}
	need, err := r.sync(id, list)
	if err != nil {
		t.Fatal(err)
	}
	for i, p := range need {
		done, err := r.put(id, p, files[p])
		if err != nil || done != (i == len(need)-1) {
			t.Fatal(p, done, err)
		}
	}
	return need
}

func TestRulesPlacedAndPruned(t *testing.T) {
	r := newRules(t)
	if need := fill(t, r, "1", map[string]string{"rules.md": "规矩", "skills/a/SKILL.md": "甲", "skills/a/ref/x.txt": "x", "skills/b/SKILL.md": "乙"}); len(need) != 4 {
		t.Fatal(need)
	}
	if raw, _ := os.ReadFile(filepath.Join(r.dir, r.name)); string(raw) != "规矩" {
		t.Fatal("rules.md 应该换成随机的名字放", string(raw))
	}
	// goose 自己的设置不碰；多出来的删掉；电脑上被改过的重新要；没变的不要
	os.WriteFile(filepath.Join(r.dir, "config.yaml"), []byte("x"), 0o600)
	os.WriteFile(filepath.Join(r.dir, "skills/a/多的.txt"), []byte("x"), 0o600)
	os.WriteFile(filepath.Join(r.dir, "skills/a/SKILL.md"), []byte("丙"), 0o600) // 一样长
	if need := fill(t, r, "2", map[string]string{"rules.md": "规矩", "skills/a/SKILL.md": "甲"}); len(need) != 1 || need[0] != "skills/a/SKILL.md" {
		t.Fatal(need)
	}
	for p, want := range map[string]bool{"config.yaml": true, r.name: true, "skills/a/SKILL.md": true, "skills/a/多的.txt": false, "skills/a/ref": false, "skills/b": false} {
		if _, err := os.Stat(filepath.Join(r.dir, p)); (err == nil) != want {
			t.Errorf("%s 在不在应该是 %v", p, want)
		}
	}
	if need := fill(t, r, "3", nil); len(need) != 0 {
		t.Fatal(need)
	}
	if _, err := os.Stat(filepath.Join(r.dir, r.name)); err == nil {
		t.Error("清单里没有规矩了，还留着")
	}
}

func TestRulePaths(t *testing.T) {
	for _, p := range []string{"rules.md", "skills/a/SKILL.md", "skills/a-1/b/c/d/e.txt", "skills/a/.x", "skills/con1/a"} {
		if err := checkRulePath(p); err != nil {
			t.Errorf("%q 应该行：%v", p, err)
		}
	}
	for _, p := range []string{"", "Rules.md", "/rules.md", "./rules.md", "config.yaml", "permission.yaml", "skills", "skills/a", "skills//a", "skills/a/",
		"skills/../config.yaml", "skills/a/../../config.yaml", "skills/a/..", "skills/./a", `skills\a\b`, `skills/a\..\b/c`, "/skills/a/b", "C:/skills/a",
		"skills/a/b:c", "skills/a/b.", "skills/a/b ", "skills/a/CON", "skills/a/nul.txt", "skills/com1/x", "skills/a/LPT9.tar.gz", "skills/a/中文",
		"skills/a/b\x00", "skills/a/b/c/d/e/f", "skills/a/" + strings.Repeat("x", 101), "other/a/b"} {
		if checkRulePath(p) == nil {
			t.Errorf("%q 不该行", p)
		}
	}
}

func TestRulesRefuseWholeBatch(t *testing.T) {
	ok := item("skills/a/SKILL.md", "甲")
	many := make([]wantFile, ruleMaxCount+1)
	big := make([]wantFile, 40)
	for i := range big {
		big[i] = wantFile{Path: "skills/a/" + strings.Repeat("x", i+1), SHA256: ok.SHA256, Size: ruleMaxFile}
	}
	for name, list := range map[string][]wantFile{
		"坏路径":     {ok, item("skills/../x/y", "x")},
		"太多":      many,
		"单个太大":    {ok, {Path: "skills/a/b", SHA256: ok.SHA256, Size: ruleMaxFile + 1}},
		"大小是负的":   {ok, {Path: "skills/a/b", SHA256: ok.SHA256, Size: -1}},
		"总共太大":    big,
		"校验值不对":   {ok, {Path: "skills/a/b", SHA256: "xyz", Size: 1}},
		"只差大小写":   {ok, item("skills/A/skill.md", "x")},
		"又是文件又是夹": {item("skills/a/b", "x"), item("skills/a/b/c", "x")},
	} {
		r := newRules(t)
		if _, err := r.sync("1", list); err == nil {
			t.Errorf("%s：应该不收", name)
		}
		if _, err := os.Stat(filepath.Join(r.dir, "skills")); err == nil {
			t.Errorf("%s：不收的时候什么都不该放", name)
		}
		if _, err := r.put("1", ok.Path, "甲"); err == nil {
			t.Errorf("%s：清单没过，后面的内容也不能收", name)
		}
	}
}

func TestRulesPutChecks(t *testing.T) {
	r := newRules(t)
	r.sync("1", []wantFile{item("skills/a/x", "内容"), item("skills/a/y", "内容")})
	for name, f := range map[string]func() (bool, error){
		"别的批次":   func() (bool, error) { return r.put("2", "skills/a/x", "内容") },
		"清单里没有的": func() (bool, error) { return r.put("1", "skills/a/z", "内容") },
		"内容不对":   func() (bool, error) { return r.put("1", "skills/a/x", "内客") },
	} {
		if _, err := f(); err == nil {
			t.Errorf("%s：不该收", name)
		}
	}
	r.put("1", "skills/a/x", "内容")
	if _, err := r.put("1", "skills/a/x", "内容"); err == nil {
		t.Error("同一个给两次，第二次不该收")
	}
	r.began = time.Now().Add(-ruleWindow - time.Second)
	if _, err := r.put("1", "skills/a/y", "内容"); err == nil {
		t.Error("超过 30 秒还收")
	}
}

// 有人把里面的某一级换成了指到别处的软链接：不能跟着写出去、删出去。
func TestRulesDoNotFollowLinks(t *testing.T) {
	r := newRules(t)
	fill(t, r, "1", map[string]string{"rules.md": "规矩", "skills/a/SKILL.md": "甲"})
	out := t.TempDir()
	keep := filepath.Join(out, "SKILL.md")
	for name, at := range map[string]string{"skills": "skills", "代号": "skills/a", "文件": "skills/a/SKILL.md", "规矩": r.name} {
		os.WriteFile(keep, []byte("别人的"), 0o600)
		os.MkdirAll(filepath.Join(out, "a"), 0o700)
		link := filepath.Join(r.dir, at)
		os.RemoveAll(link)
		to := out
		if name == "文件" || name == "规矩" {
			to = keep
		}
		if err := os.Symlink(to, link); err != nil {
			t.Fatal(err)
		}
		fill(t, r, "2", map[string]string{"rules.md": "规矩", "skills/a/SKILL.md": "甲"})
		if raw, _ := os.ReadFile(keep); string(raw) != "别人的" {
			t.Errorf("%s 换成软链接：写到外面去了（%q）", name, raw)
		}
		if left, _ := os.ReadDir(filepath.Join(out, "a")); len(left) != 0 {
			t.Errorf("%s 换成软链接：在外面放了东西", name)
		}
		if raw, _ := os.ReadFile(filepath.Join(r.dir, "skills/a/SKILL.md")); string(raw) != "甲" {
			t.Errorf("%s 换成软链接：没有放好", name)
		}
		os.Symlink(out, filepath.Join(r.dir, "skills", "多的")) // 清单里没有的链接：只删链接
		fill(t, r, "3", map[string]string{"skills/a/SKILL.md": "甲"})
		if _, err := os.Stat(keep); err != nil {
			t.Fatal("把外面的删了")
		}
	}
}
