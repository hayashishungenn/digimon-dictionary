# DigiDex Helium P0/P1 整改与独立证据报告（2026-12-24）

> 对应任务书：`docs/2026-12-24-DigiDex-Helium-P0-限流与恢复安全门禁任务书.md`
> 基线：`main` @ `cf548c7`（`origin/main` 同步）；审查输入：`C:\Users\Hayas\Documents\Jarvis-Full-Code-Review\digimon-dictionary\001.md–006.md`（6 个分块，其中 001/002/004 自述存在输入截断，不视为全库通过结论）。
> 环境：Windows 11 Pro 26300、pwsh 7.7.0、uv 0.13.14、Python 3.14.3（SQLite 3.50.4，`MAX_VARIABLE_NUMBER=32766`）、Node v26.15.0、npm 11.21.3。开工时刻 21:21 +0800；全量验收（pytest/E2E/门禁）在 22:06 +0800 之后执行。
> 边界：不新建分支/worktree、不触碰真实库、不下载图片、不联网调用外部 API/Office、不新增 GitHub Actions；既有 `AGENTS.md`、`CLAUDE.md` 脏改动与历史未跟踪文档原样保留。

## 一、结论摘要

- 6 份报告共 5 项 P0、51 项 P1（001: 13 P1；002: 1 P0 + 14 P1；003: 4 P0 + 14 P1；004: 6 P1；005: 4 P1；006: 0 P0/P1）。
- 逐条对照实际源码后：**已修复 52 项**（5 项 P0 + 47 项 P1）；**证据不成立驳回 2 项**（`naming.is_japanese` / `queries._has_cjk` 的下界并非空串，真实源码是 U+3040 `"\u3040"`，因字形不可见被模型读成空串）；**部分修/运行时残余 1 项**（`_apply_search_filters`/`get_evolution` 变量上限，见 §2.1-10）；**延后并说明依据 1 项**（`resolver._upsert_edge` 多源预置行合并，见 §2.2）。另有 P2 项择机修复或记录为后续测试债（§3）。
- 额外修复若干关联 P2（冲突报告分隔行、发布报告暂存原子改写、`validate --json` 父目录、抽样空白判定/确定排序、`self_check` 解码与 `--realdb` 档位、digimons.net 原始记录命名等）。
- 真实库 `data/digidex.sqlite` 全程只读：前后 SHA-256 均为 `a43107c0b1138f8e3ce8ee0f54cc0538568b8c8bc8a5f74cf009d54308de7917`（未变更）；`diagnose` 四项哈希 + schema 版次一致性均 `true`。

## 二、逐条核验与处置

### 2.1 报告 001（13 P1）

| # | 主题 | 结论 | 依据 / 落地 |
|---|---|---|---|
| 1 | `backup._commit_with_rollback` 目录 `.rollback` 用 unlink 泄露 | 已修 | 改为每父目录独立 `tempfile.mkdtemp(".digidex-rollback-*")` 回滚目录；文件/目录显式类型与不匹配拒绝；逆向序回滚（新内容先移入回滚目录再还原原内容）；仅成功提交后清理经校验（前缀+父目录+非 symlink）的本操作回滚目录；回滚失败保留副本并抛 `BackupError` 报告路径与日志。测试：带 images 连续两次还原、用户 decoy 目录 `images.rollback`/`images.restore.tmp` 不被触碰、混合文件/目录/新目标逆序回滚、回滚失败保留副本、`create_backup` 锁竞争、`prune keep=0`、损坏 `backup.json`。 |
| 2 | `_review_writes_enabled` 默认放行 | 已修 | 默认拒绝：仅 `DIGIDEX_ENV` ∈ `{development, dev, local, test}`（strip+lower）或显式 `DIGIDEX_ALLOW_REVIEW_WRITES∈{1,true,yes,on}` 才允许；`_cors_origins` 同步 strip/lower。测试覆盖未设、空、`prod`、`production `、` production `、`staging`、`ProductionX` 均 403，及 `development/dev/local/test/ DEVELOPMENT ` 与 opt-in（含 production）放行；`dev.ps1` 与夹具 E2E 显式设 `development`。 |
| 3 | `queries._has_cjk` 下界为空串恒真 | 驳回（证据不成立） | 源码实际为 `"぀" <= ch <= "ヿ"`，首字符是 U+3040（不可见），不是 `""`。实测 `_has_cjk("Agumon") is False`、`_has_cjk("123-abc") is False`、`_has_cjk("アグモン") True`、`_has_cjk("亚古兽") True`；未改生产逻辑，仅增 ASCII/假名/汉字代表字符测试。 |
| 4 | `get_evolution` `LIMIT remaining_edges` 隐藏截断 | 已修 | 改为按 `e.id` 分页（每页 2000）逐层取边；预算用尽后继续处理当前页剩余未见过边并计 `dropped_edges`，随后标记 `truncated=True`、`truncated_at_level` 并停止扩展。测试：边界超预算图（`truncated True`、`dropped_edges≥6`）与 2400 条已见回边占满旧窗口仍发现 9 条新边。真实库 19137 边复测 12 项冒烟通过。 |
| 5 | `_review_category` 与 `_review_category_sql` 不一致 | 已修 | SQL CASE 补齐 `%not in the current%` → `external_target`、`%not matched%` → `matching_failure`；测试插入两行边界 reason，stats 与 5 个 category 计数逐项一致。 |
| 6 | 超大 id / offset 触发 500 | 已修 | `main._parse_id_tokens` 限 19 位、ASCII 十进制、≤`2**63-1`、边解析边截断 500 个；`queries._parse_id` 同规则（超长按 slug 查询→404）；`/api/digimon` offset 增 `le=1_000_000`（422）。测试：5000 位/25 位 id、by-id 混合 token、offset=`9`×25（422）、>500 ids 上限。 |
| 7 | CSV 导出公式注入 + 缺 charset | 已修 | `_csv_cell` 对 `= + - @ \t \r` 开头单元格前置 `'`；`media_type="text/csv; charset=utf-8"`。测试：note `=HYPERLINK(...)` 落盘为 `'=...` 且 Content-Type 含 charset。 |
| 8 | 图片端点未校验 `remote_url` 协议与 MIME | 已修 | 仅 `http/https` 且有 netloc 允许 307（`javascript:`、`file:` → 404）；本地文件 `content_type` 白名单（png/jpeg/gif/webp/avif/bmp），其他（含 `text/html`、`image/svg+xml`）以 `application/octet-stream` + `Content-Disposition: attachment`；响应统一 `X-Content-Type-Options: nosniff`。测试覆盖三类。 |
| 9 | SQLite URI 未转义 | 已修 | `schema.readonly_uri()` 使用 `Path.resolve().as_uri()+"?mode=ro"`，统一用于 `connect_readonly`、API `_open_readonly`、`manifest.consistency_report`、`sync_state.reconcile_from_db`、`diagnose._db_info`、`migrate_image_paths` 统计。测试：含 `#`、`%`、空格的路径下端到端 `/api/meta`、diagnose、consistency_report 正常。 |
| 10 | `_apply_search_filters` `IN` 变量上限 | 部分修 | id 过滤按 500 分批（>1000 ranked ids 测试通过、顺序保持）。`get_evolution` 单层占位符 ≤ 2×frontier ≤ 2×`NODE_BUDGET`=1000，当前运行时 SQLite 3.50.4 `MAX_VARIABLE_NUMBER=32766`，当前及节点预算内不可达；仅在不受支持的 SQLite≤3.31（999）才会触发，记录为残余约束。 |
| 11 | `create_backup` 未持 `sync_lock` | 已修 | `create_backup` 在外层获取 `sync_lock(db_lock_path(db_path))`（锁被占用时抛 `BackupError`），实际逻辑移入 `_create_backup_locked`；测试持锁调用失败且不生成目录，释放后成功。 |
| 12 | `app.css` `.select` 误用 `composes` | 已修 | 合并为 `.input, .select { … }`、`:focus`、`:focus-visible` 共享规则，移除 `composes`。`npm run check` 0 errors、构建/E2E 通过。 |
| 13 | API 布尔字段/`level_2`/`Relation` 类型不一致 | 已修 | `queries` 序列化层统一转 `bool`（`x_antibody`、`is_official_reference`、`is_extended`、types.is_primary、aliases.verified、skills.is_signature、images.transparent、edges.is_primary_line）；`LIST_COLUMNS` 补 `d.level_2`；`types.ts` `Relation` 补 `direction`/`from_id`。测试断言 API 全为 JSON 布尔且 list 含 `level_2`。 |

### 2.2 报告 002（1 P0 + 14 P1）

| # | 主题 | 结论 | 依据 / 落地 |
|---|---|---|---|
| P0-1 | `TokenBucket` 在 0<rate<1 死循环 | 已修 | 容量 `max(1.0, rate)`；拒绝非数值/bool/NaN/±inf/≤0（`ValueError`，`Fetcher` 构造同样校验）；`acquire(block=True)->True`，`block=False` 不足时立即返回 `False` 且不扣令牌；假时钟注入 `_monotonic/_sleep`。测试：0.5/2/10/0.1 req/s 精确等待序列、不死循环、不超额、非阻塞契约、Fetcher 集成、20 线程并发包络。 |
| P1-2 | `naming.is_japanese` 下界空串 | 驳回（证据不成立） | 源码为 U+3040（同 001-3）；`is_japanese("Agumon") is False`、`is_japanese("アグモン") True`。未改生产逻辑，新增 ASCII/平假名/片假名/扩展假名/汉字代表字符测试。 |
| P1-3 | `_XAB_RE` 误匹配 `x/xa/xb/xab` 且 CJK 相邻 X 不归一 | 已修 | 新正则为 `x[\s\-_]*antibody | x\s*抗体 | (?<![A-Za-z0-9])x(?=\s*[)\]]*\s*$)`：保留 `X-Antibody/X Antibody/X抗体/尾随 X`（含 `亚古兽X`、`亚古兽（黑）X`、`Metal Greymon (Blue) X`），不再匹配 `xa/xb/xab`、`Death-X-*`、`DX/GX/EX/XV/XT/XW/Xros`。测试覆盖全部合法/否定用例。只读影响扫描（`data/reports/naming-xab-impact-2026-12-24.json` 与 `-changed-`）：8650 个名称/别名中 482 个键变化 = CJK `X抗体`/韩文统一 243 + 尾随 X 统一 232 + Death-X 修正 7；新增 78 个跨实体键碰撞（均为同一角色的异名/简繁实体，未来精确匹配会进入歧义隔离而非误合并）。**未改动真实库或别名数据**，仅代码与测试；下次同步起生效。 |
| P1-4 | `_migrate_v6` 未处理 `run_id IS NULL` | 已修 | `COALESCE(run_id, 'legacy')`；测试构造 v5 表（PK=source）含 NULL 与正常 run_id 两行，升级成功且记录保留、复合主键在位。 |
| P1-5 | `_migrate_v2` 单条 `IN` 超变量上限 | 已修 | `drop_ids` 按 500 分批删除；测试 33001 条重复别名迁移成功、来源/verified 合并。 |
| P1-6 | manifest/connect_readonly/reconcile URI 未转义 | 已修 | 统一 `readonly_uri()`（同 001-9）。 |
| P1-7 | `_write_cache` 固定 `.tmp` 并发竞争 | 已修 | `tempfile.mkstemp` 唯一临时文件 + `os.replace`，异常清理；测试 12 线程同 key 写缓存无异常、JSON 完整、无临时残留。 |
| P1-8 | `Matcher.resolve` 歧义指纹依赖 candidates 顺序 | 已修 | 指纹/载荷前 `candidates=sorted(candidates)`；测试交换 seed 顺序指纹与候选列表一致。 |
| P1-9 | `infer_relations`/`import_game_stats` 复核入队无指纹 | 已修 | 共享 `review_fingerprint()`（与 `queue_review` 同公式）；重复调用行数不变；`infer_relations` 计数改为 `rowcount` 判定。测试覆盖重复执行。 |
| P1-10 | `_prov` `INSERT OR IGNORE` 导致溯源陈旧 | 已修 | 因 `UNIQUE(entity_type, entity_id, field, source)` 存在，改为 `ON CONFLICT ... DO UPDATE`（source_url 保留、retrieved_at/confidence/value_hash/run_id 更新）；测试同源字段变更后 `value_hash`/`run_id` 更新且不增行。 |
| P1-11 | `_pick_name` 未知 `NameStatus` 抛异常 | 已修 | `_name_status_rank` 容错回退 `unverified` 并告警；测试未知状态不崩溃且可正常合并入库。 |
| P1-12 | `_merge_image` 每实体遍历整个缓存目录 | 已修 | `CanonicalStore` 懒建一次按 id 索引（排序文件名、仅普通文件）；测试两实体仅扫描一次、两个候选文件稳定取首个、目录项忽略。 |
| P1-13 | `digimons_net` `save_raw("records")` 覆盖 `records.json` 契约 | 已修 | 改名为 `records_index` 并补 `_report(...)`；测试 fake fetcher 验证只生成 `records_index.json`、不产生 `records.json`，`fetch_report.raw_completeness=True`。 |
| P1-14 | `EvolutionResolver._upsert_edge` 与 `(from,to,type,source)` 唯一约束冲突 | 延后（非生产路径可达 + 合并风险） | 生产路径仅在每次全量构建的新候选库上由 resolver 独占写边，`_upsert_edge` 自身按 `(from,to,type)` 去重，真实库 19137 边中 `(from,to,type)` 重复数为 0；重复行只能由 `CanonicalStore.add_edge`（仅测试夹具/外部工具）预置产生，强行合并删除行会使既有 `provenance.entity_id` 指向失效边。保留现状并在文档记录该不变量。 |
| P1-15 | resolver 中文名用 `normalize_key` 而非 `normalize_key_zh` | 已修 | `_load` 对 `name_zh_cn` 同时建 `normalize_key_zh` 索引；`resolve_source` 通过 `_lookup_name` 同时尝试简繁键。测试：库中 `亚古兽` 可被 `亞古獸` 引用解析，`dapi` 非 ASCII 数字 `²` 返回 None 不抛错。 |

### 2.3 报告 003（4 P0 + 14 P1）

| # | 主题 | 结论 | 依据 / 落地 |
|---|---|---|---|
| P0-1 | ReArise 技能描述配置键 `desc_col` 与读取 `desc_cols` 不匹配 | 已修 | 配置改为 `desc_cols:["description"]`，读取器兼容旧 `desc_col` 并在 `_read_skill_rows` 校验。测试导入后 `火焰彈`/`普通攻擊` 描述非空。真实库现状：ReArise 2004 条 `game_skill.description` 全 NULL，其他 6 游戏 5120/5201 非空；本轮**未改真实库**，下次 `ingest_reverse.py` 重跑可补齐。 |
| P0-2 | wikitext 空标签 `< >` 触发 `IndexError` | 已修 | `parts` 为空时原样保留标签文本并前进；`a <> b`、`a <   > b` 不崩溃且保真。 |
| P0-3 | 自闭合/未闭合 `<ref/>` 吞正文并残留 `>` | 已修 | 自闭合 `/>` 仅跳过标签本身；未闭合仅去开标签、保留后续正文；补齐正确闭包匹配。测试三种输入。 |
| P0-4 | `migrate_image_paths --dry-run` 仍迁移 schema/checkpoint/加锁 | 已修 | dry-run 走 `connect_readonly`、不 `create_schema`、不 checkpoint、不备份、不创建 lock 文件、不建目录；测试 `user_version=7` 与文件 SHA 不变、无备份/锁文件。 |
| P1-5 | `download_images --force` 跳过已 `downloaded` 行 | 已修 | `force=True` 查询包含全部行；测试已有 downloaded 行在 `--force` 下重下并更新文件与 `sha256`。 |
| P1-6 | AVIF/BMP/VP8X 被误判损坏 | 已修 | `_image_dimensions` 增加 BMP（CORE/INFO header）、WebP VP8X 解析，未覆盖格式回退 Pillow；测试 BMP、VP8X、TIFF(Pillow) 与非法字节。AVIF 走 Pillow 回退，取决于本机 Pillow 编解码支持（Pillow 12 环境可用性未单独构造 AVIF 样本，列为未测项）。 |
| P1-7 | 缩略图非原子写 + 损坏缩略图被永久复用 | 已修 | `_write_thumbnail` 唯一临时文件 + `os.replace`；`ensure_thumbnails` 复用前校验可解码尺寸，损坏则重建；写入后仍不可读记失败。测试 0 字节残留被重建为有效 PNG 并更新宽高。 |
| P1-8 | `download_all` 资源清理与 `read_bytes` 异常 | 已修 | `try/finally` 关闭连接与自有 fetcher；已有文件读取 `OSError` 视为损坏并重下；每 25 行/成功批次提交，临时名唯一。测试模拟 `PermissionError` 后仍成功下载并写入。 |
| P1-9 | 多个写库脚本缺 `sync_lock`/哈希刷新 | 已修 | `ingest_reverse.main`（包含 ingest+重校验+`stamp_db_hash`）、`download_images.main`、`generate_transliterations.main --apply`（含重新生成报告与 stamp）、`review_queue resolve`、API resolve 全部在 `sync_lock` 内执行并刷新 manifest/report 哈希。测试：API/CLI resolve 后 consistency 三项 true；音译 `--apply` 后 manifest db/report sha 与新 DB/报告一致。 |
| P1-10 | `ingest_reverse` dry-run 写报告；重跑不清旧 stats/edges/provenance | 已修 | dry-run 不建目录、不写 CSV/JSON；重跑按来源清理不再产出的 `game_digimon_stats`、`evolution_edge` 及其 provenance（两阶段避免跨游戏 corroboration 孤儿）。测试 dry-run 不产生文件；删除 greymon 与 ReArise 边后重跑旧行/provenance 清除、另一游戏不受影响。 |
| P1-11 | `review_queue show` 受默认列表 limit 限制 | 已修 | `queries.get_review_item(conn,id)` 主键直查；测试插入 230+ 条后 show 最大 id 退出 0。 |
| P1-12 | `backup_local` integrity 失败仍返回 0 | 已修 | `integrity_ok` 非真打印错误并返回 1；测试 monkeypatch `inspect_backup`。 |
| P1-13 | wheel 未打包 `scripts` 导致 console script 导入失败 | 已修 | `[tool.hatch.build.targets.wheel] packages` 增加 `scripts`，新增 `scripts/__init__.py`。实跑 `uv build --wheel --offline` 成功，wheel 含 18 个 scripts 文件；在 `data/reports/wheelvenv` 隔离 venv `--no-deps` 安装后 `diagnose.exe --help` 退出 0，且对真实库只读实际运行 `diagnose --json --db …` 输出 `exists=True schema=9 quality_report_matches_db=True database_sha256_matches_db=True`。 |
| P1-14 | `diagnose`/`migrate_image_paths` SQLite URI 未转义 | 已修 | 统一 `readonly_uri()`；特殊路径测试覆盖 diagnose。 |
| P1-15 | 多行共享旧文件被误标 missing；先改文件名后提交 | 已修 | 记录 `renamed_map`（旧相对路径→新规范名），后续行复用映射；dry-run 也按计划映射统计；测试两行指向同一旧文件均 `downloaded` 且指向同一新文件，旧名不残留。（DB 提交仍后于文件改名，预先的全量备份为回退保障，崩溃窗口记录在案。） |
| P1-16 | `extract_template` 前缀误匹配；超深嵌套未标 unresolved | 已修 | 正则要求模板名后接空白/`|`/`}` 边界；`depth>12` 返回 `(text, "{{" in text)`。测试 `Digimon2/Digimonlist` 不误配、14 层嵌套 unresolved=True。 |
| P1-17 | `self_check` 未校验 database.exists/integrity_ok | 已修 | `required` 增加 `database_exists`、`integrity_ok`；测试参数化拒绝 false/None/缺失及缺 `database` 段；`_diagnose_report` 夹具更新。 |
| P1-18 | `dev.ps1` 停止提示只杀 cmd 不杀 vite 子进程 | 已修 | 提示与注释改为 `taskkill /PID <PID> /T /F`；实跑启动后 API health 200（`db_ready:true`）、web 5173 200，按 PID 树终止后 8000/5173 释放。另修首次运行因 `uv run` 同步环境超过 21s 就绪窗口：第二次 6s 内就绪。 |

### 2.4 报告 004（6 P1）

| # | 主题 | 结论 | 依据 / 落地 |
|---|---|---|---|
| 1 | `--force` 在锁外删除 `.http_cache` | 已修 | 删除缓存移入 `_run_locked`（已被 sync_lock 包裹）；持有锁时 `--force` 返回 1 且 sentinel 保留。 |
| 2 | 报告 JSON 提升失败未写草稿 manifest | 已修 | `except ReportPublishError` 写 `state_committed=false, report_sha256=null` 草稿 manifest；`_recover_uncommitted_publish` 支持 report_sha=null：校验 db sha/run/sources/snapshot，保存 state，重新 `run_and_write` 生成报告并写入 sha 后标 committed。测试注入 JSON 替换失败→草稿→故障清除后下一次 run 恢复为一致 manifest 且不重建 DB。 |
| 3 | 空/空白 `--sources` 被放行 | 已修 | 解析后去重并拒绝空列表返回 1；测试 `""`/空格/`, ` 不触碰库、不留候选。 |
| 4 | 增量 no-op 跳过 `--images` | 已修 | 仅当未请求 `--images` 或已有 `image_stage=="ok"` 才 no-op；否则继续构建+发布+图片阶段。测试首次 skipped 后 `--images` 同载荷触发下载并记为 ok。 |
| 5 | `verify_samples` 读写连接 + 负 `--n` | 已修 | 改用 `connect_readonly`；`--n<0` 返回 2；读取校验前后 DB 哈希不变；固定名单 LIKE 回退加 `ORDER BY id LIMIT 1`，空白名称按缺失判定。 |
| 6 | 分页测试实际请求列表接口 | 已修 | 改为 `/api/search?q=a` 两页不重叠且 total 一致（测试改名 `test_search_pagination_pages_do_not_overlap`）。 |

### 2.5 报告 005（4 P1）

| # | 主题 | 结论 | 依据 / 落地 |
|---|---|---|---|
| 1 | `test_review_queue._api_client` 污染全局 env 且未管理 TestClient | 已修 | 改为 pytest 夹具 `api_client`（`monkeypatch.setenv` + `with TestClient(app)` context manager），并在测试中显式 `DIGIDEX_ENV=development`；默认拒绝另设参数化测试覆盖。 |
| 2 | `test_special_cases` 两个用例名不副实 | 已修 | 多属性测试实际调用 `DapiAdapter._to_record` 传入 `[{"attribute":"Unknown"},{"attribute":"Data"}]` 并入库断言 `attribute=data`；类型冲突用例改为断言两源类型均经 M2M 保留 + level 冲突入库（类型不属于 level/attribute 冲突优先级策略，已在用例文档中说明，未伪造 `data_conflict` 行为）。 |
| 3 | `test_export` 恒真断言 `aliases or True` | 已修 | 改为 `isinstance(aliases, list)`，另加真实插入别名行后导出的非空断言测试；同时修复 N+1 断言的布尔优先级与空白敏感问题。 |
| 4 | 图片故障测试依赖 `datetime('now')` 秒精度 | 已修 | 改为确定性 `thumbnail='thumbs/digi_00001.png'` 内容变更；重跑通过。 |

### 2.6 报告 006（0 P0/P1）

- 无 P0/P1。采纳其中与数据冲突来源相关的测试强化：`test_conflict_records_real_sources_and_reason` 增加 `(source, source_id, value)` 精确配对、`source_a != source_b`、`chosen_value` 断言；`test_merge_is_idempotent` 等其余 P2 断言缺口记录为后续测试债（§3）。

## 三、P2 与测试债处置摘要

已顺手修复：`review_conflicts` Markdown 分隔行少一列（并加测试）；`_publish_reports` 改写 staged JSON 改原子替换；`validate_data --json` 自动创建父目录；`self_check`/`diagnose` 子进程 UTF-8 解码与 `--realdb` 档位一致；`prune_backups keep=0` 不再删除刚创建备份；`validate_backup` 非法 JSON 包装 `BackupError`；`verify_samples` LIKE 回退确定性排序与空白判定；`validator.run_and_write` 只读打开。

保留未改（记录为后续维护项）：ETag 弱标签/多值解析与 `_trigram_unavailable` 冗余检查；`list/count` WHERE 构造去重；`resolve_review` 已合并 `_db_path()`；`_now_ts` 秒级时间戳；`validate_backup` 未校验 images 目录哈希；`session` 级 `fixture_db` 被旧测试原地修改的隔离问题（新增测试均使用独立临时库，未改动旧夹具行为）；`static` 资源/存储 P2 项（client 编码、meta 并发、localStorage 边界）；`benchmark_api` 错误包装与端口差；`self_check` 其余 P2；`review_queue` 导出原子写；`wikitext` 死代码与部分 `ol` 余量断言。这些均非本轮 P0/P1，且改动会扩大回归面，按任务书“禁止仅按模型报告改代码”保留。

## 四、验收实跑记录（2026-12-24）

| 项 | 命令 | 退出码 | 结果 / 时间 |
|---|---|---|---|
| 静态检查 | `uv run --no-sync ruff check .` | 0 | All checks passed（22:24） |
| Python hermetic | `uv run --no-sync python -m pytest -p no:cacheprovider -o addopts="" -q -m "not realdb"` | 0 | **535 passed, 12 deselected**（基线 430；新增 105 项，22:31 最终计数） |
| Python realdb | `uv run --no-sync python -m pytest -p no:cacheprovider -o addopts="" -q -m realdb` | 0 | **12 passed**（22:07） |
| 前端类型检查 | `cd apps/web && npm run check` | 0 | 373 FILES 0 ERRORS 0 WARNINGS（22:08） |
| 前端单测 | `cd apps/web && npm run test` | 0 | 3 files / 15 tests passed（22:08） |
| 前端构建 | `cd apps/web && npm run build` | 0 | 成功（22:08） |
| fixture E2E | `cd apps/web && npm run test:e2e` | 0 | 28/28 passed（22:09） |
| realdb E2E | `cd apps/web && npm run test:e2e:realdb` | 0 | 24/24 passed（22:12；修正路径后不再 skip） |
| self_check hermetic | `uv run python scripts/self_check.py --gate hermetic` | 0 | 6 checks, 1 skipped（diagnose 按档位 SKIP）（22:14） |
| self_check realdb | `uv run python scripts/self_check.py --gate realdb` | 0 | 7 checks, 0 skipped（22:15） |
| self_check publish | `uv run python scripts/self_check.py --gate publish` | 0 | 9 checks, 0 skipped；validate 0 errors/2 warnings/5 info；verify 50/50 固定 16/16（22:16） |
| wheel 构建/安装 | `uv build --wheel --offline --out-dir data/reports/wheelcheck`；`uv venv --offline data/reports/wheelvenv`；`uv pip install --offline --no-deps …`；`diagnose.exe --help` 与 `diagnose.exe --json --db data/digidex.sqlite` | 0 / 0 / 0 / 0 | wheel 含 `scripts/*`；隔离 venv 只读 diagnose 输出 `exists=True schema=9 quality_report_matches_db=True database_sha256_matches_db=True`（22:19） |
| 本地包装启动 | `pwsh -NoProfile -ExecutionPolicy Bypass -File scripts\dev.ps1` 后轮询 `/api/health`、`/`，`taskkill /PID … /T /F` 收尾 | 0 | 第二次启动 6s 内 `health 200 db_ready=true`、`web 200`；进程树终止后 8000/5173 释放（22:21）。首次启动因 `uv run` 同步环境超过 21s 轮询窗口未就绪，随后被清理，记录为已观察到的首启耗时。 |
| 真实库只读复核 | `diagnose.py --json`、`consistency_report`、SHA-256 | 0 | `a43107c0…` 前后一致；`quality_report_matches_db=true`；manifest db/report/report_db/schema 版次四项 true；schema 9、snapshot 2026-12-23、1754 只（1338 官方 + 416 扩展）、integrity ok（22:07/22:16/22:24）。 |

- 基线对比：上一阶段收尾（main `cf548c7`）为 430 hermetic + 12 realdb、fixture 28、realdb 24、三档门禁全绿；本轮新增/加强 105 个测试，全部门禁保持通过。
- 证据文件：`data/reports/naming-xab-impact-2026-12-24.json`、`data/reports/naming-xab-impact-changed-2026-12-24.json`、`data/reports/wheelcheck/digidex-0.1.0-py3-none-any.whl`、`data/reports/wheelvenv/`（均在 gitignore 的 `data/reports/`）。

## 五、未测与限制（如实记录）

- 真实库未写入任何数据：ReArise 2004 条空描述、3138 条 pending 图片、2066 条复核队列等现状保持；`naming._XAB_RE` 影响只在只读扫描中评估（482/8650 键变化、78 个新跨实体键碰撞落入歧义路径），未重建索引或改写别名。
- AVIF 实际样本未构造（依赖 Pillow 编解码）；只有 BMP/VP8X/TIFF 实测。`download_images` 未对真实站点执行下载（按许可与不触碰真实资料原则，仅合成测试）。
- `generate_transliterations --apply` 仅在临时合成库验证锁/报告/清单刷新，未对真实库执行；`download_images`/`ingest_reverse` 的真实网络/真实数据重跑未执行。
- wheel 安装用 `--no-deps`（离线环境不拉依赖）；完整依赖隔离安装未测，但在项目 venv 中 console script `uv run --offline --no-sync diagnose --help` 与 `uv run python scripts/...` 全量测试已覆盖。
- `scripts/dev.ps1` 首启 `uv run` 环境同步耗时超过 21s 才就绪；脚本本身无错误，第二轮 6s 就绪。未改变其启动命令（仅设置 `DIGIDEX_ENV=development` 与修正停止提示）。
- 未执行公网部署、未访问外部付费 API、未调用 Microsoft Office、未创建 GitHub Actions、未新建分支/worktree；`AGENTS.md`/`CLAUDE.md` 脏改动、历史未跟踪文档与本轮任务书保持未提交。
- **Gemini Helium Medium 全量复审**：本轮未在本会话内调用外部模型/联网服务；已保存独立证据（本报告、测试、wheel、命名影响扫描、真实库哈希），交主管/复审方按原文 6 分块 + 本轮 diff 复审后再决定下一阶段。

## 六、复验与手递

```powershell
cd D:\Projects\digimon-dictionary
uv run --no-sync ruff check .
uv run --no-sync python -m pytest -q -m "not realdb"
uv run --no-sync python -m pytest -q -m realdb
cd apps\web; npm run check; npm run test; npm run build; npm run test:e2e; npm run test:e2e:realdb
cd ..\..; uv run python scripts\self_check.py --gate hermetic
uv run python scripts\self_check.py --gate realdb
uv run python scripts\self_check.py --gate publish
uv run python scripts\diagnose.py
```

本轮改动将仅提交经上述核验的文件（新增 `scripts/__init__.py`、`tests/unit/test_token_bucket.py`、`tests/unit/test_helium_data_integrity.py`、`tests/unit/test_helium_scripts.py`、本报告与部署文档更新），并普通推送至 `origin/main`；`apps/web/tests/fixtures/.sync.lock` 为 E2E 运行时锁文件，不提交。
