# Oracle Cloud 部署说明（无 GHCR 登录版）

> 适用：甲骨文服务器上 `docker pull` 拉私有镜像会报 401 的情况。
> 方案：直接在服务器上 `git clone` → 本机 `docker compose build`。不依赖 ghcr 登录，也不用把镜像注册到任何仓库。

## 一、部署步骤

```bash
# 1. 建目录
mkdir -p /root/proxy_relay && cd /root/proxy_relay

# 2. 拉代码（公开仓库，无需凭据）
git clone https://github.com/fengwei0789/proxy-relay.git .

# 3. 配置
cp .env.example .env
vi .env
```

`.env` 至少填这些：

```ini
SOURCE_CHANNEL=proxy_pub
BOT_TOKEN=你的bot token
TARGET_CHAT_ID=-100xxxxxxxxxx      # 目标群 chat_id
WEB_USER=admin
WEB_PASS=换一个强密码
WEB_PORT=8080
SECRET_KEY=随便一长串随机字符
DATA_DIR=/data
```

> 多任务版：`SOURCE_CHANNEL`/`BOT_TOKEN`/`TARGET_CHAT_ID` 只作为启动时「默认任务」的初始值。
> 启动后打开后台，点「+ 新建任务」即可为别的源频道配独立的目标群/Bot Token/模板，
> 保存在 `./data/config.json`，**不需要改 `.env`、不需要重启**。
> 旧版单任务 `data/config.json` 会在启动时自动迁移成列表里的「默认任务」。

```bash
# 4. 构建并启动（compose 里已把宿主机端口映射成 8081）
docker compose up -d --build

# 5. 看日志
docker logs -f tg-proxy-relay
```

## 二、端口注意

- 甲骨文上 8080 已经被旧的 `tg-relay-bot` 占用，所以 `docker-compose.yml` 里映射的是 **`8081:8080`**（宿主机 8081 → 容器 8080）。
- OCI 安全列表默认只放了 8080 入站，**要在 OCI 控制台加一条 8081 的入站规则**，否则网页打不开：

  OCI 控制台 → VCN → 子网 → 安全列表 → 添加入站规则：源 `0.0.0.0/0`，协议 TCP，目标端口 `8081`

- 若不想开 8081，也可以改 `.env` 里 `WEB_PORT` + compose 端口映射保持一致即可。

> 说明：`docker-compose.yml` 里 `build: .` 表示"用当前目录的 Dockerfile 本地构建"，**不依赖任何仓库/镜像源**。所以不用管 GHCR 注册表，clone 下来直接 `docker compose up -d --build` 就能跑。
> 如果哪天要拉 GHCR 镜像，把 `build: .` 注释掉、改用 `image: ghcr.io/fengwei0789/proxy-relay:latest` 即可。

## 三、打开后台

```
http://132.145.124.8:8081
```

用 `.env` 里的 `WEB_USER` / `WEB_PASS` 登录。

## 四、关于 GHCR 镜像（备用）

仓库已配置 GitHub Actions，每次 push 到 `main` 会自动构建 `ghcr.io/fengwei0789/proxy-relay:latest`（amd64 + arm64）。

不过 GHCR 的包默认是私有的，甲骨文上 `docker pull` 会 401。要用镜像的话，先登录一次：

```bash
echo <你在 GitHub 生成的一个带 read:packages 权限的 token> | \
  docker login ghcr.io -u fengwei0789 --password-stdin
```

然后 `docker compose pull && docker compose up -d` 即可。不想折腾就用第一部分的本地构建方案，效果一样。
