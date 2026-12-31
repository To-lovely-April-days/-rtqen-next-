package main

// 本机助手：goose 跑在这台电脑上。这里只有「开、关、现在怎么样」；怎么和公司服务器接上（对话、工具、模型）还没做，
// 方案在 docs/桌面端方案.md。接上之前是关着的：只有开发时设了 RTQEN_LOCAL_GOOSE=1 才能开，平时 status 一律回 supported=false。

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
	"rtqen/client/internal/store"
)

// newGoose 找到自带的 goose 就备好（不会自己起）；没带、没打开这个功能返回空。
func newGoose() *localgoose.Manager {
	if os.Getenv("RTQEN_LOCAL_GOOSE") == "" {
		return nil
	}
	bin, err := localgoose.Find()
	if err != nil {
		log.Printf("本机助手：%v", err)
		return nil
	}
	m := localgoose.New(bin, filepath.Join(store.Dir(), "goose"))
	m.Logf = log.Printf
	return m
}

// stopGoose 软件退出、退出登录、换了人时叫。
func (a *app) stopGoose() {
	if a.goose != nil {
		a.goose.Stop()
	}
}

// whoAmI 现在登录的账号编号（goose 的数据按账号分开放）。
func (a *app) whoAmI(ctx context.Context) (string, error) {
	token, terminal := a.auth.get()
	if token == "" {
		return "", errors.New("先登录公司系统")
	}
	client := &http.Client{Transport: &http.Transport{DialContext: a.mgr.Dial, DisableKeepAlives: true}}
	info, err := lan.Fetch(ctx, client, "http://"+a.mgr.Target().String(), token, terminal)
	if err != nil {
		return "", err
	}
	if info.UID == "" {
		return "", errors.New("公司服务器没说现在登录的是谁")
	}
	return info.UID, nil
}

// gooseHTTP 是 /__rtqen/goose/ 下面的几个地址，只有软件自己的窗口叫得动。端口和密钥不从这里给出去。
func (a *app) gooseHTTP(w http.ResponseWriter, r *http.Request, name string) {
	switch {
	case name == "status" && r.Method == http.MethodGet:
		if a.goose == nil {
			local.WriteJSON(w, 200, map[string]any{"supported": false, "phase": localgoose.Off})
			return
		}
		st := a.goose.Status()
		local.WriteJSON(w, 200, map[string]any{"supported": true, "phase": st.Phase, "error": st.Error})
	case name == "start" && r.Method == http.MethodPost:
		if a.goose == nil {
			local.WriteJSON(w, 400, map[string]any{"message": localgoose.ErrNotBundled.Error()})
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 90*time.Second)
		defer cancel()
		uid, err := a.whoAmI(ctx)
		if err == nil {
			err = a.goose.Start(ctx, uid, nil) // 接模型的那几项等公司服务器有了转发入口再给，见方案
		}
		if err != nil {
			local.WriteJSON(w, 400, map[string]any{"message": err.Error()})
			return
		}
		local.WriteJSON(w, 200, map[string]any{})
	case name == "stop" && r.Method == http.MethodPost:
		a.stopGoose()
		local.WriteJSON(w, 200, map[string]any{})
	default:
		http.NotFound(w, r)
	}
}
