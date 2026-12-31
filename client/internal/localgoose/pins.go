// Package localgoose 是「本机助手」在这台电脑上的一半：goose（助手的内核）跑在同事自己的电脑上，
// 公司后端照旧管对话、权限和记录。三边怎么说好的在 docs/本机助手接口.md，这里照着做。
//
//	service.go   总管：登录、开关、下载、连线、断了重连，现在是什么样子
//	link.go      那根线（客户端主动连后端的 WebSocket）；一根线 = goose 的一次运行
//	wire.go      线上每一条的拆和拼、排队
//	forward.go   本机转发口：goose 问模型、调公司工具都先到这里，再转给后端
//	rules.go     后端放规矩和技能
//	folder.go    工作文件夹：只能由人挑
//	download.go  第一次用时从公司服务器下 goose，核对，解出来
//	process.go   起 goose、关 goose（连它起的命令一起）
package localgoose

import "runtime"

const (
	// API 是三边说好的接口版本。
	API = 1
	// Version 是要用的 goose 版本，要和公司服务器上的一样。换版本要连下面的校验值一起换。
	Version = "1.64.0"
)

// pin 是一个平台上那个程序应该是什么样子。
type pin struct {
	platform string
	bin      string // 解出来叫什么
	size     int64
	sha256   string
	packed   int64 // 压缩包多大，只用来告诉用户大概要下多少
}

func (p *pin) inTar() string { return "package/bin/" + p.bin }

// pins 是从官方 npm 包（@aaif/goose-binary-<平台> 1.64.0）里解出来算的，压缩包先按 npm 登记的 sha512 核对过。
var pins = map[string]*pin{
	"windows/amd64": {"win32-x64", "goose.exe", 175036416, "e5ff706b6e9f77dd392bc22dd53b9f1072ef6e93e89247b7d19a362a218ed680", 57834363},
	"darwin/arm64":  {"darwin-arm64", "goose", 182137120, "335445e56fb3a4a50f8e6016d3523b180cae8ac2644b081059fec3704990d5f4", 59646990},
	"darwin/amd64":  {"darwin-x64", "goose", 188838160, "28875a9729d0641b733195541481ee62aa8342983ede3a6aef42196b2a812d52", 60998555},
}

// thisPin 这台电脑用哪一个；没有就是空的。
func thisPin() *pin { return pins[runtime.GOOS+"/"+runtime.GOARCH] }
