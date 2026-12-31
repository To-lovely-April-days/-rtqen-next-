package localgoose

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"time"
)

const (
	ruleMaxFile  = 256 << 10
	ruleMaxAll   = 8 << 20
	ruleMaxCount = 500
	ruleMaxDepth = 6
	ruleWindow   = 30 * time.Second
	ruleFile     = "rules.md"
)

// wantFile 是清单里的一行。
type wantFile struct {
	Path   string `json:"path"`
	SHA256 string `json:"sha256"`
	Size   int64  `json:"size"`
}

// rules 把后端给的规矩和技能放进 goose 自己的 config 文件夹，不往用户的文件夹里放任何东西。
// 只管 rules.md 和 skills/ 两处；config 里 goose 自己写的设置不碰。
type rules struct {
	dir  string // <base>/root/config
	name string // rules.md 真实叫什么（每次随机：用户文件夹里和它同名的文件 goose 会读）

	id    string
	began time.Time
	want  map[string]wantFile
	left  map[string]bool // 还等着后端给内容的
}

var (
	segOK      = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,100}$`)
	winDevice  = regexp.MustCompile(`(?i)^(con|prn|aux|nul|conin\$|conout\$|com[0-9]|lpt[0-9])(\..*)?$`)
	sha256Text = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

// checkRulePath 只收 rules.md 和 skills/<代号>/…，每一级名字都要在哪个系统上都老实。
func checkRulePath(p string) error {
	if p == ruleFile {
		return nil
	}
	parts := strings.Split(p, "/")
	if len(parts) < 3 || len(parts) > ruleMaxDepth || parts[0] != "skills" {
		return errors.New("路径不在说好的地方")
	}
	for _, s := range parts {
		if !segOK.MatchString(s) || strings.HasSuffix(s, ".") || winDevice.MatchString(s) {
			return errors.New("名字不行")
		}
	}
	return nil
}

func checkList(files []wantFile) (map[string]wantFile, error) {
	if len(files) > ruleMaxCount {
		return nil, fmt.Errorf("文件太多（%d 个）", len(files))
	}
	want, total := map[string]wantFile{}, int64(0)
	folded := map[string]bool{} // Windows 和 macOS 上名字不分大小写
	for _, f := range files {
		if err := checkRulePath(f.Path); err != nil {
			return nil, fmt.Errorf("%q：%w", f.Path, err)
		}
		if !sha256Text.MatchString(f.SHA256) || f.Size < 0 || f.Size > ruleMaxFile {
			return nil, fmt.Errorf("%q：大小或校验值不行", f.Path)
		}
		key := strings.ToLower(f.Path)
		if folded[key] {
			return nil, fmt.Errorf("%q：重了", f.Path)
		}
		folded[key] = true
		want[f.Path] = f
		total += f.Size
	}
	if total > ruleMaxAll {
		return nil, errors.New("加起来太大")
	}
	for p := range folded { // 不能又是文件又是文件夹
		for d := path.Dir(p); d != "."; d = path.Dir(d) {
			if folded[d] {
				return nil, fmt.Errorf("%q：上一级是个文件", p)
			}
		}
	}
	return want, nil
}

// real 是真实的位置。p 已经查过。
func (r *rules) real(p string) string {
	if p == ruleFile {
		return filepath.Join(r.dir, r.name)
	}
	return filepath.Join(r.dir, filepath.FromSlash(p))
}

// plainDir 从 config 往下走到 p 的上一级，每一级都要是普通文件夹；不是的（软链接、目录联接、文件）删掉重建。
func (r *rules) plainDir(p string) error {
	at := r.dir
	levels := strings.Split(path.Dir(p), "/")
	if p == ruleFile {
		levels = nil
	}
	for i := -1; i < len(levels); i++ {
		if i >= 0 {
			at = filepath.Join(at, levels[i])
		}
		st, err := os.Lstat(at)
		if err == nil && st.Mode().Type() == fs.ModeDir {
			continue
		}
		if err == nil {
			if err := os.RemoveAll(at); err != nil {
				return err
			}
		} else if !errors.Is(err, fs.ErrNotExist) {
			return err
		}
		if err := os.Mkdir(at, 0o700); err != nil {
			return err
		}
	}
	return nil
}

func (r *rules) matches(f wantFile) bool {
	at := r.real(f.Path)
	st, err := os.Lstat(at)
	if err != nil || !st.Mode().IsRegular() || st.Size() != f.Size {
		return false
	}
	raw, err := os.ReadFile(at)
	return err == nil && sumOf(raw) == f.SHA256
}

func sumOf(b []byte) string {
	h := sha256.Sum256(b)
	return hex.EncodeToString(h[:])
}

// sync 开始一批：删掉多出来的，返回还缺哪些。
func (r *rules) sync(id string, files []wantFile) ([]string, error) {
	r.id, r.want, r.left = "", nil, nil
	want, err := checkList(files)
	if err != nil {
		return nil, err
	}
	if err := r.prune(want); err != nil {
		return nil, err
	}
	need := []string{}
	left := map[string]bool{}
	for p, f := range want {
		if err := r.plainDir(p); err != nil {
			return nil, err
		}
		if !r.matches(f) {
			need = append(need, p)
			left[p] = true
		}
	}
	slices.Sort(need)
	r.id, r.began, r.want, r.left = id, time.Now(), want, left
	return need, nil
}

// prune 删掉清单里没有的。先看每一级是不是普通文件夹，不跟着链接走出去删。
func (r *rules) prune(want map[string]wantFile) error {
	if err := r.plainDir(ruleFile); err != nil {
		return err
	}
	if _, ok := want[ruleFile]; !ok {
		if err := os.RemoveAll(r.real(ruleFile)); err != nil {
			return err
		}
	}
	keepDir := map[string]bool{}
	for p := range want {
		for d := path.Dir(p); d != "."; d = path.Dir(d) {
			keepDir[d] = true
		}
	}
	var walk func(rel string) error
	walk = func(rel string) error {
		at := filepath.Join(r.dir, filepath.FromSlash(rel))
		st, err := os.Lstat(at)
		if errors.Is(err, fs.ErrNotExist) {
			return nil
		}
		if err != nil {
			return err
		}
		if _, ok := want[rel]; ok && st.Mode().IsRegular() {
			return nil
		}
		if !keepDir[rel] || st.Mode().Type() != fs.ModeDir {
			return os.RemoveAll(at) // 对着软链接，删的是链接自己
		}
		kids, err := os.ReadDir(at)
		if err != nil {
			return err
		}
		for _, k := range kids {
			if err := walk(rel + "/" + k.Name()); err != nil {
				return err
			}
		}
		return nil
	}
	return walk("skills")
}

// put 收一个文件的内容。返回 true 是整批都放好了、核对过了。
func (r *rules) put(id, p, text string) (bool, error) {
	if r.id == "" || id != r.id {
		return false, errors.New("不是现在这一批")
	}
	if time.Since(r.began) > ruleWindow {
		return false, errors.New("放得太慢，这一批作废")
	}
	f, ok := r.want[p]
	if !ok || !r.left[p] {
		return false, fmt.Errorf("%q：没要这个文件", p)
	}
	raw := []byte(text)
	if int64(len(raw)) != f.Size || sumOf(raw) != f.SHA256 {
		return false, fmt.Errorf("%q：内容和校验值对不上", p)
	}
	if err := r.plainDir(p); err != nil {
		return false, err
	}
	if err := writeAtomic(r.real(p), raw); err != nil {
		return false, err
	}
	delete(r.left, p)
	return r.finished()
}

func (r *rules) finished() (bool, error) {
	if len(r.left) > 0 {
		return false, nil
	}
	for _, f := range r.want {
		if !r.matches(f) {
			return false, fmt.Errorf("%q：放好以后又变了", f.Path)
		}
	}
	return true, nil
}

// writeAtomic 先写到旁边再改名，别人看到的不是旧的就是新的。
func writeAtomic(at string, raw []byte) error {
	tmp, err := os.CreateTemp(filepath.Dir(at), ".new-*")
	if err != nil {
		return err
	}
	_, err = tmp.Write(raw)
	if cerr := tmp.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		if st, serr := os.Lstat(at); serr == nil && !st.Mode().IsRegular() {
			err = os.RemoveAll(at)
		}
	}
	if err == nil {
		err = patientOn(context.Background(), runtime.GOOS, 3*time.Second, func() error { return os.Rename(tmp.Name(), at) })
	}
	if err != nil {
		os.Remove(tmp.Name())
	}
	return err
}

// handle 处理 file 通道的一条，返回要回给后端的。
func (r *rules) handle(f *inFrame, logf func(string, ...any)) [][]byte {
	reply := func(t string, more map[string]any) []byte {
		m := map[string]any{"ch": "file", "t": t, "id": f.ID}
		for k, v := range more {
			m[k] = v
		}
		return encode(m)
	}
	bad := func(err error) [][]byte {
		r.id, r.want, r.left = "", nil, nil // 一条不过，整批不收
		logf("本机助手：规矩和技能没放好：%v", err)
		return [][]byte{reply("error", map[string]any{"message": "规矩和技能没放好：" + explain(err)})}
	}
	switch f.T {
	case "sync":
		need, err := r.sync(f.ID, f.Files)
		if err != nil {
			return bad(err)
		}
		out := [][]byte{reply("need", map[string]any{"paths": need})}
		if len(need) == 0 {
			out = append(out, reply("done", nil))
		}
		return out
	case "put":
		p := ""
		if f.Path != nil {
			p = *f.Path
		}
		done, err := r.put(f.ID, p, f.Text)
		if err != nil {
			return bad(err)
		}
		if done {
			return [][]byte{reply("done", nil)}
		}
		return nil
	}
	logf("本机助手：不认识的 file 消息 %q", f.T)
	return nil
}
