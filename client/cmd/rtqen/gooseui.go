package main

// 本机助手：goose 跑在这台电脑上，对话、权限、记录照旧由公司后端管。怎么说好的在 docs/本机助手接口.md，
// 做事的在 internal/localgoose，这里只把它和登录、通道、窗口接起来。

import (
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"time"

	"rtqen/client/internal/lan"
	"rtqen/client/internal/local"
	"rtqen/client/internal/localgoose"
	"rtqen/client/internal/shell"
	"rtqen/client/internal/store"
)

func (a *app) newGoose() *localgoose.Service {
	// goose 有一百多 MB，放在系统给的缓存文件夹里（Windows 是 %LocalAppData%，不跟着漫游的个人设置走）；
	// 开发时另指了文件夹的就放在那里面
	cache := os.Getenv("RTQEN_DIR")
	if cache == "" {
		dir, err := os.UserCacheDir()
		if err != nil {
			dir = store.Dir()
		}
		cache = filepath.Join(dir, store.AppName)
	}
	return localgoose.NewService(localgoose.Config{
		Dir:           filepath.Join(store.Dir(), "goose"),
		BinDir:        filepath.Join(cache, "goose-bin"),
		Own:           []string{store.Dir(), cache},
		DeviceID:      a.cfg.DeviceID,
		DeviceName:    deviceName(),
		ClientVersion: version,
		Auth:          a.auth.get,
		Who:           a.whoAmI,
		Dial:          a.mgr.Dial,
		Host:          func() string { return a.mgr.Target().String() },
		Source: func(context.Context) (localgoose.Source, error) {
			l, err := a.link() // 和本地同步走同一条路：人在公司直连内网，不在公司走通道
			return localgoose.Source{Client: l.Client, Base: l.Base, Token: l.Token, Terminal: l.Terminal}, err
		},
		Choose: chooseWorkFolder,
		Logf:   log.Printf,
	})
}

// chooseWorkFolder 弹系统的选文件夹窗口。开发时不开窗口的话弹不了，用起软件的人在 RTQEN_DEV_FOLDER 里给的。
func chooseWorkFolder(start string) string {
	if os.Getenv("RTQEN_HEADLESS") != "" {
		return os.Getenv("RTQEN_DEV_FOLDER")
	}
	return shell.ChooseFolder("助手在哪个文件夹里干活", "选这个文件夹", start)
}

// whoAmI 这个登录令牌是哪个账号的（goose 的数据按账号分开放）。
func (a *app) whoAmI(ctx context.Context, token, terminal string) (string, error) {
	client := &http.Client{Timeout: 20 * time.Second, Transport: &http.Transport{DialContext: a.mgr.Dial, DisableKeepAlives: true}}
	info, err := lan.Fetch(ctx, client, "http://"+a.mgr.Target().String(), token, terminal)
	if err != nil {
		return "", err
	}
	if info.UID == "" {
		return "", errors.New("公司服务器没说现在登录的是谁")
	}
	return info.UID, nil
}

// gooseHTTP 是 /__rtqen/goose/ 下面的几个地址，只有软件自己的窗口叫得动。都不收参数，都回同一个样子的状态；
// 端口、密钥、令牌不从这里给出去。
func (a *app) gooseHTTP(w http.ResponseWriter, r *http.Request, name string) {
	do := map[string]func() localgoose.Status{
		"GET status":           a.goose.Status,
		"POST enable":          a.goose.Enable,
		"POST disable":         a.goose.Disable,
		"POST download":        a.goose.Download,
		"POST download/cancel": a.goose.CancelDownload,
	}[r.Method+" "+name]
	if r.Method == http.MethodPost && name == "folder" {
		st, err := a.goose.PickFolder()
		if err != nil { // 挑的那个不能用：把原因给用户看
			local.WriteJSON(w, http.StatusBadRequest, map[string]any{"message": err.Error()})
			return
		}
		local.WriteJSON(w, http.StatusOK, st)
		return
	}
	if do == nil {
		http.NotFound(w, r)
		return
	}
	local.WriteJSON(w, http.StatusOK, do())
}
