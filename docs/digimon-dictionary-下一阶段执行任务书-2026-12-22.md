# DigiDex 下一阶段执行任务书（架构优化 · persistent 自执行版，2026-12-22）

> 定位：在现有五源管线与图鉴之上，按“数据最全、最流畅”推进下一阶段。本文件本身即为 persistent mode 自执行任务书：执行者按第 2 节协议逐阶段连续执行，验收全绿才进入下一阶段，不需要逐项人工确认。调研依据见第 3 节与附录 A。
>
> 本单只下发任务，不做代码改动。执行期全部改动只走本任务书所列阶段；调研结论中标注为“未核实”的事项不得当作既成事实推进，须先按对应阶段的验证步骤补证。

## 1. 基线与边界

### 1.1 仓库基线

- 根目录 `D:/Projects/digimon-dictionary`，分支 `main`，HEAD `c898a6b09ea3d3af895d559b447c3dfb880a5df4`（`docs: 补充中英双语 README 与仓库简介`），远端 `origin` = `https://github.com/hayashishungenn/digimon-dictionary.git`，本地与远端提交一致（各 0 领先/落后，出单时已核，未刷新远端时以执行前复核为准）。
- 工作区存在既有未提交改动（出单时快照）：已修改 `AGENTS.md`、`CLAUDE.md`、`scripts/diagnose.py`、`scripts/self_check.py`、`scripts/sync_data.py`、`tests/integration/test_diagnose.py`、`tests/integration/test_incremental_sync.py`、`tests/integration/test_sync_failures.py`；未跟踪 `docs/digimon-dictionary-初审记录-2026-12-17.md`、`docs/digimon-dictionary-执行任务书-2026-12-17.md`、`docs/digimon-dictionary-修复与复验任务书-2026-12-18.md`、`docs/digimon-dictionary-调研任务书-2026-12-17.md`、`docs/digimon-dictionary-调研报告-2026-12-17.md`。执行前先复核清单：上述改动一律原样保留，不修改、不暂存、不提交、不还原、不删除；与本任务书阶段文件重叠的（`scripts/diagnose.py`、`scripts/self_check.py`、`scripts/sync_data.py` 与 3 个测试文件），开工前先看差异并向进度文件记录基线，确需在这些文件上施工时只叠加本阶段增量且单独列明，不得覆盖既有改动。
- 本 checkout 下 `data/digidex.sqlite` 不存在（出单时实测 `DB_PATH.exists() = False`）。文档历史数字（总量 1736、official 1316、extended 420、snapshot 2026-08-16，见 `docs/next-stage-auto-mode-taskbook-2026-08-16.md` 与 `docs/api-performance-baseline-2026-08-19.md`）一律标注为历史值、未在本 checkout 复验，不得当作现值写入任何验收断言。`docs/roadmap.md` 的“进化 depth=3 约 44ms”与基线文档的 53.13ms 口径不一致，不得互相冒充；现值以 P0 在真实库副本上复测为准。
- Schema 表数口径以 `pipeline/core/schema.py` 实际定义为准（`docs/roadmap.md` 写“22 张表 + FTS5”、`SCHEMA_VERSION=8`）；计划期口述的“17 张表”不作依据。

### 1.2 不可退化约束（与 `docs/product-spec.md`、`AGENTS.md` 一致，冲突时以本节为准并停报）

1. 不虚构任何名称、技能、简介、等级、属性、图片、进化关系；缺失 = NULL / unknown / unverified / 人工复核，禁止 AI 自造填充。
2. `canonical_slug` 是唯一稳定内部身份；外部 ID（`dapi_id`、`wikimon_title`、`official_slug`、`digimons_net_slug`、`digidb_id`）只是普通列，永不作主键。
3. 进化是 `evolution_edge(from, to)` 有向多对多图，允许环，禁止 prev/next 单链字段。
4. 世界观字段与 `game_digimon_stats` 严格分离，不同游戏互不覆盖；`game_skill` 表为空是合法状态（见 `docs/game-skills-s2-2.md`），无许可明确的第二游戏源时不得删表、不得编造技能。
5. 中文名必须带 `name_zh_cn_status` 溯源（official / official_game / official_anime / community / transliteration / unverified），自造名只能标 unverified。
6. 图片不入 git：`data/images/` 仅本地缓存；禁止把任何第三方图片素材（包括腾讯手游在内的一切游戏素材）复制进仓库或分发；未确权图片不得公开分发、不得加长缓存头。
7. 总数运行时计算（`snapshot_date` + official/extended/total），禁止硬编码总数到代码、README 或验收断言。
8. 实体匹配仅精确匹配（外部 ID → 日文原名 → 英文 → 罗马音 → 中文 → 别名顺序，见 `docs/product-spec.md` §15/§33 与 `pipeline/matching/matcher.py:107-152`）；禁止纯 fuzzy 自动合并，歧义进 `manual_review_queue`。
9. 发布门禁不降级：候选库校验 → 原子替换 → manifest 对账的顺序与失败语义不变（`scripts/sync_data.py` 发布路径）；任何阶段不得通过删测试、降断言、跳校验、隐藏异常换取绿色。

### 1.3 允许修改与禁止项

- 允许：按第 4 节各阶段 `scope_files` 清单修改对应文件；新增阶段证据文件；新增第 2 节规定的进度文件。
- 禁止：新建或切换分支/工作树；`git reset --hard`、`git clean`、`git stash`、覆盖他人改动；`git add -A` 或批量暂存（只逐文件暂存本阶段文件）；强制推送、改远端地址、绕过保护与钩子；安装新依赖、升级锁定文件（确需新增依赖时先在进度文件记录理由并停报，不得静默引入）；操作账号、对外发布、部署到第三方平台；扩大到本任务书之外的重构。
- 阶段内顺序：先在隔离副本/临时夹具复现或量测，再改实现，再跑验收命令，最后回写进度并提交推送。

## 2. persistent 自执行协议（执行者必读，全程适用）

1. **串行逐阶段**：P0→P1→P2→P3→P4→P5→P6 依次执行。同一时刻只有一个写入者；不并行改同一文件；不跳步、不插队（P2 的指纹索引依赖 P1 先落地，见阶段说明）。
2. **阶段内闭环**：每阶段按“量测/复现 → 施工 → 验收命令全部实跑 → 证据留存 → 进度回写”闭环。验收命令必须逐条在 `main` 上实跑并记录退出码与关键输出摘要，只跑子集、只跑语法检查不算通过。
3. **进度回写**：执行前创建 `docs/next-stage-progress-2026-12-22.md`（UTF-8 无 BOM），每阶段开工、卡点、完成各追加一节：阶段 ID、日期、改动文件清单、验收命令与退出码、证据路径、未决项。进度文件随该阶段提交一并入仓；回写不回改历史节，只追加。
4. **失败即停**：任一验收命令非零退出、任一对拍不一致、证据不足以支撑结论时，停在本阶段：记录失败命令与输出、保留现场差异、写明拟采取的修复路径，等待用户裁决后再继续。禁止降标准、删断言、跳过门禁、改口径凑绿；同一失败不得无变化重试超过一次，须先定位根因。
5. **提交与推送**：每阶段验收全绿后，只暂存本阶段 `scope_files` 中确实改动的文件（逐个 `git add -- <path>`），提交前核对 `git diff --cached` 与工作区状态，确认未混入 §1.1 的既有改动与未跟踪文档；提交到 `main` 并普通推送到 `origin/main`（已核上游时）；推送后用 `git log origin/main -1 --oneline` 或 `gh api` 核对远端 SHA 并记入进度文件。若分叉、无上游、未审历史会被带出或存在部署联动，停在提交完成态并报告，不强推不合并。
6. **真实库纪律**：本机真实库涉及的验证只在副本或隔离目录（候选库）上进行；正式库升级、真实同步发布只在 P6 副本全绿后按阶段说明执行，执行前先 `scripts/backup_local.py` 建备份并完成恢复演练。validator `error > 0` 时禁止发布。
7. **命令约定**：Windows 下用 PowerShell 7（`pwsh.exe`）；Python 统一 `uv run python …`（uv trampoline 异常时改 `uv run python -m …`，不得以此为由跳测试）；前端在 `apps/web` 目录跑 `npm run …`。文档、脚本源码默认 UTF-8 无 BOM。

## 3. 架构结论（调研裁决，执行依据）

调研方法：本仓五路只读深挖（管线/Schema/API/前端/工程）+ GitHub 三圈直读源码（同类图鉴、横向图鉴、语言栈样本，均 `gh clone --depth 1` 读核心源码后删除克隆）+ 腾讯手游公开页面核查 + 三套选型方案对抗评议。结论按层裁决如下，证据见附录 A。

| 层 | 裁决 | 依据摘要 |
|---|---|---|
| 管线层（五源 + matcher + merge + 发布门禁） | **保留 Python 不换语言、不换同步流程**，原地修 P0 | 五源分工有字段锚点（dapi 英文骨架 `pipeline/sources/dapi.py`、official 三语官方名、wikimon 三语与进化主线、digimons_net 仅社区中文、digidb 仅游戏数值）；候选库 + 验证阻断 + 原子替换 + manifest 对账（`scripts/sync_data.py` 发布路径）是全仓最强资产。同类仓无一达到五源 + 三语 + provenance 范围。 |
| 数据层（SQLite Schema） | **保留 SQLite 与全部既有建模**，做 v9 增量迁移（CHECK、反向索引、审查指纹、增量表结构分步） | 1736 量级（历史值，未复验）在 SQLite 舒适区，瓶颈是查询次数与不可索引谓词而非引擎；枚举无 CHECK、三张 M2M 无反向索引、审查队列无指纹是确定缺口（`pipeline/core/schema.py`）。 |
| API 与搜索层（FastAPI + FTS/LIKE） | **保留 FastAPI 与分层搜索语义，局部替换搜索底层**：trigram FTS5 单查为主 + 短查询 LIKE 回退 + exact 短路；筛选合并窗口计数 + EXISTS；进化取边按层 LIMIT，分离 requested/traversed depth；加 ETag + GZip | 现行 `apps/api/queries.py` 搜索为 6–9 次串行 SQL 含 `%LIKE%`，历史基线命中 32.27ms / 空查 30.53ms（`docs/api-performance-baseline-2026-08-19.md`，历史值）显示固定开销主导。实测 trigram 对 3 字词与拉丁前缀命中，但 1–2 字符 CJK 与短词零命中，故 LIKE 回退是硬性要求，不得宣称 trigram 万能。 |
| 前端层（SvelteKit） | **保留 SvelteKit、tokens、请求序号守卫、FilterControls 单一真相源、进化双模式**；进化图先落单一种子样板实测布局成本再定预计算或自研 preset，不直接全量离线预计算 | BSoD38 的 475 节点静态全图与本仓按种子 depth=1..3 的动态子图（枢纽触顶 500 节点）不是同一问题，外推不成立；其仓库无 LICENSE，只借算法。优先修搜索/筛选叠加、offset 进 URL、详情缺失表达、焦点环冲突。 |
| 部署层 | **本阶段先补决策与隔离**：明确 adapter-auto 去向、前端托管、`.env` 清单、健康检查；公开实例默认关闭无鉴权写端点 | 仓库无 Dockerfile/compose/`.env.example`，`adapter-auto` 未定；`POST /api/review/{id}/resolve` 是无鉴权写路径，与“只读 API”描述矛盾（`apps/api/main.py`），公开前必须隔离或鉴权，并按逐图许可门禁处理图片。 |
| 工程层（门禁） | **统一 `scripts/self_check.py` 与 `.github/workflows/ci.yml` 为三档门禁**（hermetic / realdb / publish），补 realdb marker 与 `--db` 注入 | 现 self_check 默认链含 diagnose、无库必 FAIL，CI 不跑 diagnose/validate/verify，两套结论分叉；validate/verify/export 硬编码 `DB_PATH`，不可对副本验收。 |

**明确放弃的路线**（不再立项，理由见附录 A.4）：整仓 Go 重写；整仓 Rust 重写；全栈 TypeScript 管线；Go API 影子验证无门槛立项（P0 先预置门槛数值，未拍板前不进入正式阶段）；trigram 单查包打天下；全图 ELK 离线预计算照搬；静态导出替代动态服务；迁 PostgreSQL/图数据库/Redis/CDN；删除 `game_skill` 空表；抄无 LICENSE 或 GPL 仓库源码（BSoD38、natheus 无 LICENSE，Marchin 为 GPL-2.0，只借算法与设计）。

**腾讯视觉参考的裁决（2026-12-22 更正）**：用户所指游戏为腾讯《数码宝贝：新世纪》，官网 `https://dm.qq.com/`（包名 `com.tencent.dm`）。本单初版曾依据搜索摘要误判其 2024 年停运，经用户纠正并直查官网与 App Store 实页后确认：该作仍在运营——官网下载页在架（Android APK 2.6.0、iOS id1527974846），App Store 中国大陆页显示《数码宝贝：新世纪》在架（开发者 Tencent Mobile Games，4.4 分、4.3 万评分、3.4 GB），版本历史可见 4.4.0（2025-03-26，新增图鉴沙伽罗兽、光明兽 SM 等）及更早的 3.2.0（2024-01-10）。官网新闻列表抓取内容稀疏且含模板占位，无法用以判定运营状态；停运说法与商店版本史矛盾，予以撤回。**仍不可越界的部分**：下载其安装包进行逆向、提取立绘与美术资源入仓，属未经授权复制受版权保护的商业游戏资产，违反 §1.2 第 6 条，本任务书不予授权。可采纳的只是公开页面中的表现方式（文案中明示的分支进化、图鉴入口、立绘监修还原、世界观叙事等设计要点），且公开页面没有提供可复用的许可证明，P4 的条件取证步骤据此改为“仅引用公开页面的文字与信息架构结论，不下载、不入仓任何素材”；在用户给出具体公开页面（图鉴页/角色页）之前，不新增腾讯视觉验收条款。详见附录 A.3。

## 4. 任务序列

### P0 基线冻结：裁定起点并在副本库上复测定锚

- 目标：在真实库副本上复测总数、完整性与基线耗时，为后续阶段阈值定锚；历史数字一律标注为未复验。
- 允许修改：`scripts/benchmark_api.py`、`scripts/diagnose.py`、`scripts/self_check.py`、`scripts/validate_data.py`、`scripts/verify_samples.py`、`tests/integration/test_real_db_smoke.py`（后两者与 §1.1 既有改动重叠，施工前先记录基线差异，只叠加增量）。另新增本文档第 2 节的进度文件与本阶段证据文件。
- 步骤：
  1. 记录 HEAD、分支、远端同步状态、既有 8 改 + 5 未跟踪清单与各自哈希；冻结点之后重算任务书引用的行号与测试数，漂移的在进度文件中更正。
  2. 取得真实库副本或在隔离目录做候选同步（禁止写正式库；不得在本任务中运行会写正式库的 `scripts/sync_data.py` 发布路径），跑 integrity_check 与行数对拍文档历史值（1736 / 1316 / 420），差异如实记录，不改口径。
  3. 扩展 `scripts/benchmark_api.py`：新增 CJK 三字、两字、单字，拉丁前缀（Agum），别名命中，空查，组合筛选，`limit=300` 与并发档；同口径记录 search / list / meta / detail / evolution 的耗时与 SQL 计数（金标语料须覆盖 <3 字符回退路径）。
  4. Go 影子 go/no-go：预置门槛数值（并发档、吞吐倍数、p50 不劣化 margin、trigram 驱动可用性），未拍板即明确不立项，结论写入进度文件。
- 验收命令（逐条实跑，退出码记入进度文件）：

  ~~~powershell
  uv run pytest -q
  uv run python scripts/validate_data.py
  uv run python scripts/verify_samples.py --n 50
  uv run python scripts/diagnose.py --json
  ~~~

- 证据：`data/reports/baseline-freeze-2026-12-22.json`、`data/reports/api-benchmark-baseline.md`、`docs/next-stage-progress-2026-12-22.md`。
- 完成判据：副本数字与历史值对拍结果已落档（一致或差异原因已写明）；基线耗时按新语料齐全；Go 影子门槛已预置或明确不立项；验收全绿后按 §2.5 提交推送，仅含本阶段文件。

### P1 管线 P0：digidb 条件必崩、歧义隔离、审查指纹

- 目标：修复三处结构性断裂（条件必崩、歧义污染正式实体、审查队列指纹再生），保持 exact-only 与发布门禁；队列收敛可验证。
- 允许修改：`pipeline/sources/digidb.py`、`pipeline/sources/base.py`、`pipeline/matching/matcher.py`、`pipeline/merge/store.py`、`pipeline/core/schema.py`、`scripts/sync_data.py`（只动审查保存相关增量；该文件有 §1.1 既有改动，先点名避让）。
- 步骤：
  1. 用临时 `DIGIDB_JSON` 夹具复现 `AttributeError`（`DigiDbAdapter` 未继承统一基类、缺 `_report`），复现后再让其继承 `SourceAdapter` 并补 `_report`；无数据集时返回空结果集并留痕，不得静默吞错。补 fetch 单测（新增或补到现有 digidb 测试处）。
  2. `pipeline/matching/matcher.py` 多候选分支：改隔离记录，不新建正式实体；候选 slug 与指纹落 `manual_review_queue`；跨语言收集候选集后再判歧义，减少顺序短路造成的误歧义（精确匹配顺序不变）。
  3. `manual_review_queue` 增加 `fingerprint` 列与唯一索引；`queue_review` 改 `ON CONFLICT DO NOTHING`；历史保留逻辑（`_preserve_review_history`）抑制 wontfix 指纹再生，已解决项不复活。
  4. 补三例回归：resolve 后不复活、wontfix 抑制、歧义不建正式实体。
- 验收命令：

  ~~~powershell
  uv run pytest -q
  uv run python scripts/validate_data.py
  ~~~

- 证据：`data/reports/pipeline-p0-acceptance.md`、`tests/unit/test_digidb_adapter.py`（或既有 digidb 测试文件的等价路径，执行时以实际新增文件为准并记入进度文件）。
- 完成判据：三例回归全绿；队列在副本同步后无指纹重复再生；digidb 未匹配量若上升，如实记录人工量预期（该队列膨胀是修复首次真正入库的预期结果，不以当晚清空为目标）；验收后按 §2.5 提交推送。

### P2 Schema v9：CHECK、反向索引与增量表（副本先行）

- 目标：在副本库完成枚举约束、反向索引、审查指纹与增量表结构迁移；旧列保留一版；备份恢复演练通过才允许升正式库。
- 允许修改：`pipeline/core/schema.py`、`pipeline/core/enums.py`、`pipeline/merge/store.py`、`pipeline/merge/resolver.py`、`scripts/backup_local.py`、`scripts/restore_local.py`、`scripts/inspect_snapshot.py`。
- 步骤：
  1. 副本库扫描存量枚举非法值计数；非法值归一为 `unknown` 后再启用 CHECK。SQLite 加 CHECK 按“新建表 + 拷贝数据 + 换名”重建设计，并写迁移脚本与回退路径（保留旧列一版）。
  2. 新增三张 M2M 反向索引（`idx_dt_type`、`idx_df_field`、`idx_dg_group`，命名以 `pipeline/core/schema.py` 既有风格为准）；审查指纹唯一索引与 P1 对齐（依赖 P1 已落地并提交推送后施工）。
  3. 分步评估四项增量结构，每步以 `field_coverage` 对拍为门、不同步全改：属性多值表、外部标识符表（`external_identifier`）、slug 历史表、进化边来源关联表（`evolution_edge_source`）。
  4. 每轮迁移前用 `scripts/backup_local.py` 建备份，对临时目标跑恢复 dry-run + `scripts/inspect_snapshot.py` 核验；迁移脚本与回退脚本一并留痕。备份/恢复脚本若有 §1.1 既有改动重叠，先记录再叠加。
- 验收命令：

  ~~~powershell
  uv run pytest -q
  uv run python scripts/validate_data.py
  uv run python scripts/diagnose.py --json
  ~~~

- 证据：`data/reports/schema-v9-scan.json`、`data/reports/schema-v9-restore-drill.md`。
- 完成判据：副本对拍（实体数、边数、字段覆盖、指纹数、诊断六字段）迁移前后一致；恢复演练通过；正式库升级另行留痕并在执行前完成备份演练；任一对拍不一致即停在本阶段，不升正式库。验收后按 §2.5 提交推送，正式库升级动作单独记录。

### P3 API：搜索单查加回退、筛选合并、进化预算与缓存

- 目标：搜索 SQL 计数达标且金标对拍一致；筛选计数对拍一致；进化截断可预期；缓存头与压缩可测。
- 允许修改：`apps/api/queries.py`、`apps/api/main.py`、`pipeline/core/schema.py`（仅 FTS 增表部分，与 P2 串行对齐）、`pipeline/merge/store.py`（双写）、`scripts/benchmark_api.py`。
- 步骤：
  1. 新增 trigram FTS 表（如 `digimon_fts_trg`）并在 `pipeline/merge/store.py` 双写，旧 `digimon_fts` 保留一版；`search_digimon` 改 trigram 单查为主、<3 字符走 LIKE 回退、alias 循环并入 IN 查询、exact 命中足量时短路并显式验证 count 口径。SQL 计数目标以改进后的计数连接实测为准（主查询 1 次 + 批量回查，达不到则记录实测值与差距，不改口头宣称）。
  2. list/count 合并为单查询窗口计数；M2M 筛选改 EXISTS；review_stats 改单次 GROUP BY 聚合。
  3. 进化取边按层 LIMIT；响应分离 `requested_depth` 与 `traversed_depth` 并增加 `truncated_at_level`；detail 内嵌进化改 `?include=evolution` 可选开关，前后端契约对拍（前端消费在 P4 衔接）。
  4. meta/list/detail/evolution 加基于 `snapshot_date + content_hash` 的 ETag 与 GZip 压缩；review 写端点与导出绕过缓存；同步发布后缓存失效至少一例实测；图片缓存头仅对已确权图片启用（未确权维持现有策略）。
- 验收命令：

  ~~~powershell
  uv run pytest -q
  uv run python scripts/validate_data.py
  uv run python scripts/verify_samples.py --n 50
  ~~~

- 证据：`data/reports/api-search-golden-set.md`（须含三语各一、别名、拉丁前缀、四类短查询金标逐字对拍结果）、`data/reports/api-benchmark-after.md`（与 P0 基线同口径同语料对比）。
- 完成判据：金标集逐条结果与旧路径一致（短查询回退命中已验证）；搜索 SQL 计数实测达标或差距已记录；进化截断字段语义经测试覆盖；验收后按 §2.5 提交推送，可按端点单独回退旧路径开关。

### P4 前端：搜索筛选叠加、详情完整性、复核与进化图样板、无障碍

- 目标：修复可感体验短板；进化布局先用单一种子样板定方案，不预设零运行时布局。
- 允许修改：`apps/web/src/routes/+page.svelte`、`apps/web/src/routes/digimon/[slug]/+page.svelte`、`apps/web/src/routes/review/+page.svelte`、`apps/web/src/lib/components/EvolutionSvg.svelte`、`apps/web/src/lib/components/EvolutionGraph.svelte`、`apps/web/src/lib/components/FilterControls.svelte`、`apps/web/src/lib/api/client.ts`、`apps/web/src/app.css`、`apps/web/src/lib/stores/favorites.svelte.ts`、`apps/web/src/lib/stores/personal.svelte.ts`。
- 步骤：
  1. 搜索与筛选叠加共用分页：切换筛选不清空 `q`，`offset` 与排序进 URL（replaceState），搜索模式带分页加载；hero 压缩并做 sticky 工具条，1366×768 首屏露出首行卡片（以 Playwright 截图实测为准）。
  2. 详情页 BASIC / PROFILE 缺失显式表达（文案与 spec §11 一致）；技能输出 `description_ja`；别名 verified 状态可见；GAME 数值、冲突、个人备注段移至 RELATED 之后并加锚点导航。
  3. 复核页 250ms 防抖与 stats 节流，队列项链接到生成实体详情深链。进化节点统一缩略图 URL 并带失败占位；单一种子样板实测预计算耗时、产物大小与 bundle 增量，再决定 ELK 或自研 preset；挂载图补 fit-to-view，触摸允许纵向滚动。样板未测完前不得全量推广。
  4. 无障碍：修 `.input:focus` 与 `:focus-visible` 冲突（现 `.input:focus` 的 `outline:none` 覆盖了全局焦点环）；`--text-faint` 对比度量化达标；tabs 语义合规或降级为 toggle 组；收藏 aria-label 带实体名。个人数据：损坏 JSON 备份原串再恢复，键稳定性评估（数字 id 键在实体重排后的风险），补导出/导入对称测试。
  5. 腾讯参考（条件步骤）：对象为腾讯《数码宝贝：新世纪》（官网 `https://dm.qq.com/`，仍在运营，见 §3 更正）。仅引用其公开页面（官网 `dm.qq.com`、App Store 中国大陆页 id1527974846 等）的文字与信息架构结论：如商店文案明示的分支进化、图鉴新增条目（版本史中图鉴上新记录）、立绘按官方设定监修还原等要点，可转化为卡片/详情/进化图的信息组织参考。**禁止下载其安装包做逆向提取、禁止抓取或入仓任何立绘/图标/音频素材**（§1.2 第 6 条；公开页面未提供可复用的许可证明）。若后续取得具体的公开图鉴页/角色页 URL，再按“URL + 取证日期 + 逐项结论”补记，并经用户确认后才转化为视觉验收项；未取证前本步只记录上述公开结论，不新增验收条款。
- 验收命令：

  ~~~powershell
  cd apps/web
  npm run check
  npm run test
  npm run build
  npm run test:e2e
  ~~~

- 证据：`apps/web/test-results/next-stage-screenshots/`（五视口截图：1920×1080、1440×900、1366×768、平板宽度、390×844）、`data/reports/frontend-acceptance.md`（含键盘全程用例结果、模式切换与对比度实测值、样板布局成本数据）。
- 完成判据：四条命令全绿；五视口截图无横向溢出与坏图；键盘可完成搜索→筛选→详情→进化导航；样板成本数据已决定布局路线并留档；验收后按 §2.5 提交推送（图布局开关可回退旧 `EvolutionSvg`）。

### P5 三档门禁固化与部署决策、图片许可、增量与备份前置

- 目标：统一 self_check 与 CI 集合，补 `--db` 与 marker；明确部署与图片边界及同步增量策略。本阶段多项为决策与文档产出，未决项不得默默略过。
- 允许修改：`scripts/self_check.py`、`scripts/validate_data.py`、`scripts/verify_samples.py`、`scripts/export_dataset.py`、`.github/workflows/ci.yml`、`pyproject.toml`、`pipeline/core/request.py`、`apps/api/main.py`、`apps/web/vite.config.ts`。另新增 `docs/deployment-decision-2026-12-22.md` 与证据文件。
- 步骤：
  1. `scripts/self_check.py` 增加 `--gate hermetic|realdb|publish`：hermetic 档无库时 diagnose 为 SKIP 不计 FAIL；realdb 档 DB 不存在时跳过并报告；publish 档要求 validate `error=0`、verify seed 可复现、diagnose 六字段全 True（字段以 `scripts/diagnose.py` 现有输出为准，待建语义在脚本文案中标明）。CI 只跑 hermetic 档；`pyproject.toml` 增加 realdb marker，本地与 CI 的 pytest 默认排除 realdb（`-m 'not realdb'` 或等价配置，只改配置不删测试）。
  2. `scripts/validate_data.py`、`scripts/verify_samples.py`、`scripts/export_dataset.py` 增加 `--db` 注入（默认仍 `DB_PATH`，行为不变），使副本验收可指定库路径。注意 `scripts/self_check.py`、`scripts/diagnose.py` 与 §1.1 既有改动重叠，先记录基线。
  3. 请求层：HTTP cache 加 per-host TTL 与 ETag 条件请求，429 读 Retry-After（设上限），cache 原子写；定各源更新周期，或显式声明“本地自用、非离线目标”并写入部署决策文档。
  4. 部署决策：定 adapter 与前端托管方式、环境变量清单（`DIGIDEX_DB`、`DIGIDEX_CORS_ORIGINS`、`DIGIDEX_ENV` 及 host/port、图片与备份目录）、健康检查形态、review 写端点鉴权或“公开实例默认关闭”开关（改 `apps/api/main.py`，须补开/关两态测试）。结论写入 `docs/deployment-decision-2026-12-22.md`；若裁定部署为本阶段非目标，须在该文档显式列明并引用 `docs/roadmap.md` 待完成项，不得含糊带过。
  5. 图片许可矩阵：逐源登记许可状态（`docs/data-coverage-s1-2.md` 已有逐项核实结论可复用）；无 `license_note` 者默认不公开分发；`remote_url` 热链去留形成裁定（保留热链须记录风险与开关位置）。结构性零覆盖项（`profile_zh_cn`、技能中文名、首次登场、罗马音无源供给）以 validator dispositions 显式标记，并为官方中文详情探针写明验证方法与失败判据（探针未通过不得宣称可补）。
  6. 备份前置：确立“每轮发布/迁移前备份 + 临时目标恢复 dry-run + `inspect_snapshot` 核验”的固定顺序，定 `--keep` 与图片可选备份范围，写入部署决策文档。
- 验收命令：待建的 `--gate`/`--db`/marker 在本阶段建成后，验收以建成后形态实跑并在进度文件中写明最终命令；建成前可用旧形态实跑并标明待建项，不得把待建命令写成已通过证据。

  ~~~powershell
  uv run ruff check .
  uv run pytest -q
  uv run python scripts/validate_data.py
  uv run python scripts/diagnose.py --json
  cd apps/web
  npm run check
  npm run test
  npm run build
  npm run test:e2e
  ~~~

- 证据：`data/reports/gates-three-tier.md`、`docs/deployment-decision-2026-12-22.md`、`data/reports/image-license-matrix.md`。
- 完成判据：三档门禁在 CI 与本地结论一致（hermetic 档）；`--db` 对副本验收实测通过；部署与许可两份决策文档齐全或非目标声明显式留痕；review 写端点开关两态均有测试；验收后按 §2.5 提交推送。

### P6 发布验收与回滚演练

- 目标：真实库副本全绿后才允许发布路径；失败即停并恢复上一版；回写 persistent 进度完成闭环。
- 允许修改：`scripts/sync_data.py`、`scripts/validate_data.py`、`scripts/verify_samples.py`、`scripts/diagnose.py`、`scripts/backup_local.py`、`scripts/restore_local.py`（只读核验类改动以必要为限；`sync_data.py`、`diagnose.py` 有 §1.1 既有改动，原则上只读引用，确需改动先记录基线并在本阶段点名）。
- 步骤：
  1. 在 P0 副本基线上逐项对拍：实体数、进化边数与环完整性、冲突与审查指纹数、validator 逐字段覆盖、diagnose 六字段、`verify_samples` 16 只固定名单（三语名/等级/类型/属性/图片/技能/简介/进化逐项核对，名单以 `scripts/verify_samples.py` 现有固定名单为准）。
  2. 执行一次“备份 → 临时目标恢复 → manifest 对账 → diagnose 复验”演练；失败时正式库不变且停在本阶段。正式库升级仅在副本全绿后按发布门禁执行，执行前备份已完成（引用 P2/P5 演练证据，不重复造假流程）。
  3. 按 `docs/product-spec.md` §28 的 19 项口径回填最终交付报告（模板见附录 B）：全部取自实测，历史值标注来源与日期；逐阶段回写进度文件（命令、退出码、证据路径、未决项）；validator `error > 0`、空源回归、非法枚举未清零、队列膨胀失控、任一验收非零退出即停，不跳过门禁直写正式库。
- 验收命令：

  ~~~powershell
  uv run pytest -q
  uv run python scripts/validate_data.py
  uv run python scripts/verify_samples.py --n 50 --seed 20260815
  uv run python scripts/diagnose.py --json
  cd apps/web
  npm run check
  npm run test:e2e
  ~~~

- 证据：`data/reports/publish-acceptance-2026-12-22.md`、`docs/next-stage-progress-2026-12-22.md`、最终交付报告（以附录 B 模板落盘，建议路径 `docs/delivery-report-2026-12-22.md`，与仓内既有交付报告惯例对齐）。
- 完成判据：副本对拍全一致或差异已逐项说明；恢复演练通过；交付报告 19 项齐全且可复算；全绿才在 `main` 提交推送并核对远端 SHA。发布失败按 §2.4 停在本阶段，恢复上一版库与 manifest 后重新 diagnose，不得新旧栈混写正式库。

## 5. 阶段依赖与顺序约束

- P0 → P1 → P2 → P3 → P4 → P5 → P6 串行。P2 的指纹索引依赖 P1 落地；P3 的双写依赖 P2 的表结构区间；P4 的 `?include=evolution` 契约依赖 P3 接口；P5 的 `--db` 与 realdb 档依赖 P0 的副本口径。不得并行施工相邻阶段，不得提前做后续阶段的验收宣称。

## 6. 授权与禁止项（执行全程）

- 已授权：§2.5 的逐阶段提交与普通推送（仅本阶段文件、仅 `origin/main`、仅验收全绿后）；在隔离副本/临时夹具上跑全部验收命令；访问执行阶段验收必需的数据源做候选同步验证（只写副本，不写正式库）与图片许可信息的只读核查。
- 未授权且禁止：新建分支/工作树、强制推送、改远端、绕过保护或钩子；删除 `game_skill` 空表；引入未裁决的新框架/新数据库/新服务进程；公开部署或对外分发未确权图片；操作任何账号；把腾讯等第三方游戏素材入仓；覆盖 §1.1 既有改动；编造或顺手“补全”任何结构性零覆盖数据。
- 遇 §1.1 基线漂移、目标文件与既有改动冲突无法叠加、远端分叉或待推历史含未审提交、验收命令不存在且本阶段不负责新建时：停在当前阶段，保留现场，在进度文件写明卡点与所需裁决，不自行降级处理。

## 附录 A：调研证据与借鉴清单

> 取证日期 2026-12-22。GitHub 结论均由 `gh search repos` 实际检索 + `gh repo clone --depth 1` 直读 README、依赖清单与核心源码后删除克隆得到；license 以 `gh repo view` 的 licenseInfo 为准（会变，引用时须附日期）。下表只列最高置信项；各仓的分页、筛选、图片、无障碍快照等细项在工作流原始产出中，执行 P4 样板时按需复读对应仓库原路径核对，不凭本表转述施工。

| 仓库 | 栈 / License | 本任务书采纳 | 明确不采纳 |
|---|---|---|---|
| `Marchin/DigiDex` | Unity C#，GPL-2.0，pushed 2026-12-16 | typed evolution 分类（Main/Warp/Side/Fusion/Armor/Spirit）与多亲本 Fusion 设计概念 → 落为 P2/P3 的 `evolution_edge` 增列评估项 | XPath 硬爬、Unity 形态、GPL 源码本身 |
| `BSoD38/time-stranger-tree` | React + Vite + Cytoscape + elkjs，无 LICENSE，pushed 2026-11-29 | ELK 分列离线布局、Dijkstra/Yen 路线、ranked search、数据不变量测试门思路（P4 样板评估） | 475 节点静态全图外推为本仓动态子图预计算结论；源码 |
| `natheus/digidex` | Next.js，无 LICENSE | 无（反面教材：运行时直连 digi-api 的 N+1 拉取） | 管线与框架整体 |
| `SergioGranSol/digidex` | MIT | 通配中缀搜索与按来源 facet 筛选的概念（P3 金标/筛选设计参考） | pipe 分隔数据形态 |
| `Momo707577045/digimon-evolution-chart`、`arceus-jia/digimon_evolution_graph` | 无 LICENSE | 选中间节点收窄交互、等长最短路线枚举的概念（P4 样板参考） | OCR 路线、单文件内嵌数据、热链图片 |
| `SaxyPandaBear/DigimonQL` | Go GraphQL API + 独立 Python Airflow 管线，README 自述分工 | 仅作 P0 Go 影子 go/no-go 的背景（其 Go 仅做 API、无基准、单文档英文模型无 canonical 合并/provenance/三语） | 支撑整仓 Go 重写的依据（不成立） |
| `huseynteymurzade28/digiductor` | Rust Ratatui/tokio 终端直连 digi-api，`gh` license 为 Other 且无 LICENSE 文件 | 无 | 服务端可移植价值为零；Cargo 内 MIT 标注不作许可依据 |

本仓关键证据锚点（执行时以冻结点复算为准）：五源字段分工 `pipeline/sources/dapi.py`、`pipeline/sources/official.py`、`pipeline/sources/wikimon.py`、`pipeline/sources/digimons_net.py`、`pipeline/sources/digidb.py`；精确匹配顺序 `pipeline/matching/matcher.py:107-152`；搜索串行 SQL `apps/api/queries.py:509-601`；list/count 双跑 `apps/api/queries.py:48-171`；进化预算 `apps/api/queries.py:337-430`；detail 多次 execute `apps/api/queries.py:209-298`；无 GZip/ETag `apps/api/main.py:71-77`；review 写端点 `apps/api/main.py:463-484`；前端 BFS 无 fit-to-view `apps/web/src/lib/components/EvolutionSvg.svelte:236-289`；焦点环冲突 `apps/web/src/app.css:83-87` 与 `:466-478`；Schema `pipeline/core/schema.py`（`SCHEMA_VERSION=8`，M2M 无反向索引约 `:359-414`，审查队列约 `:537`）。

### A.3 腾讯《数码宝贝：新世纪》核查结论（2026-12-22 更正版）

- 对象与官网：腾讯《数码宝贝：新世纪》，官网 `https://dm.qq.com/`（用户于 2026-12-22 提供）。包名 `com.tencent.dm`。万代南梦宫（上海）/奇侠互娱开发、腾讯移动游戏发行，东映动画正版授权（版权行见官网页脚）。
- 仍在运营的实证（均于 2026-12-22 直抓实页，非搜索摘要）：官网下载页 `https://dm.qq.com/zlkdatasys/mct/proj_11/download.shtml` 在架，提供 Android APK（2.6.0，`dlied4.myapp.com` CDN）与 iOS 入口（`id1527974846`）；App Store 中国大陆页 `https://apps.apple.com/cn/app/id1527974846` 在架，开发者 Tencent Mobile Games，免费/内购、年龄 13+、约 3.4 GB、4.4 分（4.3 万评分），版本历史含 4.4.0（2025-03-26，新增图鉴：沙伽罗兽、光明兽 SM 等）与 3.2.0（2024-01-10）等连续更新记录。
- 已撤回的误判：本单初版依据搜索摘要称其 2024 年停运，与上述商店版本史矛盾，予以撤回。二手摘要互相矛盾，本附录只采信 2026-12-22 直抓的官网与商店实页，并保留取证日期。
- 可采纳的公开结论（仅文字层）：商店文案明示“分支进化”“新增数码宝贝图鉴”的版本迭代方式、立绘按官方设定监修还原（造型/上色/动态效果）等表现方式，可作 P4 信息组织参考。
- 不可做：下载安装包逆向提取美术/数据资源并入仓使用，属未经授权复制受版权保护的商业资产，与 §1.2 第 6 条冲突，不予授权；公开页面亦未提供可复用的许可证明。素材只作表现参考、不入仓、不进验收硬指标。

### A.4 被放弃路线的否决理由（摘要）

整仓 Go/Rust/TypeScript 重写：同类样本要么只是 API 层、无管线基准，要么是终端 TUI/运行时代理 N+1，均不覆盖本仓五源合并 + provenance + 三语 + 发布门禁的范围，收益无实证、迁移成本与数据风险（重演 1736 实体对拍、267+ 测试与双 E2E 回归）远高于定向改造。trigram 单查：实测 <3 字符 CJK 与短前缀零命中，短查询回归不可接受。全图 ELK 预计算：静态全图与动态 depth 子图的对象、成本、产物大小均不同，未样板不得推广。静态导出：破坏 review resolve 写路径且无收益证据。迁 PG/图库/Redis/CDN：瓶颈在 SQL 段数与响应体，无基线证明收益。删 `game_skill`：空表是“无许可明确第二游戏源”下的合法状态，先设来源门禁（见 `docs/game-skills-s2-2.md` 与 `docs/roadmap.md` P2-2）。无门槛 Go 影子：未预置并发档/吞吐倍数/p50 margin 前不可判定，P0 先定门槛。

## 附录 B：最终交付报告模板（按 `docs/product-spec.md` §28，执行 P6 时回填实测值）

| # | 项 | 值（实测） | 来源/命令 |
|---|---|---|---|
| 1 | 总收录数 |  |  |
| 2 | 官方数 |  |  |
| 3 | 扩展数 |  |  |
| 4 | 有中文名数 |  |  |
| 5 | 有英文名数 |  |  |
| 6 | 有日文名数 |  |  |
| 7 | 三语言完整率 |  |  |
| 8 | 有图片数 |  |  |
| 9 | 图片覆盖率 |  |  |
| 10 | 有简介数 |  |  |
| 11 | 有技能数 |  |  |
| 12 | 技能总数 |  |  |
| 13 | 进化关系数 |  |  |
| 14 | 数据来源 |  |  |
| 15 | 仍需人工确认数据 |  |  |
| 16 | 测试结果 |  |  |
| 17 | Build 结果 |  |  |
| 18 | E2E 结果 |  |  |
| 19 | 运行方式 |  |  |

另附：逐阶段命令与退出码清单、证据路径清单、未测项与未决风险清单。历史数字须标注来源与日期，与实测不一致时以实测为准并写明差异。
