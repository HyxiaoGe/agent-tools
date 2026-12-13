# 部署与运维

## 服务与端口

| 目录 | 服务 | dev 端口 | 说明 |
|---|---|---|---|
| `services/playground` | agent-tools-playground | 8101（仅本机；middleware_default 内按容器名访问） | `https://agent-tools.seanfield.org`：工具目录与在线试用；仅经网关调用工具，见 [接入与试用边界](../services/playground/README.md) |
| `gateway` | agent-tools-gateway | 8100（仅本机；middleware_default 内按容器名访问；外部经 `agent-tools.dev.seanfield.org`） | 统一入口：产品密钥鉴权、调用记账、`/image` `/search` `/reader` `/trends` `/amap` `/context7` `/weather` `/flyai` `/tmap` `/maps` `/sandbox` `/feishu` 转发 |
| `services/image` | image-service | 8090（host 网络） | 生图 / 改图，REST + MCP，产品密钥鉴权与用量记账 |
| `services/search` | search-service | 8080（仅 agent-tools-internal） | 多搜索源统一检索，REST `/search` 和 MCP 工具 `search_web`（`/search/mcp`，无状态）共用备用链、缓存和每日额度；自带 `search-redis` 存缓存与 Firecrawl 每日用量 |
| `services/reader` | reader-service | 8091（仅 agent-tools-internal） | 网页正文读取，REST `/read` 和 MCP 工具 `read_page`（`/reader/mcp`，无状态）共用读取调度和每日额度 |
| `services/trends` | trends-mcp | 3333（仅 agent-tools-internal） | TrendRadar 热榜 MCP（官方镜像转存，只读 dev 上 TrendRadar 的数据） |
| `services/amap` | amap-mcp | 3334（仅 agent-tools-internal） | 高德官方 MCP 的代理：注入密钥、只读白名单、配额用尽标记；付费服务，产品要在网关 `PRODUCTS` 的 `services` 里写明 |
| `services/context7` | context7-mcp | 3335（仅 agent-tools-internal） | Context7 官方 MCP 的代理：注入密钥、文档工具白名单、限流标记；密钥按账号限流，产品要在网关 `PRODUCTS` 的 `services` 里写明 |
| `services/weather` | weather-service | 8092（仅 agent-tools-internal） | 和风天气：持有 Ed25519 凭证签 JWT；MCP 工具 `get_weather`（`/weather/mcp`）和城市查询、逐日 / 逐小时预报的 REST 接口；按项目计费，产品要在网关 `PRODUCTS` 的 `services` 里写明 |
| `services/flyai` | flyai-adapter | 8093（仅 agent-tools-internal） | FlyAI 航班 / 高铁查询适配器：第三方 CLI 以隔离子进程运行、持有 API Key、字段投影；按用户并发隔离；付费服务，产品要在网关 `PRODUCTS` 的 `services` 里写明 |
| `services/tmap` | tmap-mcp | 3336（仅 agent-tools-internal） | 腾讯地图（腾讯位置服务）官方 MCP 的代理：注入密钥、只读白名单；按 key 计每日配额，产品要在网关 `PRODUCTS` 的 `services` 里写明 |
| `services/maps` | maps-service | 8094（仅 agent-tools-internal） | 地图组合层：MCP 工具 `place_search`、`route_compare`（`/maps/mcp`，无状态）；直接调高德、腾讯的 Web 服务，先高德后腾讯；每天的用量计数在 `services/maps/storage`；付费服务，产品要在网关 `PRODUCTS` 的 `services` 里写明 |
| `services/sandbox` | sandbox-service | 8095（仅 agent-tools-sandbox） | 沙箱执行：每条命令起一个 gVisor（`runsc`）隔离、断网的一次性容器，跑完就删；服务挂着宿主的 `/var/run/docker.sock`（等于宿主 root），所以不开端口，单独一个网络、里面只有它和网关；工作目录在 `services/sandbox/storage`，7 天没用自动清；产品要在网关 `PRODUCTS` 的 `services` 里写明 |
| `services/feishu` | feishu-service | 8096（仅 agent-tools-internal） | 飞书云文档（新版 `docx`）、知识库（`wiki`）与多维表格（`bitable`）MCP 服务（`/feishu/mcp`，无状态）及模式 B 内部 OAuth v3 换票接口（`/feishu/v1/oauth/token`）；支持应用身份（模式 A）与 `X-Feishu-User-Token` 用户令牌透传（模式 B）；产品要在网关 `PRODUCTS` 的 `services` 里写明 |

search / reader / trends / amap / context7 / weather / flyai / tmap / maps / feishu 自身不鉴权，只接入专用网络 `agent-tools-internal`（流水线 sync 步骤创建），只有网关能访问；其他容器和监控都经网关。sandbox 同样不鉴权，但不在这个网络里：`agent-tools-internal` 里的容器互相都能连，而 sandbox 手里有 docker.sock 和用户的文件，所以单独放在 `agent-tools-sandbox`（sync 步骤创建，`--internal`、不通外网），里面只有它和网关。各服务健康检查 `/search/health`、`/reader/health`、`/image/v1/health`、`/amap/health`、`/context7/health`、`/weather/health`、`/flyai/health`、`/tmap/health`、`/maps/health`、`/sandbox/health`、`/feishu/health` 经网关免密钥、不记账。

sandbox 依赖 dev 上装的 gVisor：`runsc` 在 `/usr/local/bin`，在 `/etc/docker/daemon.json` 的 `runtimes` 里登记（2026-11-11 装的 release-20261102.0，Docker 默认运行时仍是 `runc`；安装、回滚脚本和当时的配置备份在 dev 的 `~/gvisor-20261102.0/` 和 `/etc/docker/daemon.json.bak-20261111-before-gvisor`）。没装或没登记时 sandbox-service 照常启动，`/sandbox/health` 回 `ready: false`、`reason: runtime_missing`，跑命令回 503。

## 流水线

`.github/workflows/pipeline.yml`：PR 和 push `main` 时只在 dev 上检查有改动的服务；合入 `main` 后：

1. Windows 构建机（runner 标签 `agent-tools-build`）用 `docker buildx bake` 并行构建有改动的服务镜像并推到 ACR `seanfield/agent-tools-<服务>:<提交 SHA>`（`.github/scripts/windows-publish.ps1`；构建容器直连外网，实测比走代理或国内镜像源快）。
2. dev 上的部署目录 `~/project/agent-tools` 切到本次提交（compose 文件与 `.env`）。
3. dev 并行拉镜像部署各服务（`.github/scripts/deploy-from-acr.sh`），网关最后部署。容器用本地短名 `agent-tools/<服务>:<短 SHA>` 运行（`docker ps` 里不显示 ACR 长地址），同时标成 `agent-tools/<服务>:current`，在 dev 上手动 `docker compose up -d` 时沿用这个版本，不会重新构建。

`.github/` 有改动时所有服务都跑检查，但只有自身目录有改动的服务才重新构建、推送和部署；需要全量重部用下面的手动触发 `service=all`。dev 上为 agent-tools 注册了两个 runner 实例（`github-runner-agent-tools` 与 `github-runner-agent-tools-2`），检查和部署作业两两并行。

手动重新部署（例如改了 dev 上的 `.env`）：

```bash
gh workflow run pipeline.yml -R HyxiaoGe/agent-tools -f service=<all|gateway|image|search|reader|trends|amap|context7|weather|flyai|tmap|maps|sandbox|feishu|playground>
```

dev 上每个服务的 `.env` 放在部署目录对应的 `services/<name>/.env`（网关是 `gateway/.env`），不入库；生图结果与用量库在 `services/image/storage`，网关用量库在 `gateway/storage`，沙箱的工作目录在 `services/sandbox/storage`（里面的目录归 root 和 uid 10001，普通用户看不了、删不了）。

feishu 在模式 A（应用身份）下所有获准调用该服务的产品共用同一自建应用授权面，因此只给应用授权允许公开给这些产品的知识空间与文件夹；云盘导出落点文件夹（`FEISHU_DEFAULT_FOLDER_TOKEN`）需先在飞书客户端拉入应用群机器人并把文件夹分享给该群（设为「可编辑」），详见 [services/feishu/README.md](../services/feishu/README.md)。

## 历史

image / search / reader 三个服务分别从 `HyxiaoGe/image-service`、`search-service`、`reader-service` 用 `git subtree` 并入，保留原提交历史。

playground 的产品密钥与外部来源配置放在 `services/playground/.env`，当前按约定复用 Fusion 密钥，仅在页面后端使用，共享原产品的权限与额度。没有配置时页面正常展示、禁用运行；部署健康不等于所有工具已验收。公网域名 `agent-tools.seanfield.org` 经香港现有 SNI 中继、SSH 反向隧道进入 dev Nginx 的 8443，证书沿用 webroot 与自动续期；Nginx 模板见 `services/playground/deploy/nginx-playground.conf`。`PLAYGROUND_PUBLIC_ORIGIN` 填公网 HTTPS 来源，`PLAYGROUND_TRUSTED_PROXY_IP` 填 nginx-proxy 在 middleware_default 的实际 IP，转交确认后的访客地址供计数。每日次数保存在 compose 命名卷 `agent-tools-playground_playground-data`，发布和容器重建不清空。原 `agent-tools.dev.seanfield.org` 网关路由保持不变。独立试用产品作为可选方案，见该服务 README。
