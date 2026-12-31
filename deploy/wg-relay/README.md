# 中转（WireGuard）的两个脚本

同事在公司外面用桌面客户端，靠云服务器上的中转把请求送到公司服务器。这里的两个脚本从老系统**原样**搬来（内容一个字没改），搬过来以后没有再跑过。脚本开头提到的 `deploy/ubuntu24-workstation.md` 是老系统仓库里的手册，要点抄在下面。

| 脚本 | 在哪台机器上跑 | 干什么 |
|---|---|---|
| `wg-relay.sh` | 云服务器（root） | 装中转、加人、删人、限速 |
| `wg-lockdown.sh` | 公司服务器（root） | 收紧：从通道进来的人只够得着网页的端口 |

**老系统的中转如果还在用，就不用再装一遍。** 新系统沿用同一套：公司服务器在通道里的地址还是 `10.8.0.3`，发出去的钥匙也接着用（搬数据的脚本会把钥匙记录搬过来）。要改的只有新系统界面的端口，见 `../README.md` 的「桌面客户端」。

## 云服务器上（wg-relay.sh）

把脚本传上去：

```bash
scp deploy/wg-relay/wg-relay.sh root@云服务器地址:/root/
```

先只看不改：能不能装、会碰到什么：

```bash
/root/wg-relay.sh check
```

装好并启动。`3mbit` 是限速，写成带宽的一半左右，不挤云服务器上原有的业务；不写就不限：

```bash
/root/wg-relay.sh init 云服务器公网地址 3mbit
```

云控制台的安全组里要放行 UDP 51820。给公司服务器建一份配置：

```bash
/root/wg-relay.sh add htagent-server
```

配置文件在 `/etc/wireguard/relay/clients/` 里，等于钥匙，只给本人。看都有谁、谁连着：

```bash
/root/wg-relay.sh list
```

**发客户端之前必须做**：让通道里的人只能和公司服务器通，人和人之间不通（地址用 `list` 看，客户端认死的是 `10.8.0.3`）：

```bash
/root/wg-relay.sh only 10.8.0.3
```

其余：`del 名字`（删人，立刻失效）、`rate 5mbit`（改限速，`rate off` 不限）、`remove`（整个撤掉，机器回到原样，钥匙打包留一份在 /root）。

它动的东西：一个软件包 wireguard-tools、一个网卡 wg0（10.8.0.1/24）、系统的转发开关、几条带 `wg-relay` 标记的防火墙规则。不碰别的服务。

## 公司服务器上（wg-lockdown.sh）

接上通道的办法：把 `htagent-server` 那份配置放到 `/etc/wireguard/wg0.conf`，再 `systemctl enable --now wg-quick@wg0`。

接上以后，通道里的人除了网页还够得着数据库、模型接口、SSH，所以要收紧。只放行 8080：

```bash
sudo bash deploy/wg-relay/wg-lockdown.sh on
```

另外允许管理员自己那个通道地址用 SSH：

```bash
sudo bash deploy/wg-relay/wg-lockdown.sh on --ssh 10.8.0.5 8080
```

看现在放行了什么：`status`；放开：`off`。它会把通道重启一下（断几秒），起不来会自动改回去。

**收紧要一直开着。** 门铃钥匙只能碰登录、收回的钥匙进不来、内网直连的对暗号，靠的都是界面那层 nginx 写的来源地址；后端自己的 8290 不经 nginx，来源地址可以随便编。

## 客户端用的钥匙

一次性准备一批（在打包客户端的那台 Mac 上）：

```bash
client/tools/keys.sh command
```

把打印出来的整段贴到云服务器上跑，得到加密的 `/root/rtqen-keys.p7`，拿回来解开：

```bash
client/tools/keys.sh unpack ~/Desktop/rtqen-keys.p7
```

得到两样，都在 `~/.rtqen-build/`：`doors/`（门铃钥匙，打包客户端时编进去）、`rtqen-keys-import.json`（在后台「系统设置 › 备份与远程接入 › 桌面客户端的钥匙」里导入，导完删掉）。快发完时 `POOL=200 client/tools/keys.sh command` 再来一遍，已有的会跳过。
