# RAGFlow 装到公司服务器（2026-12-31 准备）

**这套命令没在服务器上跑过。** 是对照 RAGFlow v1.1.0 仓库里的安装文件写的。每一步跑完把屏幕上的结果贴回来，有问题当场改。

## 装哪个版本

v1.1.0（现在最新的正式版）。

要知道的一点：RAGFlow 从 1.0 起内部重写过，和 0.x 的老版本不是一回事。你之前试用觉得「图片里的字都能认出来」的那个，如果是 0.x 的版本，装完要重新试一遍认图，不能直接当作一样好。

## 它会起哪些东西、占哪些端口

一共 6 个容器：RAGFlow 本身、Elasticsearch（存检索内容）、MySQL（存账目）、MinIO（存原文件）、kvrocks（缓存）、NATS（排队）。

| 用途 | 原来的端口 | 我们用 | 说明 |
|---|---|---|---|
| RAGFlow 网页 | 80 / 443 | **8180 / 8143** | 改掉，免得占用服务器的 80/443 |
| RAGFlow 接口（后端调它用这个） | 9380 | 9380 | |
| RAGFlow 管理接口 | 9381 | 9381 | |
| Elasticsearch | 1200 | 1200 | |
| MySQL | 3306 | 3306 | |
| MinIO | 9000 / 9001 | 9000 / 9001 | |
| kvrocks | 6379 | 6379 | |
| NATS | 4222 / 8222 | 4222 / 8222 | |

老系统占的是 8080、8081、8082、8090、8091、8093，模型占 172.17.0.1 的 8000–8003，和上面都不重。但服务器上还有没有别的东西占了 3306、6379、9000 这些常见端口，我这边看不到，所以第 1 步先查。

机器够用：RAGFlow 建议 16 GB 内存、50 GB 硬盘起步，不占显卡（模型用公司现成的）。

## 步骤

### 1. 查端口有没有被占

```bash
ss -ltn | grep -E ':(8180|8143|9380|9381|1200|3306|9000|9001|6379|4222|8222)\s'
```

什么都不输出 = 都空着，往下走。有输出就贴给我，我换端口。

### 2. 看硬盘够不够

```bash
df -h /srv
```

### 3. 调一个系统设置（Elasticsearch 要求的）

```bash
sudo sysctl -w vm.max_map_count=262144
```

```bash
echo 'vm.max_map_count=262144' | sudo tee -a /etc/sysctl.conf
```

第二条是让重启后还生效。

### 4. 下载安装文件

```bash
sudo mkdir -p /srv/ragflow && sudo chown $USER /srv/ragflow && cd /srv/ragflow
```

```bash
curl -L -o ragflow-v1.1.0.tar.gz https://github.com/infiniflow/ragflow/archive/refs/tags/v1.1.0.tar.gz
```

```bash
tar xzf ragflow-v1.1.0.tar.gz && cd ragflow-1.1.0/docker && ls
```

应该能看到 `.env`（要 `ls -a` 才显示）、`docker-compose.yml` 等。
如果 GitHub 下不动，告诉我，我把这个 `docker` 文件夹打成一个小包，你传上去。

### 5. 改设置（在 `/srv/ragflow/ragflow-1.1.0/docker` 里）

改网页端口：

```bash
sed -i 's/^SVR_WEB_HTTP_PORT=80$/SVR_WEB_HTTP_PORT=8180/; s/^SVR_WEB_HTTPS_PORT=443$/SVR_WEB_HTTPS_PORT=8143/' .env
```

允许它连公司内部的模型地址（新版默认不许连内部地址，不开这个就接不上公司模型）：

```bash
sed -i 's/^ALLOW_ANY_HOST=0$/ALLOW_ANY_HOST=1/' .env
```

把默认密码换成随机的（默认密码是公开的，而且这些端口公司内网都能连到）：

```bash
P=$(openssl rand -hex 16); sed -i "s/=infini_rag_flow$/=$P/; s/^ADMIN_DEFAULT_PASSWORD=admin$/ADMIN_DEFAULT_PASSWORD=$P/" .env; echo "新密码：$P"
```

把打印出来的密码记下来。**这一步必须在第一次启动之前做**，启动过再改就不生效了。

检查改对了没有：

```bash
grep -E '^(SVR_WEB_HTTP_PORT|SVR_WEB_HTTPS_PORT|ALLOW_ANY_HOST|RAGFLOW_IMAGE|MYSQL_PASSWORD|ADMIN_DEFAULT_PASSWORD)=' .env
```

### 6. 拉镜像（走 daocloud 转发，后台跑）

```bash
nohup sh -c 'for i in library/elasticsearch:8.11.3 library/mysql:8.0.40 library/nats:2.14.2 apache/kvrocks:2.16.0 pgsty/silo:RELEASE.2026-08-06T00-00-00Z infiniflow/ragflow:v1.1.0; do docker pull docker.m.daocloud.io/$i && docker tag docker.m.daocloud.io/$i ${i#library/} || echo "失败 $i"; done; echo 全部结束' > /srv/ragflow/pull.log 2>&1 &
```

看进度：

```bash
tail -n 5 /srv/ragflow/pull.log
```

看到「全部结束」且没有「失败」就好了。daocloud 不是什么镜像都转发，哪个失败了贴给我（RAGFlow 自己那个镜像官方另有华为云、阿里云的地址可以换）。

确认 6 个镜像都在：

```bash
docker images | grep -E 'elasticsearch|mysql|nats|kvrocks|silo|ragflow'
```

### 7. 启动

```bash
cd /srv/ragflow/ragflow-1.1.0/docker && docker compose up -d
```

```bash
docker compose ps
```

```bash
docker compose logs --tail 30 ragflow-cpu
```

第一次启动要一两分钟。都显示 running / healthy 之后，在公司电脑浏览器打开 `http://服务器地址:8180`。

### 8. 接公司的模型

先确认从 RAGFlow 容器里连得到模型（三条都应该返回一段带模型名的文字）：

```bash
docker compose exec ragflow-cpu curl -s http://172.17.0.1:8000/v1/models
```

```bash
docker compose exec ragflow-cpu curl -s http://172.17.0.1:8001/v1/models
```

```bash
docker compose exec ragflow-cpu curl -s http://172.17.0.1:8002/v1/models
```

然后在 RAGFlow 网页上注册第一个账号，进「模型提供商」，选 **VLLM**，加三个：

| 类型 | 模型名 | 地址 |
|---|---|---|
| 对话（chat） | `meta-models/Muse-Glimmer-1.5-30B-NVFP4` | `http://172.17.0.1:8000/v1` |
| 向量（embedding） | `BAAI/bge-m3` | `http://172.17.0.1:8001/v1` |
| 重排（rerank） | `BAAI/bge-reranker-v2-m3` | `http://172.17.0.1:8002/v1` |

密钥随便填一个（比如 `x`）。加完在「系统模型设置」里把这三个设成默认。

这一步页面上具体叫什么、点哪里，我没见过 v1.1.0 的实际页面，到时候你截图给我，我跟着说。
模型名以第 8 步 curl 返回的为准；如果 VLLM 这一项加不上，换「OpenAI-API-Compatible」那一项，填法一样。

### 9. 注册完第一个账号后，把注册关掉

```bash
sed -i 's/^REGISTER_ENABLED=1$/REGISTER_ENABLED=0/; s/^ENABLE_REGISTER=1$/ENABLE_REGISTER=0/' .env && docker compose up -d
```

同事不直接用 RAGFlow 的页面，它只给我们的后端调用。

## 还没定、装好后要试的

- 认图认字：拿几份有图的资料试，看 RAGFlow 自带的解析够不够好；不够的话它可以接 MinerU（老系统现在用的那个）。
- 能不能看图说话：取决于公司的对话模型认不认图，没问过。
- 出处页码对不对得上。
- 按文件清单限定范围去查，文件多了慢不慢。

## 要停掉或卸掉

停（数据留着）：

```bash
cd /srv/ragflow/ragflow-1.1.0/docker && docker compose down
```

它和老系统是完全分开的两套，停它不影响老系统。
