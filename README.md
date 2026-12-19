# Proxy Relay

把 Telegram 公开频道的代理链接（`t.me/proxy?...`）自动转发到自己群的 Bot，带 Web 后台可自定义转发内容。

## 特点

- **不需要入频道 / 不需要频道管理员权限**：直接抓 `t.me/s/<channel>` 公开预览页
- **Web 后台**：`http://<ip>:8080`，单页控制台（登录保护）
- **转发内容可自定义**：前缀/后缀文本、包含/排除正则、固定说明链接、单条最大链接数
- **可预览**：保存前先看渲染效果
- **去重**：同一条消息不会重复推送
- **Docker 部署**：一条 `docker compose up -d` 跑起来

## 快速开始

### 1. 准备

- 在 [@BotFather](https://t.me/BotFather) 创建 bot，记下 `BOT_TOKEN`
- 把 bot 拉进你的目标群（超级群一般 `chat_id` 是 `-100` 开头）

### 2. 部署

```bash
git clone https://github.com/fengwei0789/proxy-relay.git
cd proxy-relay
cp .env.example .env
# 编辑 .env：填 BOT_TOKEN、TARGET_CHAT_ID、WEB_PASS、SECRET_KEY
docker compose up -d
```

或者直接用 GHCR 镜像：

```bash
docker pull ghcr.io/fengwei0789/proxy-relay:latest
```

### 3. 打开后台

```
http://<服务器IP>:8080
```

用户名 `WEB_USER`（默认 admin），密码 `WEB_PASS`。

## 后台功能

| 项 | 说明 |
|---|---|
| 源频道 | 公开频道 username（如 `proxy_pub`） |
| 目标群 chat_id | 你的群 ID |
| Bot Token | BotFather 给的 |
| 轮询间隔 | 秒，建议 ≥ 60 |
| 单条最多链接数 | 0 = 全部 |
| 启用转发 | 总开关 |
| 相同消息不重复发送 | 去重 |
| 前缀/后缀 | 支持 `{date}` `{time}` 占位 |
| 固定说明/链接 | 插在链接块之前 |
| 包含正则 | 仅匹配的链接才转发 |
| 排除正则 | 匹配则跳过 |

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `SOURCE_CHANNEL` | proxy_pub | 源频道 username |
| `BOT_TOKEN` | - | Telegram bot token |
| `TARGET_CHAT_ID` | - | 目标群 chat id |
| `POLL_INTERVAL` | 90 | 轮询秒数（后台可改） |
| `WEB_USER` | admin | 后台登录用户名 |
| `WEB_PASS` | - | 后台登录密码 |
| `WEB_PORT` | 8080 | 后台端口 |
| `SECRET_KEY` | - | 会话签名密钥 |
| `DATA_DIR` | /data | 配置与状态目录 |

> `.env` 千万不要提交到仓库（已在 `.gitignore`）。更保险的做法：在后台把 token 改掉后，`.env` 里都不用留。

## 构建镜像

推送到 `main` 分支会自动通过 GitHub Actions 构建并推到 GHCR：

```
ghcr.io/fengwei0789/proxy-relay:latest
```

本地构建：

```bash
docker compose build
```

## Oracle Cloud / 端口冲突

甲骨文服务器（8080 常被别的 bot 占着）部署说明见 [docs/oracle-部署.md](docs/oracle-部署.md)。

要点：compose 已把宿主机端口改成 `8081:8080`；如果没有 GHCR 登录，直接 `git clone` 后 `docker compose up -d --build` 本地构建。
