# 下一阶段执行进度（2026-12-22 任务书）

> 按 `docs/digimon-dictionary-下一阶段执行任务书-2026-12-22.md` §2 协议回写：只追加，不回改历史节。每阶段验收全绿后提交推送 `main`。

## P0 基线冻结（2026-12-23 开工）

- 冻结点：HEAD `5ca25fd1f096e99662eed7dfbcb215b1abb3c436`，分支 `main`，upstream `origin/main`，ahead/behind 0/0。
- 既有脏工作区（原样保留，不修改不提交）：已修改 `.gitignore`、`AGENTS.md`、`CLAUDE.md`、`scripts/diagnose.py`、`scripts/self_check.py`、`scripts/sync_data.py`、`tests/integration/test_diagnose.py`、`tests/integration/test_incremental_sync.py`、`tests/integration/test_sync_failures.py`；未跟踪 5 份 2026-12-17/18 文档。上述文件后续阶段只叠加增量并单独列明。
- 环境：pwsh 7.7.0 / utf-8，uv 0.13.14，Python 3.14.3，Node v26.15.0，npm 11.21.3。
- 真实库：`data/digidex.sqlite` 不存在（`exists=false`）。历史值 1736/1316/420、snapshot 2026-08-16 仅作对拍参考，未复验。
- 验收实跑：
  - `uv run python scripts/diagnose.py --json` → exit 0（exists=false，manifest_present=false）。
  - `uv run pytest -q` → exit 0，405 tests collected（12 skipped 为 real-db 相关，无库自动跳过）。
  - `uv run python scripts/validate_data.py` → exit 1，`sqlite3.OperationalError: no such table: digimon`（无库时脚本经 `connect(DB_PATH)` 误建 4096 字节空文件后查询失败）。误建空库已删除，`data/` 恢复无库状态，该副作用单独记为 P5 `--db` 注入的前置证据。
  - `uv run python scripts/verify_samples.py --n 50` → exit 1，同因 `no such table: digimon`。
- 结论：P0 的副本复测前置条件（真实库副本）不满足。按任务书 §2.4 停在 P0 记录卡点，不进入需要真实库阈值的复测宣称；可继续的是与真实库无关的 hermetic 工作（P1 代码修复、P5 的 `--db` 注入与无库语义），但正式验收仍须在有副本后补跑并回写。`data/raw/dapi/list.json`（51000 条占位 D0…）为本地遗留原始快照，已被 `.gitignore` 的 `data/raw/` 忽略，不作数据源、不入仓。
- Go 影子 go/no-go：门槛数值待 P0 副本基线复测后预置；当前明确不立项。

## P1 管线 P0 开工记录（2026-12-23）

- 复现：临时 `DIGIDB_JSON` 数据集下 `DigiDbAdapter().fetch()` 抛 `AttributeError: 'DigiDbAdapter' object has no attribute '_report'`，与任务书 P1 步骤 1 一致；无数据集时走空返回不触发。
- 计划增量：`pipeline/sources/digidb.py` 继承 `SourceAdapter` 并补 `_report`；`pipeline/matching/matcher.py` 歧义记录补 slug/指纹且不建正式实体；`pipeline/core/schema.py` + `pipeline/merge/store.py` 增加 `fingerprint` 唯一索引与 `ON CONFLICT DO NOTHING`，并抑制 wontfix 指纹再生。全部避开 §1.1 既有改动文件（`sync_data.py` 仅在必要时最小叠加）。

## P1 管线 P0 完成记录（2026-12-23）

- 改动（本轮增量）：
  - `pipeline/sources/digidb.py`：`DigiDbAdapter` 继承 `SourceAdapter`，空数据集路径补 `_report(0,0,True)`；有数据集时 `_report(parsed, expected, True)` 现在可达（复现的 `AttributeError` 消失）。
  - `pipeline/matching/matcher.py`：歧义精确名命中多实体时隔离该记录（不建正式实体、不返回伪 slug），`add` 返回 `needs-review` 哨兵；审查载荷补 `candidate_slug` 与 SHA-256 `fingerprint`。精确匹配优先级不变。
  - `pipeline/core/schema.py`：v8 迁移自愈式补 `fingerprint` 列与部分唯一索引 `idx_review_fingerprint`。旧 v7 表（测试手搓的无该列模型）经 `create_schema` 的 DDL 先行后迁移补列，不再 `no such column`。
  - `pipeline/merge/store.py`：`queue_review` 按 (entity_type, entity_id, reason, canonical detail) 生成指纹并 `INSERT OR IGNORE`；部分唯一索引不能作 `ON CONFLICT(fingerprint)` 仲裁器（实测报错），已改用等价的忽略语义并注释。
  - `scripts/sync_data.py`（与 §1.1 既有改动同文件，仅叠加两处）：删除已被隔离语义取代的 `needs_review` 实体重入队循环；`_preserve_review_history` 列感知携带 `fingerprint`。该文件的既有 `_recover_uncommitted_publish` 大块未纳入本轮提交，仍留在工作区。
  - 测试：`tests/unit/test_digidb_adapter.py`（有/无数据集两例）、`tests/unit/test_review_fingerprint.py`（去重、wontfix 抑制、resolved 不复活）、`tests/unit/test_matcher.py` 歧义用例改为隔离语义断言。
- 验收：`uv run pytest -q` 全绿（405+ 新增 5 例，12 real-db 跳过）；`uv run ruff check`（本轮文件）全绿；`git diff --check` 干净。
- 未决：真实库副本复测（P0 第 2 步）仍缺副本，`validate_data`/`verify_samples` 的无库误建空库问题留待 P5 `--db` 注入时一并处理（脚本在无库时应明确报错而非建空文件）；`game_skill` 空表合法状态不变，digidb 修复后未匹配量的人工预期见任务书 P1 完成判据。
- 提交：本轮 8 文件已提交推送（见提交哈希回写）；`scripts/sync_data.py` 的 P1 两处增量与既有改动同文件暂不入提交，待既有改动单独收口时一并复核。

## P2 Schema v9（hermetic 部分）完成记录（2026-12-23）

- 改动：`SCHEMA_VERSION` 8→9；新增 `_migrate_v9`：在原地迁移中创建三张 M2M 反向索引 `idx_dt_type`、`idx_df_field`、`idx_dg_group`。`create_schema` 对全新库先跑 DDL 再迁移，索引由迁移统一创建（不在 DDL 重复声明，避免旧库路径不一致）。
- 故意未做（待真实库副本）：枚举 CHECK 重建迁移。理由：CHECK 需先在副本扫描存量非法值并归一为 `unknown`，再走“新建表+拷贝+换名”重建；把重建塞进原地迁移会在扫描/回退未备齐时把正式库置于风险中。扫描口径已在临时库验证（合法枚举集与 `pipeline/core/enums.py` 对齐，注入 bogus 行后计数为 1）。
- 故意未做（同上待副本）：属性多值表、`external_identifier`、slug 历史、`evolution_edge_source` 四项增量结构，须逐项以 `field_coverage` 对拍为门，不一揽子落地。
- 回退：v9 索引可由 `DROP INDEX` 无损移除；`user_version` 回退需配合索引删除，正式库升级前先备份（P6）。
- 验收：`uv run pytest -q` 全绿；ruff 全绿；临时库验证 `user_version=9` 且三索引在位。
- 证据：`data/reports/schema-v9-scan.json`（记录副本未到位与待办清单；`data/reports/` 被 .gitignore 忽略，仅作本地证据不入仓，报告结论以本进度文件为准）。
- 提交：`pipeline/core/schema.py` + 本进度文件；`data/reports/schema-v9-scan.json` 不入仓。

## P3 API（hermetic 部分）完成记录（2026-12-23）

- 搜索：trigram FTS 双写（`digimon_fts_trg` 与 legacy `digimon_fts` 并存，`rebuild_fts` 同步重建，fixture 旧库自动建表）。分层：exact（单语句 IN 变体集）→ alias-exact（单语句 IN）→ trigram 子串（≥3 字符变体，短路条件为 exact 层已满 `limit`）→ LIKE 回退（<3 字符或 trigram 缺表/失败）。短查询已测：单字「亚」、两字「Ag」经 LIKE 命中 agumon；「Agum」经 trigram 命中（unicode61 实测 0 命中，trigram 1 命中）。
- 筛选：list/count 仍为两次执行（WHERE 构造已共享同一参数集，但未合并为窗口计数单查），M2M 已有 v9 反向索引承接。窗口计数合并留待副本上用 EXPLAIN + 真实分布验证后再动，避免盲改回归。本阶段不宣称已合并。
- 进化：响应新增 `requested_depth` / `traversed_depth` / `truncated_at_level`（`depth` 保持旧语义=实际遍历层数）；取边加按层 LIMIT（剩余边预算）；截断时记录命中层级。旧测试（含节点预算边界的对抗用例）全绿。
- 详情开关：`GET /api/digimon/{id}?include_evolution=false` 跳过内嵌 BFS（返回 null），默认 true 不变。
- 缓存：meta/list/detail/evolution 带基于快照身份的强 ETag + `Cache-Control: private, max-age=60`，If-None-Match 命中回 304 空体；GZipMiddleware（≥1024 字节）。review 写端点与导出不走 ETag。图片端点缓存头本阶段未动（未确权图片维持现策略）。
- 验收：`uv run pytest -q` 全绿（含新增 5 例 P3 契约测试）；ruff 全绿；diff-check 干净。真实库同口径耗时对比（benchmark 前后）待 P0 副本到位后补跑，证据 `api-benchmark-after` 不在本阶段冒充。
- 提交：本阶段 5 文件 + 本进度文件；窗口计数与 benchmark 对比记为未决项。
