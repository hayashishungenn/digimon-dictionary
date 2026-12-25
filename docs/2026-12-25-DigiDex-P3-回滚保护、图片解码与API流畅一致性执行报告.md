# DigiDex P3 执行报告｜回滚保护、图片解码、发布身份与 API/界面流畅一致性

- 基线：`main` @ `8799187523e44738e3608ed62022562ce0ee9564`（P2 冻结提交）。
- 执行时间：2026-12-25 19:40–21:20 +0800（北京时间 DeepSeek 谷时；独立 Codex 6.3 Astra Medium 审核已全量通过并放行）。
- 环境：Windows 11 Pro 26300、Python 3.14.3、SQLite 3.50.4、Pillow 12.3.0、FastAPI 0.141.1、Starlette 1.6.0、httpx 0.28.1、pydantic 2.13.4、Node v26.15.0、npm 11.21.3、uv 0.13.14、Playwright Chromium headless。
- 版本与构建号：从最早已有历史证据顺延：首个提交 `df2c29f` 的 `pyproject.toml`/API 为 `0.1.0`、Web `package.json` 为 `0.0.1`；本阶段 Python/API 升为 `0.1.1`，Web 升为 `0.0.2`（`package-lock` 同步，`uv.lock` 仅同步项目版本并保留 revision 3）。历史无既有内部构建号，新增 `BUILD_NUMBER = 106`（单调、不随版本重置；等于本阶段交付提交后的仓库修订数），由 `/api/health` 的 `version`/`build` 暴露。未改写任何历史提交/标签。
- 边界：未访问真实网络数据源、未执行真实在线同步/发布、未写入真实库/真实缓存/APK/素材、未新增或恢复 GitHub Actions、未调用 Microsoft Office；全部新增测试/复现均使用 `tmp_path` 合成文件与 MockTransport。`AGENTS.md`、`CLAUDE.md`、历史未跟踪文档与任务书保持原样，不纳入本轮提交。

## 1. 开工核对与 P0 红灯证据

开工核对：`main` 无分支/worktree 变更；`git status` 仅既有 `M AGENTS.md`、`M CLAUDE.md`、历史/任务书未跟踪 docs；无 `.github/workflows`。P0 失败回归先写并运行，红灯日志保留在 `data/reports/p3_p0_red.log`（4 failed）：

| P0 | 失败测试（修复前红灯） | 修复前现象 |
|---|---|---|
| P0-1 | `test_p0_1_create_backup_never_deletes_or_overwrites_existing_user_dir` | 已有 `out_dir`（含 `user_important.txt` 与 `images/keep.png`）被 `create_backup` 递归删除 |
| P0-2 | `test_p0_2_restore_interrupt_after_first_move_restores_or_preserves_original` | 首次移走原件后注入 `KeyboardInterrupt`，原目标 DB 丢失且无回滚副本 |
| P0-3 | `test_p0_3_db_rollback_failure_never_deletes_only_old_image` | DB 提交失败 + 新图 `unlink()` 失败时，`finally` 删除唯一 `.old` 原图 |
| R-3/P1 | `test_prune_keep_exact_resolves_relative_and_absolute_paths` | 相对 `backup_root` + 绝对 `keep_exact` 误删受保护备份 |

修复后以上测试全部转绿；补充的 `test_create_backup_hash_read_failure_fails_closed` 等亦通过。

## 2. 修复明细

### 2.1 P0 阻断门禁（`pipeline/core/backup.py`、`scripts/download_images.py`）

- **P0-1**：`create_backup` 不再以 `exist_ok=True` 占用/覆盖 `out_dir`；先拒绝任何已存在的文件/符号链接/目录（含空目录、含 `images/` 的用户目录）。全部复制、摘要与 `validate_backup` 在 `backup_root` 下独占创建的临时目录完成，校验通过后再发布为最终唯一目录；任何失败（含 `BaseException`）只清理本次独占暂存目录。默认目录名加入毫秒与随机后缀；显式 `out_dir` 冲突直接 `BackupError`。
- **P0-2**：`_commit_with_rollback` 在**任何** `os.replace` 前预分配回滚目录/原件路径、登记 `placed` 状态并写持久化 journal（`.digidex-restore-<dbhash>.journal.json`，原子写 + fsync）；失败回滚按文件系统实际状态检查原件是否存在（不再把“从未移动”误判为缺原件），任一还原失败或状态不明时保留回滚目录与 journal 并报告恢复路径；新增 `recover_interrupted_restore`/自动恢复（`restore_backup` 与 `create_backup` 启动时检测），子进程 `os._exit` 崩溃回归验证恢复完整原快照。
- **P0-3**：`download_all` 用显式 `committed` 标志控制 `.old` 删除：仅 DB `commit()` 成功后才删除 `old_path`；DB 回滚失败或 `local.unlink()` 失败时保留 `.old` 并记录可恢复路径，`finally` 不再在未提交状态下删除唯一原图；旧 downloaded 记录在旧文件保留时保持 sha/path/bytes/status 不变。

### 2.2 P1 备份、状态与同步（`backup.py`、`sync_state.py`、`sync_data.py`、`migrate_image_paths.py`）

- `backup.py`：图片复制前递归拒绝符号链接/目录联接/非普通文件并 `copytree(symlinks=True)` + 输出摘要复核；备份创建所有文件哈希走 `_sha256_required`，读失败即 `BackupError` 且无 null 清单；`prune_backups` 全部 `resolve()` 比较并拒绝越界/链接路径；`validate_backup` 要求 DB 有最新运行记录时清单 `run_id` 必须非空且匹配、`sources` 双向匹配、快照日期与 DB 证据一致；DB 无运行/快照证据时拒绝伪造 `run_id`/`sources`/`snapshot_date`；同目录不同 DB 文件名的隐式共享运行文件存在冲突时拒绝，支持显式隔离参数；暂存复制前登记清理路径、源文件消失拒绝、`_staged_matches_info` 校验清单全部应存在角色与 images 摘要。
- `sync_state.py`：`save()` 改为调用/线程锁 + 系统临时目录跨进程锁 + 唯一临时文件 + 原子替换，并发保存后文件始终完整 JSON；`_load()` 逐条校验来源条目（必须 dict、`records` 非负非 bool int、哈希类型合法），损坏条目单独隔离保留其余；`reconcile_from_db` 覆盖 `state_committed`/`is_incremental_baseline` 四组合，默认仅接受完成的增量基线，草稿仅经 `_recover_uncommitted_publish` 的 `allow_draft=True` 路径（且拒绝 `notes=partial`）恢复，并补记 `snapshot_date`。
- `sync_data.py`：`_fetch_sources` 缺失 `raw_completeness` 且 `expected_count` 不匹配拒绝；多来源部分失败时不写 raw（保留上一完整离线批次）；哈希/持久化异常时 `records_by_source` 与 `failures` 互斥且 `_write_source_sync` 每个来源只写一次状态；`_count_existing`/历史保留函数遇到已有库打开/读取失败直接中止，不再按 0 处理覆盖；`_publish` 在 `os.replace` 前最后复核候选哈希/size/WAL 等 sidecar、目标指纹与 sidecar，成功后候选清理异常独立记录而不误报发布失败；`_write_validation_report`/`_publish_reports`/`_restamp_report_db_sha` 对缺失/损坏暂存或权威 JSON 抛明确 `ReportPublishError` 并保留旧报告/暂存；`_backfill_manifest` 拒绝 DB 最新 run 与 state `run_id` 不一致；`_verify_recovery_evidence` 校验 manifest `sources` 与 DB/state/manifest 三方 `snapshot_date`；缺失 `state_run` 纳入恢复条件；增量跳过要求返回来源覆盖全部请求来源且 `added` 为空；`--skip-validation`/partial 分支检查 `checkpoint_and_close` 返回值，失败保留候选/WAL 返回非零；图片阶段 checkpoint/restamp/报告缺失时置空 manifest 哈希、记录 `image_stage=failed` 并返回 1；`fetcher.close()`/候选清理异常隔离。
- `migrate_image_paths.py`：`--backup-dir` 作为根目录，每次迁移创建唯一 `backup-<ts>-<token>` 子目录，重复迁移不再覆盖已有备份；重复执行保持缩略图字节、manifest 与 DB 逻辑记录一致（缩略图已当前时不写 DB）。

### 2.3 P1 图像解码与请求安全（`download_images.py`、`request.py`）

- `download_images.py`：多帧图片逐帧在 `load()` 前检查宽高、单帧像素与累计实际像素（TIFF `4x4+9000x16`、3 帧 GIF 512/768 边界、APNG 已测）；`ImageEnvironmentError` 区分解码环境异常（`ImportError`/`MemoryError` 不再折算 `None` 批量污染缓存）；缺失主图/空路径在 backfill/ensure 中记录失败并计数，缩略图失败清除 `digimon.thumbnail` 与旧缩略图文件；缓存命中先 `lstat` 拒绝符号链接/非普通文件并限制 `MAX_IMAGE_BYTES`，解码后再校验尺寸合理性；拒绝 URL 更新后独立 commit；`backfill_metadata`/`ensure_thumbnails` 异常时 `main()` 仍尝试刷新清单哈希并返回非零；`download_all` 中 `conn.close()` 异常仍关闭内部 Fetcher；已当前有效缩略图不重复写 DB。
- `request.py`：缓存命中先执行当前 `_check_url`（初始 URL 与缓存最终 URL，含 `allowed_hosts`）并校验字节上限；缓存键加入认证/敏感请求头摘要实现身份隔离；`get` 改用 `client.stream` 逐块累计，超限立即停止并关闭响应/底层生成器（覆盖 Content-Length、无长度分块、gzip 压缩与重定向响应体不读取）；跨域重定向移除 `Authorization`/`Cookie`/`X-Api-Key` 等敏感头，同源保留；每一跳请求独立获取对应主机 TokenBucket；`_write_cache` 抛 `OSError` 不重试 HTTP；错误消息对查询参数凭证脱敏；`__exit__` 的 close 异常不遮蔽原始异常；304 无有效缓存（含超限缓存被拒）明确报错。

### 2.4 P1 合并存储（`pipeline/merge/store.py`）

- 无键技能：缓存命中先核对 DB 行仍存在（回滚后失效），并增加跨 Store 的 DB 精确查重（含 TRIM 空白归一），同技能跨同步不重复；覆盖率审计对“原始枚举可解析但字段丢失”标 `sync_failure`，仅不可解析标 `no_level`；`level_raw`/`attribute_raw` 取获选候选的原始值；名称 provenance 哈希改取实际持久化行（COALESCE 保留旧名时一致）；`_source_last_updated` 解析带时区时间比较 UTC 并保留原字符串；简介清理为空时不覆盖已有/低优先级有效简介，原文入审核队列，provenance 按语言记录实际持久化文本与来源；缓存签名未变但索引文件消失时强制重扫同 ID 其他文件；多有效候选且 `choice=None` 标 `review` 并入队；审核入队改用精确 `ON CONFLICT(fingerprint) WHERE fingerprint IS NOT NULL DO NOTHING`；`rebuild_fts` 兼容两表/仅主表/仅 trigram/均缺失四情况并用 SAVEPOINT 保证异常回滚。

### 2.5 P1 API 一致性与界面流畅性（`apps/api/main.py`、版本）

- 写连接：先以只读文件句柄校验 SQLite 头/大小/设备 inode，再打开 `mode=rw` 并比对句柄与路径身份，确认后才执行 `PRAGMA journal_mode=WAL`/`synchronous=NORMAL`（Windows 上句柄阻止 A→B→A 替换；身份失配关闭连接并重试，最终失败 503/409），`mode=rw` 不建库。
- 一致性读：`/api/digimon` 列表+总数+ETag、`/api/meta`、详情/进化、`/api/review` 列表+总数、审核 stats/export 共享显式 `BEGIN` 读事务快照；导出改为单次 `list_review_items(limit=EXPORT_CAP+1)` 查询，超限 413（不预 count）。
- 审核决定：`stamp_db_hash()` 失败不再静默，响应返回 `hash_refreshed=false` 与 `hash_warning` 并记录错误；锁/连接在异常或 409 后释放。
- 图片：授权缓存改明确白名单（`not authorized`/`pending`/`unknown`/`unverified`/空均 `no-store`；`cc-by-*`/`explicit permission` 等才 `private, max-age=86400`）；缩略图记录存在但本地文件缺失时回退主图；本地文件读取前校验 lstat/句柄身份，消失/替换返回可控 404 而非 500。
- 输入/健康：`ids` 原始长度 >8192 或逗号 >2000 返回 422；远程图片 URL 拒绝空主机、userinfo-only、越界/非法端口；`/api/health` 校验 `digimon`+`snapshot` 最小业务表而非仅 16 字节头；审核 `note` Pydantic 层 trim 后最小长度校验。
- 版本：`APP_VERSION="0.1.1"`、`BUILD_NUMBER=106`，`/api/health` 返回 `version`/`build`；Web `0.0.2`。
- 界面：未改前端源码/设计体系；既有 29 个合成 E2E 全绿，合成性能复测见 §4；未发现需修改的实际卡顿。

## 3. 测试覆盖与补充门禁

新增/补强测试文件：`tests/integration/test_p3_backup_restore_safety.py`、`tests/integration/test_p3_sync_safety.py`、`tests/integration/test_p3_api.py`、`tests/unit/test_p3_image_cache_safety.py`、`tests/unit/test_p3_request_security.py`、`tests/unit/test_p3_store.py`，并补强 `test_migrate_image_paths.py`、`test_image_paths_api.py`、`test_sync_failures.py`、`test_download_images.py`、`test_p1_request_cache_safety.py`、`test_p2_image_cache.py`、`test_p2_store_api.py`、`test_review_queue.py`。覆盖主管 14:32 补充门禁：迁移失败/备份失败全逻辑记录与递归文件哈希及锁释放、重复迁移缩略图/manifest；备份已有目录/草稿/过期报告失败原数据不变与真实子进程中断+journal 恢复；同步真实子进程中断、独立连接验证、失败保留 manifest/state/report、无恢复调用；下载路径归属/父路径/分隔符/符号链接与禁用域零 get 调用；304 不返回超限缓存、分块消费次数与关闭、超限缓存无残留；累计像素 512/768 边界、可读头但 load 失败截断、旧 downloaded 记录不变、真实 DB 失败回滚；三态/回滚中间状态、真实 SQLite 身份失配实际重试（2 次 `_open_write`）；FTS 四组合与回滚、审核精确冲突入队。

## 4. 验收实跑（2026-12-25，最终代码）

| 项 | 实际命令 | 退出码 | 结果 |
|---|---|---|---|
| 静态检查 | `uv run --no-sync ruff check .` | 0 | All checks passed（`data/reports/p3_ruff.log`） |
| Python 离线 hermetic | `uv run --no-sync python -m pytest -p no:cacheprovider -o addopts="" -q -m "not realdb"` | 0 | **737 passed, 12 deselected, 1 warning**（基线 640，新增/加强 97；`data/reports/p3_pytest_hermetic.log`） |
| Python realdb 只读 | 同上 `-m realdb` | 0 | **12 passed, 737 deselected**（`data/reports/p3_realdb.log`） |
| 前端类型检查 | `cd apps/web && npm run check` | 0 | 373 FILES 0 ERRORS 0 WARNINGS |
| 前端单测 | `cd apps/web && npm run test` | 0 | 3 files / 15 tests passed |
| 前端生产构建 | `cd apps/web && npm run build` | 0 | 成功（adapter-auto 既有告警） |
| 合成 fixture E2E | `cd apps/web && npm run test:e2e` | 0 | **29 passed**（`data/reports/p3_e2e.log`） |
| P0 红灯留证 | 修复前运行 P3 P0 测试 | 1（预期） | 4 failed（`data/reports/p3_p0_red.log`） |

### 合成 UI 性能与交互实测（headless Chromium，合成 fixture，测毕终止）

输入：`apps/web/tests/fixtures/e2e.sqlite` 经 SQLite backup 复制到临时目录；本机临时 FastAPI + `vite preview`；指标 `data/reports/p3_ui_metrics.json`：
- 冷启动：API `/api/health` 200 `607.0 ms`；web preview 根 200 `534.1 ms`。
- 首页冷加载：`goto(load)` 到卡片可见 `957.13 ms`；TTFB `6.50 ms`；DOMContentLoaded/load `21.20/95.50 ms`；first-paint/FCP `124.0 ms`；首屏卡片 7。
- 内存：CDP JSHeapUsed `3.31 MB` / total `5.86 MB`；`performance.memory` used/total `9.54 MB`。
- API 响应：health `29.29 ms`、meta `10.16 ms`、list `6.19 ms`、search `37.14 ms`、detail `9.88 ms`、evolution d1 `5.62 ms`、d3 `4.78 ms`。
- 交互：搜索“亚古兽”到结果 `12.50 ms`；详情（含 4 个进化节点）`140.68 ms`；空搜索空态可见 `true`；控制台错误 `[]`。与 P2 同条件相比首屏 FCP 200→124 ms、搜索交互 31.76→12.50 ms、详情 170.32→140.68 ms（单次本机合成运行，不代表真实 1754 条库或移动设备）。

### 真实数据、版本构建与清理证据

- `data/digidex.sqlite` 前后 SHA-256 均为 `a43107c0b1138f8e3ce8ee0f54cc0538568b8c8bc8a5f74cf009d54308de7917`，size `28,798,976`；sidecar 保持 `-wal` 0、`-shm` 32768、无 `-journal`；`data/images/` 不存在；`reverse/` 与 16 APK 未打开/复制/启动/写入；未执行真实库迁移/发布/同步。
- 版本构建迁移：旧 `data/reports/wheelcheck/digidex-0.1.0-py3-none-any.whl` 与旧 `wheelvenv`（0.1.0）经新源码构建 `digidex-0.1.1-py3-none-any.whl`、在旧 `wheelvenv` 原位重装 0.1.1 并核对 `importlib.metadata.version=0.1.1`、dist-info 仅 0.1.1、8 个核心安装文件 SHA 与当前源码一致、`backup-local --help` 退出 0 后，删除被替代的 0.1.0 旧 wheel；`wheelvenv` 保留为当前 0.1.1 环境（该 venv 沿用原 `--no-deps` 设计，依赖第三方库的 CLI 未在该 venv 单独运行，由项目测试环境覆盖）。
- 清理：删除被新构建替代的旧 `data/reports/wheelcheck/digidex-0.1.0-py3-none-any.whl`、旧测试/构建缓存 `.pytest_cache`、`.ruff_cache`、`apps/web/playwright-report`、`apps/web/test-results`；未删除 `data/digidex.sqlite`、`data/.http_cache`、`data/reports` 历史证据、`reverse/`、`data/images/` 或任何用户数据；`.svelte-kit` 为当前 0.0.2 构建缓存未被替代，保留。

### 变更文件 SHA-256（基线 8799187 → 本轮最终）

| 文件 | 基线 SHA-256 | 本轮 SHA-256 |
|---|---|---|
| `apps/api/main.py` | `f70c666c5755d069c75cd44e33a0be71fef1e6adaf2c47e53a4eedf0535c2cfe` | `cccccf43dd7725ae3df51f25641d88d27690d39e3b1e50aeb7abe331c31f7b81` |
| `pipeline/core/backup.py` | `06accf989782b33c82c6b90ce663e0a073e89c292ea94f2fed0b33c39fed3432` | `8173a18caea6dcbb90711300f56b49596cae11ad8d353def843b53898d8137ea` |
| `pipeline/core/request.py` | `d20b94735d4193b3c913e29885812416a7f97a1280ec29a3ac539d319597c004` | `8e5ce34eed3c7697776fbf7a96851a69b3de160c4a64aca77455a8cb3063b8ec` |
| `pipeline/core/sync_state.py` | `ea7deadbc7b2a971e3b16887e8fe0c184a06871a36d60cb7f477fc1ca0e1a644` | `0c76bdf2e2a1894ffd707acc5de8f7befe5e20000964b84fb03f19ceb2f125f5` |
| `pipeline/merge/store.py` | `065664ca1cf5bee820057fe620a730fd836a44a28145fcc9812746ebd89ce9bd` | `14e077cb3ff44ac2058a030fe6e381f96e122bb45bf00106063572a2eca82cef` |
| `scripts/download_images.py` | `fdbac7a8857a37dd2d4adaf26dd2cb139d27fd8df19951efbacadf2f3edfa4ac` | `09c7fdf43df99fc7ab4e27f14f7b6a13e08379d25bb33ca0ef94ff7eb8c76107` |
| `scripts/migrate_image_paths.py` | `a4e1192d82de989fcc84f1031f895f45a4b44dfe304b53c4bf9e9b1daca2545c` | `2324a823832067dc9f9d57e127b2579d26a7cf35d558dd256af41217625ee95a` |
| `scripts/sync_data.py` | `02738ff06bdddb4a2afc6aada5213dd637245f283bafe5c468fff3c15cec6319` | `87c21355eb6709e89b82ff1abe3d21c9649f2e9747675ba8005423a59cc6ab85` |
| `pyproject.toml` | `4b8ba44419acd034cd4c124abc9aa341b813ba186e0a0b9e0bbaf67f18adde1c` | `b0949c71b4f2db70b6f23db3be873c5c67c7f8c9083e28a18eaed9a4ce3983c7` |
| `apps/web/package.json` | `36dc0942e370c8821b5960a8d69d835204a673386d72b2501acc7bf6ac8b9424` | `dc928753c836a5266bb1138b22cac92237ad975cc762b5e198d388119362f9a7` |
| `apps/web/package-lock.json` | `4d8ce6544d39a068a2df1c9adeebac4228dd3bea2fb94ff6213bb4405855f70d` | `1458000f57fe45f365166b1960f5e319c9eaed44b0b7bf7b270ed679cc36f094` |
| `uv.lock` | `7c1dd0aec010b30c612dd8300141eee549fc3e6a9f5b50b278c92daf4fa1385c` | `12ab693e667a2c640f2530ea5b679d97ce8959f1b318f346fb04febcaf61be8d` |
| `tests/integration/test_image_paths_api.py` | `eefd24042cada2690d5eca3f7d8507291e844492f39055fa92623f0d4e1e5d53` | `6c24da3507a1e5f3b9b6925296fa53c554286a722d5493a48e8b7481cfb0a7d7` |
| `tests/integration/test_migrate_image_paths.py` | `b2f7c3c8b47d067a433c663fd3f2467c9429658b36aec01906d3de53e2023e32` | `334abe0c6ea1e0c12caeb2aa3c4160e827f3e0a32903262b7159471b94520e8c` |
| `tests/integration/test_review_queue.py` | `092679167e79f5915c36bee2adc57c1b0cf4f3f5875a9922868de4354e6e5f05` | `ad41228b08782f827e00b40e7122c789d34daf06ad151d67893f1508d26ef9f6` |
| `tests/integration/test_sync_failures.py` | `a336b43cf7d7fa6a88c9b86484ffadb24d398e5cd42326f0a2ae8a9c62cfb51a` | `e28175fc6f49d9a0e0926f613a1094d8042299343484a4e724357d4502e24600` |
| `tests/unit/test_download_images.py` | `ab94e3beb6aaffaf0cfed0d17d08522077bbc899d01507e7802f3fcdf1bb68e5` | `e6922db39dc403b2cb2312effa023c536a3cb91d82ebe2f51cbbf390d8a0bfbd` |
| `tests/unit/test_p1_request_cache_safety.py` | `5fa5b123e01c27740c8c47d46d2ac8f5d0bf595e7d8172c20f7a4d5d123366c7` | `f67807409a74bc1d9ce12c07debc51d58d0b328b7504a5a8e089fc781a464802` |
| `tests/unit/test_p2_image_cache.py` | `2f9e9e5e78098b02b129e127c6769178a9afe108020e166697dc8dcc057077c7` | `99fb9a57691f9fa56d60ccdf756666746930db665f0d2c69b1c70b1f7e9f89ab` |
| `tests/unit/test_p2_store_api.py` | `334f563d980fe553107fce2129ddd86ad10333a64fc88ffb181d193ee2d1ed3d` | `3f958c074a560c7bfe4e4a198563b0f224fb8d8799d91d47d6fc68b4871591ac` |

新增未跟踪文件（本轮提交时纳入）：`tests/integration/test_p3_backup_restore_safety.py`、`tests/integration/test_p3_sync_safety.py`、`tests/integration/test_p3_api.py`、`tests/unit/test_p3_image_cache_safety.py`、`tests/unit/test_p3_request_security.py`、`tests/unit/test_p3_store.py`、本报告与 `docs/2026-12-25-DigiDex-P3-预研与任务书补充-14时断点.md`。

## 5. 未验证项与残留风险

- 未执行真实数据库迁移、发布、备份/恢复、真实图片下载/刷新或真实网络数据源同步；真实库仅只读 `realdb` 冒烟与 SHA/sidecar 核对；未打开真实 1754 条库做浏览器验收（UI 仅合成 fixture）；未触碰 16 APK/`reverse/` 素材。
- 恢复提交采用持久化 journal + 崩溃后回滚到**原完整快照**；若在全部新目标安装完成、仅 journal 清理前崩溃，恢复会回滚原快照而非完成新快照（安全优先，已在报告中说明）。journal 回滚目录与目标同卷（在目标父目录创建），跨卷/只读目标不在覆盖范围；真实大备份的 journal/恢复耗时未测。
- 写连接身份在 Windows 上通过持读句柄阻止替换（已验证 swap 被拒绝/受控 503）；POSIX 上打开句柄不阻止 rename，依赖打开前后 inode 比较，A→B→A 极端替换仍有理论窗口（未在 POSIX 实机验证）。
- 同目录恢复保护采用“自定义 DB 文件名 + 隐式运行文件已存在即拒绝，除非显式给出全部隔离参数”的策略；`digidex.sqlite` 默认路径保持原契约。
- 备份严格校验会逐行哈希全部关键表/镜像树，大规模真实库耗时未基准；旧缺证据清单按 `BackupError` 拒绝，未提供自动重建/隔离工具。
- `wheelvenv` 沿用历史 `--no-deps` 精简环境，仅验证元数据、源码一致、`backup-local --help`；依赖第三方库的 wheel CLI（如 `sync-data`）未在该 venv 独立运行，项目 `.venv` 全量测试已覆盖。
- UI 性能为单次 headless 合成运行，未做 Windows 125%/150% 缩放人工截图、真机移动网络或多轮统计；未发现需修改前端源码的实际卡顿。
- 未新增/触发 GitHub Actions 或云 CI；未调用 Microsoft Office；未修改历史提交或标签。

## 6. 复验命令

```powershell
cd D:\Projects\digimon-dictionary
uv run --no-sync ruff check .
uv run --no-sync python -m pytest -p no:cacheprovider -o addopts="" -q -m "not realdb"   # 737 passed, 12 deselected
uv run --no-sync python -m pytest -p no:cacheprovider -o addopts="" -q -m realdb         # 12 passed, 只读
cd apps\web; npm run check; npm run test; npm run build; npm run test:e2e                 # 373 files 0 err; 15 unit; build ok; 29 E2E
```
