# goose 程序包放这里（可选）

构建后端镜像时要把 goose 的 Linux 程序装进去。`fetch_goose.py` 做这件事：

1. 这个文件夹里有 `goose-binary-linux-x64-1.64.0.tgz` 就直接用，不联网；
2. 没有就去下：先国内的 npm 转发（npmmirror），不行再去官方 npm 仓库；
3. 下来的包核对校验值，对不上就停。

服务器两个地址都下不动时：在能上网的电脑上下载下面这个文件，传到服务器的这个文件夹里，再构建。

```
https://registry.npmjs.org/@aaif/goose-binary-linux-x64/-/goose-binary-linux-x64-1.64.0.tgz
```

`.tgz` 文件不进 git（文件比较大）。
