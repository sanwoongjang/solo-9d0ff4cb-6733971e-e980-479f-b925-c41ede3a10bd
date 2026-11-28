# 管理入口试改台（本地 HTTP 网关）

值班员远程改网关时，最怕的是管理入口断线后改不回来。这个项目提供一个本地
Flask 网关 + 网页控制台：先在**限时试改**里把管理入口临时指向新目标，只有经
本次试改路径探测成功，才能在限时内确认并落库；超时、取消或进程重启都会自动
恢复上次已确认的目标。

## 快速开始

```bash
docker compose up --build -d
# 打开 http://localhost:8000
```

首次启动会在 SQLite 中写入两个默认目标（`http://mock-normal:8080`）。数据保存
在命名卷 `gateway-data` 的 `/data/gateway.db` 中，重建容器不会丢失已确认配置。

预置的转发目标：

| 预置 | 容器地址 | 行为 |
| --- | --- | --- |
| 正常 | `http://mock-normal:8080` | 立即返回 200 |
| 慢响应 | `http://mock-slow:8080` | 约 5 秒后返回 |
| 不可达 | `http://mock-unreachable:8080` | 该端口无监听，连接被拒绝 |
| 备份站 | `http://mock-backup:8080` | 收到字节即落盘，可延迟回执（默认 3 秒） |

在网页“发起试改”里点预置按钮即可填入地址。确认时限默认 60 秒，可通过
`DEADLINE_MIN_SECONDS` / `DEADLINE_MAX_SECONDS` 调整范围。

## 可靠备份上传（/app/backup）

旧备份站一收到上传字节就开始写盘，截断的请求会留下损坏的半截文件。网关口
`/app/backup` 把“收齐并校验”作为转发前提：

1. 请求必须携带唯一的 `Content-Length` 和 `X-Expected-Sha256`（64 位十六进制）；
   不带长度的 chunked 上传直接返回 411。
2. 网关按声明长度，先在**进程内共享的暂存字节额度**里预留，再开始读正文；额度
   不足立即返回 507，不缓冲任何字节。
3. 收齐整个请求体，实际字节数必须等于 `Content-Length`，截断返回 400。
4. 对收到的字节计算 SHA-256，与预期不符返回 422，**绝不转发**。
5. 长度与摘要都通过后，才向备份站 `<BACKUP_TARGET>/backup` 发一次 POST，带同样
   的 `Content-Length` 和未改动的原始字节，以及校验用的 `X-Expected-Sha256`。
6. 预留额度在整个转发期间持续占用；备份站回包结束、或上传/转发任一步失败后
   立即归还（`finally` 保证）。并发提交共用同一份额度，已受理的包照常处理，
   余额不足的新包被拒收。

面板“备份上传”卡片可选择文件、一键按文件计算 SHA-256（也可手工填写）、查看
实时额度，并展示拒收原因（含剩余额度）或备份站的真实回执（状态码、耗时、
响应体预览）。

curl 示例：

```bash
# 正常提交
head -c 1024 /dev/urandom > blob.bin
SHA=$(sha256sum blob.bin | cut -d' ' -f1)
curl -s -X POST localhost:8000/app/backup \
  -H "X-Expected-Sha256: $SHA" \
  -H "Content-Type: application/octet-stream" \
  --data-binary @blob.bin
# 坏摘要 -> 422 sha256_mismatch，且备份站收不到任何请求
curl -s -X POST localhost:8000/app/backup -H "X-Expected-Sha256: $(printf 'a%.0s' {1..64})" --data-binary @blob.bin
```

## 网页与接口

打开 `/` 是控制台，包含：

- 当前“已保存”和“实际生效”的管理入口目标，以及业务入口目标；
- 发起试改（目标 + 确认时限，同一时间只允许一笔试改）；
- 进行中试改的倒计时、探测框和“确认并保存 / 取消试改”；
- 业务入口独立保存；
- 最近的配置审计记录。

网关转发路径：

| 路径 | 用途 |
| --- | --- |
| `/mgmt/...` | 管理入口流量。试改期间临时指向候选目标，确认前不落库 |
| `/app/...` | 业务入口流量，使用已保存的业务目标 |
| `/app/backup` | 备份上传专用入口：先缓冲全文并核对 SHA-256，通过后才转发到备份站 |
| `/mgmt-trial/<试改编号>/probe?path=/x` | 唯一计入确认的探测路径，绑定当前试改并转发到候选目标 |

JSON 接口（控制台使用，也可用 curl）：

```bash
curl -s localhost:8000/api/status
curl -s -X POST localhost:8000/api/trials -H 'Content-Type: application/json' \
  -d '{"target":"http://mock-normal:8080","deadline_seconds":60}'
curl -s 'localhost:8000/mgmt-trial/<id>/probe?path=/health'
curl -s -X POST localhost:8000/api/trials/<id>/confirm
curl -s -X POST localhost:8000/api/trials/<id>/cancel
curl -s -X POST localhost:8000/api/config/business -H 'Content-Type: application/json' \
  -d '{"target":"http://mock-slow:8080"}'
curl -s 'localhost:8000/api/history?limit=20'
```

## 安全规则（代码中的实现位置）

| 规则 | 实现 |
| --- | --- |
| 同一时间只开一笔试改 | `TrialManager._trial` 单槽位 + 状态锁；第二笔返回 409 |
| 确认前候选目标不落库 | 候选只存在进程内存的 `Trial` 中；SQLite 只写确认值 |
| 只有本次试改路径的探测成功才能确认 | `/mgmt-trial/<id>/probe` 绑定当前试改编号；探测结果必须 `ok`、属于同一试改、且在时限内完成（`TrialManager.probe`） |
| 确认须在限时内 | `TrialManager.confirm` 用单调时钟校验 `expires_mono` |
| 超时回退 | 每次读取路由/状态时 `_expire_locked` 丢弃过期试改；管理入口回到已保存值 |
| 重启回退 | 试改状态只在内存；启动时 `ConfigStore.discard_open_trial` 清掉上次未确认的标记并记审计 |
| 晚到的探测不能用于下一笔 | 探测结果带发起时的试改编号，完成时编号或时限不匹配即丢弃（`counts_for_confirmation=False`） |
| 试改期间可改业务入口 | 业务目标直接写 SQLite，独立于管理试改快照 |
| 管理回退保留业务改动 | 回退/超时/确认都只操作 `management_target` 键 |

另外：

- 单进程约束：试改状态在进程内存中，因此同一数据库只允许一个网关进程。
  `gateway/instance_lock.py` 用 `flock` 拒绝第二个进程；Dockerfile 固定
  `--workers 1`。
- 目标地址校验：只允许 `http`/`https`，拒绝带用户名密码、片段和空白的目标；
  探测路径只能是相对路径，防止绕过候选目标。
- 探测与转发都不自动跟随上游 3xx，真实应答（含 4xx/5xx）原样返回；只有 2xx/3xx
  才算探测成功。
- 每次试改开始、探测、确认、超时、取消、重启丢弃都会写审计记录。

## 本地开发与自测

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q                       # 56 个自测
python -m gateway.app           # 开发时直接跑（默认 :8000，数据库 /data）
```

自测使用真实的 Flask 应用、真实 SQLite 文件和本地真实 HTTP 上游，没有 mock
转发路径；覆盖正常确认、失败/500/超时探测、单笔试改、超时回退、进程重启回退、
晚到探测隔离、业务改动保留、网关路由、输入校验、单实例锁，以及备份上传的
正常提交、坏摘要/截断/缺长度/超限拒收、共享额度并发争用、转发失败与回包后
额度归还、备份站错误回执透传。

## 配置项

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `GATEWAY_DB` | `/data/gateway.db` | SQLite 路径 |
| `DEFAULT_MANAGEMENT_TARGET` | `http://mock-normal:8080` | 首次启动的默认管理目标 |
| `DEFAULT_BUSINESS_TARGET` | `http://mock-normal:8080` | 首次启动的默认业务目标 |
| `PRESET_TARGETS` | 三个预置 | JSON 数组，覆盖网页预置按钮 |
| `DEADLINE_MIN_SECONDS` | `5` | 确认时限下限 |
| `DEADLINE_MAX_SECONDS` | `300` | 确认时限上限 |
| `PROBE_TIMEOUT_SECONDS` | `10` | 单次探测超时 |
| `FORWARD_TIMEOUT_SECONDS` | `20` | 转发请求超时 |
| `BACKUP_TARGET` | `http://mock-backup:8080` | 备份站地址，网关转发到其 `/backup` 路径 |
| `BACKUP_TIMEOUT_SECONDS` | `30` | 备份转发（含备份站延迟回执）超时 |
| `STAGING_QUOTA_BYTES` | `16777216`（16 MiB） | 所有并发备份共用的暂存字节总额度 |
| `BACKUP_MAX_UPLOAD_BYTES` | `16777216`（16 MiB） | 单个备份包的声明大小上限 |
| `MOCK_BACKUP_DELAY_SECONDS` | `3`（仅备份站容器） | 备份站落盘后延迟多少秒再回执 |

## 目录

```
gateway/
  app.py             Flask 路由、网页、转发、/app/backup 备份入口
  backup.py          备份缓冲、长度/SHA-256 校验、单次转发与额度生命周期
  staging.py         进程内共享暂存字节额度（预留/归还/快照）
  trial.py           单笔试改状态机（确认/回退/晚到隔离）
  config_store.py    SQLite 配置与审计
  forwarding.py      HTTP 转发与探测
  validation.py      输入校验
  instance_lock.py   单进程锁
  templates/panel.html, static/
mocks/app.py         预置正常/慢/不可达上游 + mock-backup 备份站
tests/               自测（test_gateway.py 37 项，test_backup.py 19 项）
docker-compose.yml   gateway + 三个预置上游 + 备份站
```

## 已知限制与余项

- **本环境没有 Docker**，`docker compose up --build` 与镜像构建未在本机实测；
  compose 文件经过 YAML 结构校验，备份链路则用本机真实 HTTP 进程做了端到端
  实测（正常提交、坏摘要、截断、缺长度、额度争用、转发失败、错误回执）。请在
  有 Docker 的机器上再跑一次 `docker compose up --build`。
- 试改状态与暂存额度都在单进程内存中，不支持多副本/多 worker 横向扩展（设计
  如此，且有启动锁保护）；多副本部署需要把额度改为共享存储（如 Redis）。
- 备份正文整体缓冲在网关内存中，受 `STAGING_QUOTA_BYTES` 与
  `BACKUP_MAX_UPLOAD_BYTES` 双重约束；不支持超过单包上限的超大文件或流式
  透传（流式无法在转发前完成全文 SHA-256 校验）。
- 网页没有身份认证，定位为“本地值班台”，不要直接暴露到公网；生产使用应在
  前面加认证/反代。
- 网关按普通反向代理转发，不重写上游返回的 `Location`/HTML 内绝对链接；若
  目标应用本身依赖绝对 URL，需要额外配置。
- 未实现：多用户并发操作锁、试改历史列表（只保留最近审计）、备份记录持久化
  （当前只在响应中返回回执，不另建备份审计表）、WebSocket 实时推送（网页用
  轮询刷新额度与状态）。
