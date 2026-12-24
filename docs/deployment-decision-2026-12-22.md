# DigiDex 部署决策（P5，2026-12-22）

> 状态：**本阶段非目标**。公开部署未立项；本合同只钉死决策边界与前置条件，
> 待立项时直接引用，不在未定托管与鉴权的情况下宣称可部署。
> 对应任务书：`docs/digimon-dictionary-下一阶段执行任务书-2026-12-22.md` P5。

## 1. 决策摘要

| 项 | 决策 | 依据 |
|---|---|---|
| 部署形态 | 本地自用单进程（uvicorn + 只读 SQLite），本阶段不做公网部署 | `docs/roadmap.md` 待完成项仍为「公开部署」未勾选；当前 checkout 无真实库副本，发布门禁未闭环 |
| 前端托管 | 未定。`apps/web/vite.config.ts` 仍为 `adapter-auto`，其在目标环境的行为未定，不预设托管商 | 构建警告为既有状态（P4 已记录） |
| 写端点 | `POST /api/review/{id}/resolve` 在 `DIGIDEX_ENV=production` 默认 403 关闭，除非显式 `DIGIDEX_ALLOW_REVIEW_WRITES=1` | 无鉴权写路径，公开实例禁止暴露（`apps/api/main.py` `_review_writes_enabled`） |
| 只读连接 | API 读路径 `mode=ro` + `PRAGMA query_only=ON`；immutable 模式**不采用** | WAL 下 immutable 会隐藏未 checkpoint 数据，与原子发布/checkpoint 语义冲突 |
| 图片分发 | 按许可矩阵门禁；未确权图片 `Cache-Control: no-store`，不公开分发、不长缓存 | `data/reports/image-license-matrix.md`；官方图片不下载（`docs/sources.md`） |
| 健康检查 | `GET /api/health`（含 `db_ready`），不泄露路径（既有契约） | T5.1 |

## 2. 环境变量清单（立项时须逐项确认）

| 变量 | 默认 | 说明 |
|---|---|---|
| `DIGIDEX_DB` | `data/digidex.sqlite` | API/脚本共用的库路径；测试与夹具 E2E 用它注入 |
| `DIGIDEX_ENV` | 空（按非生产处理） | `production` 时关写端点、拒通配 CORS；`development` 允许通配 CORS |
| `DIGIDEX_CORS_ORIGINS` | `localhost:5173,4173` | 逗号分隔的允许来源；`*` 仅 development 下生效 |
| `DIGIDEX_ALLOW_REVIEW_WRITES` | 未设（production 下关） | production 下显式设 `1/true/yes` 才开写端点 |
| `DIGIDEX_IMAGES_DIR` | `<db-parent>/images` | 图片缓存根；与 DB 同卷部署时须持久化 |
| `DIGIDEX_HOST` / `DIGIDEX_PORT` | uvicorn 默认 | 仅部署脚本层面，本阶段不引入 |

注：`DIGIDEX_DB` 与 `DIGIDEX_IMAGES_DIR` 是代码中真实读取的变量；其余为部署约定，
立项时如需新增代码读取点须另立变更，不在本决策内虚构已实现。

## 3. 备份与恢复前置（发布/迁移前固定顺序）

```
uv run python scripts/backup_local.py [--with-images] [--keep N]
uv run python scripts/restore_local.py --dry-run   # 先演练
uv run python scripts/inspect_snapshot.py          # 临时目标核验
uv run python scripts/self_check.py --gate publish # 门禁全绿才升正式库
```

- `--keep N`：备份完成后修剪到最新 N 份（`0` = 删除全部旧备份，慎用）。
- `--with-images`：可选包含图片缓存（体积大，默认不含；正式库升级前至少备份 DB + manifest + 报告）。
- 图片备份范围与保留份数待立项时定；本阶段只固化顺序，不改脚本默认行为。

## 4. 立项前置条件（全部满足才开工）

1. 真实库副本到位，P0 基线复测完成（总数/完整性/耗时定锚）。
2. adapter 去向定案（`adapter-auto` 换具体 adapter 或明确静态预览托管），前端托管选定。
3. review 写端点策略定案：保持 production 默认关闭，或接入鉴权（不在本阶段实现）。
4. 图片许可矩阵逐源复核完成（见许可矩阵），未确权源的热链去留裁定。
5. 反代/TLS/健康检查与端口映射定案，并补一条部署冒烟（health + meta + 一次搜索）。

## 5. 非目标声明

本阶段不做：公网部署、反代/TLS 配置、CDN、容器化（无 Dockerfile/compose 为已核状态，
不虚构其存在）、账号与鉴权系统。上述任一项立项后另出任务书，不在本单内顺手实现。

## 6. 本地/生产安全配置补充（2026-12-24，Helium P0 整改）

`apps/api/main.py` 的写接口门禁改为 **默认拒绝**（fail-closed），不再以“非 `production` 即开启”判断：

| 场景 | `DIGIDEX_ENV` | `DIGIDEX_ALLOW_REVIEW_WRITES` | 复核写端点 `POST /api/review/{id}/resolve` | CORS 通配 `*` |
|---|---|---|---|---|
| 本地开发（推荐） | `development`（或 `dev` / `local` / `test`，首尾空格与大小写容忍） | 未设 | **开启（200）** | 允许（仅 `development`） |
| 本地/测试显式 opt-in | 未设 / 任意 | `1` / `true` / `yes` / `on` | 开启 | 否（默认 localhost 白名单） |
| 生产（推荐） | `production` 或未设/拼错/未知（如 `prod`、`production `、`staging`） | 未设 | **关闭（403）** | 否 |
| 受信任实例显式开启 | 任意（含 `production`） | `1` / `true` / `yes` / `on` | 开启 | 否 |

- `DIGIDEX_ENV` 统一 `.strip().lower()`；未设置、带空格、拼错、未知值一律按“非本地”处理并拒绝写接口。
- **CORS 不是写接口的保护**：非浏览器客户端不受 CORS 约束，写端点始终由服务端 `_review_writes_enabled()` 门禁控制；当前不提供账号鉴权，公开实例不得开启写端点。
- 本地启动脚本 `scripts/dev.ps1` 为 API 进程设置 `DIGIDEX_ENV=development`（仅本地开发）；不得把该变量带到公开部署。
- 夹具 E2E（`apps/web/playwright.config.ts`）同样显式设置 `DIGIDEX_ENV=development`；真实库 E2E 与生产配置保持未开启写端点。
- 写操作（API resolve、CLI resolve、逆向入库、图片下载、音译 `--apply`）均在 `sync_lock(db_lock_path(db))` 内执行；写后刷新 published manifest/report 的 `db_sha256`/`report_sha256` 以使 `diagnose`/`self_check --gate publish` 持续一致。
