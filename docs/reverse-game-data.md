# 逆向游戏数据接入 DigiDex（reverse-games）

> 数据来源：16 个数码宝贝手游的逆向产物，汇总在 `reverse/图鉴候选库/`。
> 接入脚本：`scripts/ingest_reverse.py`（CLI：`uv run python scripts/ingest_reverse.py`，pyproject 入口 `ingest-reverse`）。

## 原则（遵循 AGENTS.md 不可协商项）

- **不改动 canonical 世界观字段**：只写游戏域数据（`game` / `game_digimon_stats` / `game_skill`）与带来源标记的 `evolution_edge`（`source = reverse-games:<game-short>`、`confidence = medium`、`is_primary_line = 0`）。`digimon` 的三语言名、等级、属性、类型、简介不动。
- **游戏数值与世界观分离**：每个游戏的全部原始字段以 JSON 存入 `game_digimon_stats.extras`（`variants` 保留同一 canonical 实体在游戏内的多个本地变体，`local_ids`、`library_table` 标注出处）。不猜字段语义，不填 `hp/sp/...` 公共列（保留 NULL）。
- **精确匹配**：名称经 NFKC + casefold + 空白折叠后与 canonical 的 `name_zh_cn/name_zh_tw/name_en/name_ja/name_romanized` 精确相等；先查 canonical 名字列，再退到 `digimon_alias`。一条记录有多个语言名时逐个尝试：任一语言名唯一命中即匹配（例如 `zh_tw` 名重复而 `en` 名唯一）；只有全部名字都无唯一命中、且至少一个名字对应多个实体时才判 ambiguous。不做模糊/繁简/罗马字转换。无命中 → unmatched。
- **进化边去重**：若同一 `(from, to, evolution_type)` 已存在（canonical 来源或其他逆向游戏），不再插入重复边，改为在既有边上追加一条 `reverse-games:*` 的 `provenance` 作为佐证（计入 `edges_confirmed`）；只有全新的关系才插入新边（`edges_added`，`confidence=medium`、`is_primary_line=0`）。
- **别名**：游戏内的其他语言名（如 ReArise 的繁中/韩文名）若与 canonical 现有名称不同，写入 `digimon_alias`（`alias_type='game_translation'`、`source='reverse-games:<short>'`、`verified=0`）；每次写入后重建 FTS（`CanonicalStore.rebuild_fts`）。
- **未匹配/歧义 → 审查队列**：写入 `manual_review_queue`（`entity_type='reverse_game_entity'`，带 sha256 `fingerprint` 去重），每游戏最多 200 条入队，完整名单落在 `data/reports/reverse-unmatched-<short>.csv`。
- **出处**：`provenance` 记录 `game_digimon_stats.extras` 与 `evolution_edge.edge`（source、source_url=库内相对路径、confidence=medium、value_hash、run_id）。
- **幂等**：重跑对同一 game/source 做 upsert/先删后插，不产生重复。

## 映射到的表

| 表 | 写入内容 | 键 |
|---|---|---|
| `game` | 9 个有实体表的游戏（short 名如 `rearise-99.9.0`） | `name` UNIQUE |
| `game_digimon_stats` | 每个 (game, canonical digimon) 一行；`extras` = `{source, library_table, local_ids, variants:[原始行…]}` | `(game_id, digimon_id)` |
| `game_skill` | ReArise 带 digimon→skill 关联写入 `digimon_id`；其余游戏以技能表列出的名称为准（`digimon_id` 为 NULL）；重跑前按 `(game_id, source)` 先删后插 | `(game_id, name, digimon_id)` |
| `evolution_edge` | `evolution_edges_all.csv` 的统一边（name→canonical 映射）；`evolution_type` 由 `edge_kind` 映射（evolve/next_forms/grade/Normal → `normal`；同名升星、childhood、handbook 相邻、Super/Ultimate → `game_specific`）；`condition` 存 JSON（kind、extra、local ids、来源表） | `(from,to,type,source)` |
| `manual_review_queue` | 未匹配/歧义实体摘要 | `fingerprint` 唯一 |
| `provenance` | 上述 stats 与 edge 的出处 | `(entity_type, entity_id, field, source)` |

## 当前覆盖（游戏 × 数据）

| game short | 名称 | 实体表 | 行数 | 技能 | 进化边来源 |
|---|---|---|---:|---|---|
| rearise-99.9.0 | Digimon ReArise | Entity_DigimonMaster | 3,271 | SkillMaster + DigimonSkillMaster 关联 | EvolveMaster 949 + Childhood 728 |
| src112-1.12 | 数码宝贝源码 | CSVPet | 921 | CSVSkillBase | CSVPetEvolve 418 |
| guopan-1.3.0.51629 | 数码大冒险 | cards | 561 | skill 9,494 | — |
| crusader-uc-1.3.0 | 圣十字军 九游 | DigimonCardMaster (无表头) | 2,785 | SkillTable 219 | — |
| anfeng-1.2 | 数码宝贝复刻 | Monsters_template | 14,109 | skill_template 17,842 | — |
| xiangyu-1.3000 | 数码宝贝相遇 | digimon_candidates | 246 | CSVSkillBase 809 | evolve_candidates 241 |
| soulchaser-3.1.04 | Digimon Soul Chaser TW | soul_entities | 132 | — | soul_edges 91 |
| 110-1.10.1 | 进化吧数码兽 | HeroAttr.tab | 259 | — | — |
| tttsms-3.0.1 | 天天数码兽 | tttsms_entities | 224 | — | tttsms_edges 120 |

尚未经本脚本接入：新世纪 4.4.0（无本地名表，配置在远端）、Links、口袋数码兽、Heroes、究极数码暴龙、Crusader JP/TW（与九游同源表）。

## 运行

```bash
# 先有真实库（sync_data 完成后）
uv run python scripts/ingest_reverse.py --dry-run     # 统计，不提交
uv run python scripts/ingest_reverse.py               # 写入 data/digidex.sqlite
# 输出: data/reports/reverse-ingest.json + data/reports/reverse-unmatched-<short>.csv
```

测试：`tests/unit/test_ingest_reverse.py`（合成库：精确/歧义/未匹配、stats、skills、edges、审查队列、幂等、dry-run 回滚）。

## 实跑结果（2026-12-23，真实库 1,754 digimon）

- 游戏实体 22,313 行 → matched 14,255 / ambiguous 147 / unmatched 7,911。
- `game` 9 行；`game_digimon_stats` 1,973 行；`game_skill` 7,205 行。
- `evolution_edge` 逆向来源 214 条新增（`normal` 30、`game_specific` 184），另有 969 条与既有 canonical 边相同、已并入 provenance 佐证，未产生重复边。
- `digimon_alias` 逆向来源 468 条（`game_translation`，verified=0）；FTS 已重建。
- `manual_review_queue` 1,290 条（`reverse_game_entity`，每游戏上限 200；全量在 `data/reports/reverse-unmatched-<short>.csv`）。
- `validate_data.py`：0 errors / 2 warnings / 5 info（2 条为既有 missing_name 警示）。
- 审查报告：`data/reports/reverse-ingest.json`（逐游戏计数）。
