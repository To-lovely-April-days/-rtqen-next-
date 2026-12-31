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

### 4. 放安装文件

安装文件是官方 v1.1.0 的 `docker` 文件夹（一定要和镜像同一个版本），打成了 `ragflow-1.1.0.zip`，里面网页端口已经改成 8180 / 8143，也已经允许连公司内部的模型地址。传到服务器的 `/srv/rtqen-next/` 里。

```bash
sudo mkdir -p /srv/ragflow && sudo chown $USER /srv/ragflow
```

```bash
unzip -q -o /srv/rtqen-next/ragflow-1.1.0.zip -d /srv/ragflow
```

### 5. 换掉默认密码

默认密码是公开的，这些端口公司内网又都连得到。**一定要在第一次启动之前做，只做一次**。新密码只写进 `.env`，不显示：

```bash
cd /srv/ragflow/ragflow-1.1.0/docker && P=$(openssl rand -hex 16) && sed -i "s/=infini_rag_flow$/=$P/; s/^ADMIN_DEFAULT_PASSWORD=admin$/ADMIN_DEFAULT_PASSWORD=$P/" .env
```

检查。应该输出 `0`（没有默认密码了）：

```bash
grep -cE '=infini_rag_flow$|^ADMIN_DEFAULT_PASSWORD=admin$' /srv/ragflow/ragflow-1.1.0/docker/.env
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

然后在 RAGFlow 网页上注册第一个账号，打开 `http://服务器地址:8180/integrations/model`，选 **VLLM**，加三个。**实例名称要照表里填**，我们的程序按这个名字找重排模型：

| 实例名称 | 模型 | 基础 URL |
|---|---|---|
| `chat` | `meta-models/Muse-Glimmer-1.5-30B-NVFP4` | `http://host.docker.internal:8000/v1` |
| `embedding` | `BAAI/bge-m3` | `http://host.docker.internal:8001/v1` |
| `rerank` | `BAAI/bge-reranker-v2-m3` | `http://host.docker.internal:8002/v1` |

API Key 随便填一个（比如 `x`）。三个都保存后，在同一页的「设置默认模型」里各选上。没设默认的向量模型，资料库建不起来。

重排那个的名字要是和表里不一样，`/srv/rtqen-next/deploy/.env` 里的 `RAGFLOW_RERANK_ID` 要跟着改（`模型名@实例名称@VLLM`）。

最后到 `http://服务器地址:8180/user-setting/api` 创建一个密钥，填进 `/srv/rtqen-next/deploy/.env` 的 `RAGFLOW_API_KEY`。

### 9. 注册完第一个账号后，把注册关掉

```bash
sed -i 's/^REGISTER_ENABLED=1$/REGISTER_ENABLED=0/; s/^ENABLE_REGISTER=1$/ENABLE_REGISTER=0/' .env && docker compose up -d
```

同事不直接用 RAGFlow 的页面，它只给我们的后端调用。

### 10. 让它读得快一些、收得下大文件

它默认一次只读一份、认字只用一个核心，单个文件最多 128 MB（我们自己允许 200 MB）。下面是按 24 核的服务器定的，认字最多用 12 个核心：

```bash
cd /srv/ragflow/ragflow-1.1.0/docker && cp .env .env.before-speed && printf '\nMAX_DOCUMENT_UPLOAD_SIZE=536870912\nRAGFLOW_INGESTOR_CONCURRENT_WORKERS=6\nRAGFLOW_INGESTOR_PAGE_CONCURRENCY=8\nRAGFLOW_DEEPDOC_INFERENCE_CONCURRENCY=6\nRAGFLOW_DEEPDOC_INFERENCE_CPU_CORES=12\n' >> .env && docker compose up -d
```

只执行一次。数字写错它会起不来：`WORKERS` 1～256，`PAGE_CONCURRENCY` 1～16，`INFERENCE_CONCURRENCY` 不能大于 `CPU_CORES`，`CPU_CORES` 不能大于服务器核心数。大小要写纯数字，写 `512MB` 不认。

有文件把它弄得反复重启的话，在它网页上停掉那一份，再 `docker compose restart ragflow-cpu`。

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
