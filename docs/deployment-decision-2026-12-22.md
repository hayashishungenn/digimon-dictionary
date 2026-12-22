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
