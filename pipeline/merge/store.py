"""Canonical database writer (MERGE stage).

Takes matched entities (each = canonical slug + one or more SourceDigimon
records from different sources) and upserts them into SQLite. Tracks per-field
provenance, records genuine conflicts in `data_conflict`, and never deletes
history — the write is idempotent for incremental syncs.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pipeline.core import naming
from pipeline.core.enums import (
    AliasType,
    NameStatus,
    parse_attribute,
    parse_level,
)
from pipeline.core.models import MatchedEntity, SourceDigimon, SourceName, SourceSkill
from pipeline.sources.wikitext import strip_residual_markup

logger = logging.getLogger(__name__)

_STATUS_RANK = {
    NameStatus.OFFICIAL: 4,
    NameStatus.OFFICIAL_GAME: 3,
    NameStatus.OFFICIAL_ANIME: 3,
    NameStatus.COMMUNITY: 2,
    NameStatus.TRANSLITERATION: 1,
    NameStatus.UNVERIFIED: 0,
}

# Documented canonical priority for world-view fields (level/attribute/profile/
# first appearance/name origin) when multiple sources disagree — per product
# spec §14 the official Reference Book is authoritative, then Wikimon, then
# digi-api, then community sites. Image selection uses a separate documented
# order (see _pick_main_image). Never "first source in input order".
SOURCE_PRIORITY = {
    "official": 4,
    "wikimon": 3,
    "dapi": 2,
    "manual": 2,
    "digimons_net": 1,
    "digidb": 0,
}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _safe_int_id(value: str | None) -> int | None:
    """ASCII-only, 64-bit-bounded external id (unicode digits / huge strings -> None)."""
    if not value or len(value) > 19 or not (value.isascii() and value.isdigit()):
        return None
    parsed = int(value)
    return parsed if parsed <= 2**63 - 1 else None


def review_fingerprint(entity_type: str, entity_id: int | None, reason: str, detail: Any) -> str:
    """Stable SHA-256 fingerprint for manual_review_queue dedup/suppression.

    Distinct queue writers (CanonicalStore.queue_review, infer_relations,
    import_game_stats) share this formula so the same problem maps to one row
    regardless of which path queued it.
    """
    canonical = json.dumps(detail, ensure_ascii=False, default=str, sort_keys=True)
    return hashlib.sha256(
        f"{entity_type}|{entity_id}|{reason}|{canonical}".encode()
    ).hexdigest()


def _name_status_rank(status: str | None) -> int:
    """Status priority; an unknown SourceName.status must never abort a merge."""
    if not status:
        return _STATUS_RANK.get(NameStatus.UNVERIFIED, 0)
    try:
        return _STATUS_RANK.get(NameStatus(status), 0)
    except ValueError:
        logger.warning("unknown name status %r; treating as unverified", status)
        return _STATUS_RANK.get(NameStatus.UNVERIFIED, 0)


def _pick_name(names: list[SourceName], language: str) -> SourceName | None:
    """Pick the best name for a language by status priority."""
    candidates = [n for n in names if n.language == language and n.value and n.value.strip()]
    if not candidates:
        return None
    candidates.sort(key=lambda n: _name_status_rank(n.status), reverse=True)
    return candidates[0]


def _skill_match_key(s: SourceSkill) -> str:
    for lang in ("en", "ja", "zh_cn"):
        v = (s.names.get(lang) or "").strip()
        if v:
            return naming.normalize_key(v)
    return ""


def _tri_state(values) -> bool | None:
    """Distinguish True / explicit False / unknown (all None).

    Only explicit booleans count: a truthy non-boolean string is not proof of
    True, and an absent/None value is unknown rather than False.
    """
    known = [v for v in values if v is not None]
    if not known:
        return None
    if any(v is True for v in known):
        return True
    if any(v is False for v in known):
        return False
    return None


class CanonicalStore:
    def __init__(self, conn: sqlite3.Connection, *, run_id: str | None = None) -> None:
        self.conn = conn
        self.run_id = run_id  # provenance rows record which sync run wrote them (P1-2)
        # Lazy index of cached main images: digimon_id -> cache-relative path.
        # Built once per store from a single sorted directory scan instead of
        # globbing the whole cache root for every entity (O(N*M) -> O(M+N)).
        self._image_index: dict[int, str] | None = None
        self._image_cache_root: Path | None = None
        self._image_index_sig: tuple | None = None
        self._keyless_skill_ids: dict[tuple, int] = {}

    # ------------------------------------------------------------------ helpers
    def _lookup_type(self, name: str) -> int | None:
        row = self.conn.execute("SELECT id FROM type WHERE name = ?", [name]).fetchone()
        return row["id"] if row else None

    def _ensure_type(self, name: str) -> int:
        row = self.conn.execute("SELECT id FROM type WHERE name = ?", [name]).fetchone()
        if row:
            return row["id"]
        self.conn.execute("INSERT OR IGNORE INTO type(name) VALUES(?)", [name])
        # Always re-select by name: after an INSERT OR IGNORE that was ignored
        # (concurrent/duplicate writer) cur.lastrowid is stale (the previous
        # insert on this connection) and would return some other type's id.
        row = self.conn.execute("SELECT id FROM type WHERE name = ?", [name]).fetchone()
        if row is None:
            raise sqlite3.IntegrityError(f"type {name!r} missing after INSERT OR IGNORE")
        return row["id"]

    def _ensure_field(self, name: str) -> int:
        row = self.conn.execute("SELECT id FROM field WHERE name = ?", [name]).fetchone()
        if row:
            return row["id"]
        self.conn.execute("INSERT OR IGNORE INTO field(name) VALUES(?)", [name])
        return self.conn.execute("SELECT id FROM field WHERE name = ?", [name]).fetchone()["id"]

    def _ensure_group(self, name: str) -> int:
        row = self.conn.execute("SELECT id FROM grp WHERE name = ?", [name]).fetchone()
        if row:
            return row["id"]
        self.conn.execute("INSERT OR IGNORE INTO grp(name) VALUES(?)", [name])
        return self.conn.execute("SELECT id FROM grp WHERE name = ?", [name]).fetchone()["id"]

    def _ensure_skill(self, s: SourceSkill) -> int:
        key = _skill_match_key(s)
        if key:
            row = self.conn.execute("SELECT id FROM skill WHERE match_key = ?", [key]).fetchone()
            if row:
                # backfill missing language names/descriptions
                self._merge_skill_row(row["id"], s)
                return row["id"]
            cur = self.conn.execute(
                "INSERT INTO skill(match_key, name_zh_cn, name_en, name_ja, "
                "description_zh_cn, description_en, description_ja, source) "
                "VALUES(?,?,?,?,?,?,?,?)",
                [
                    key,
                    s.names.get("zh_cn"),
                    s.names.get("en"),
                    s.names.get("ja"),
                    s.descriptions.get("zh_cn"),
                    s.descriptions.get("en"),
                    s.descriptions.get("ja"),
                    s.source,
                ],
            )
            return cur.lastrowid
        # No reliable key: keep descriptions and dedupe identical keyless
        # records within this store (they would otherwise be inserted once per
        # source record/entity, creating orphan duplicates).
        sig = (
            s.source or "",
            tuple((s.names.get(lang) or "").strip() for lang in ("zh_cn", "en", "ja")),
            tuple((s.descriptions.get(lang) or "").strip() for lang in ("zh_cn", "en", "ja")),
        )
        existing_id = self._keyless_skill_ids.get(sig)
        if existing_id is not None:
            row = self.conn.execute(
                "SELECT id FROM skill WHERE id=? AND match_key IS NULL", [existing_id]
            ).fetchone()
            if row is not None:
                self._merge_skill_row(existing_id, s)
                return existing_id
            # transaction was rolled back: cache entry is stale
            self._keyless_skill_ids.pop(sig, None)
        # cross-Store idempotency: look up an identical keyless skill in the DB
        names = sig[1]
        descriptions = sig[2]
        db_row = self.conn.execute(
            """SELECT id FROM skill
               WHERE match_key IS NULL
                 AND TRIM(COALESCE(source, '')) = ?
                 AND TRIM(COALESCE(name_zh_cn, '')) = ?
                 AND TRIM(COALESCE(name_en, '')) = ?
                 AND TRIM(COALESCE(name_ja, '')) = ?
                 AND TRIM(COALESCE(description_zh_cn, '')) = ?
                 AND TRIM(COALESCE(description_en, '')) = ?
                 AND TRIM(COALESCE(description_ja, '')) = ?
               ORDER BY id LIMIT 1""",
            [sig[0], names[0], names[1], names[2],
             descriptions[0], descriptions[1], descriptions[2]],
        ).fetchone()
        if db_row is not None:
            self._keyless_skill_ids[sig] = db_row["id"]
            self._merge_skill_row(db_row["id"], s)
            return db_row["id"]
        cur = self.conn.execute(
            "INSERT INTO skill(match_key, name_zh_cn, name_en, name_ja, "
            "description_zh_cn, description_en, description_ja, source) "
            "VALUES(NULL, ?, ?, ?, ?, ?, ?, ?)",
            [
                s.names.get("zh_cn"), s.names.get("en"), s.names.get("ja"),
                s.descriptions.get("zh_cn"), s.descriptions.get("en"),
                s.descriptions.get("ja"), s.source,
            ],
        )
        self._keyless_skill_ids[sig] = cur.lastrowid
        return cur.lastrowid

    def _merge_skill_row(self, skill_id: int, s: SourceSkill) -> None:
        for col, lang in (("name_zh_cn", "zh_cn"), ("name_en", "en"), ("name_ja", "ja")):
            v = (s.names.get(lang) or "").strip()
            if v:
                self.conn.execute(
                    f"UPDATE skill SET {col} = COALESCE(NULLIF({col}, ''), ?) WHERE id = ?",
                    [v, skill_id],
                )
        for col, lang in (
            ("description_zh_cn", "zh_cn"),
            ("description_en", "en"),
            ("description_ja", "ja"),
        ):
            v = (s.descriptions.get(lang) or "").strip()
            if v:
                self.conn.execute(
                    f"UPDATE skill SET {col} = COALESCE(NULLIF({col}, ''), ?) WHERE id = ?",
                    [v, skill_id],
                )

    # ------------------------------------------------------------------ main
    def upsert_entity(self, entity: MatchedEntity) -> int:
        """Merge all records of an entity into the digimon table. Returns id."""
        records = [r for r in entity.records if r is not None]
        if not records:
            raise ValueError(f"entity {entity.canonical_slug} has no records")

        digimon_id = self._upsert_digimon_row(entity)
        # reset derived rows for a clean idempotent write
        self._reset_derived(digimon_id)

        for rec in records:
            self._merge_names(digimon_id, rec)
            self._merge_types(digimon_id, rec)
            self._merge_fields(digimon_id, rec)
            self._merge_groups(digimon_id, rec)
            self._merge_skills(digimon_id, rec)
            self._merge_image(digimon_id, rec)
        # profile / first appearance / name origin are single-valued fields:
        # they are merged by documented source priority, not input order.
        self._merge_profiles(digimon_id, records)
        self._merge_first_appearance(digimon_id, records)
        self._merge_name_origin(digimon_id, records)
        # record why each audited field is present or absent (P0-2): a missing
        # field is a documented gap (no_source/no_level/conflict), never a
        # silent drop. verify_samples and the validator consult this to tell a
        # real data gap from a sync/pipeline bug.
        self._record_coverage(digimon_id, records)
        return digimon_id

    # ------------------------------------------------------------------ coverage
    def _record_coverage(self, digimon_id: int, records: list[SourceDigimon]) -> None:
        """Per-field coverage audit: present | no_source | no_level | conflict |
        sync_failure.

        Distinguishes "this field is genuinely absent across all ingested
        sources" from "a source had it but the pipeline lost it". A raw value
        that fails to map to a canonical enum is recorded as no_level; a real
        unresolvable cross-source tie (already in data_conflict) as conflict.
        """
        conn = self.conn
        row = conn.execute(
            """SELECT name_zh_cn, name_en, name_ja, level, attribute, main_image,
                      profile_zh_cn, profile_en, profile_ja
               FROM digimon WHERE id = ?""",
            [digimon_id],
        ).fetchone()

        def put(field: str, status: str, sources: list[str], detail: str | None = None) -> None:
            conn.execute(
                """INSERT OR REPLACE INTO field_coverage(digimon_id, field, status, sources, detail)
                   VALUES(?,?,?,?,?)""",
                [digimon_id, field, status,
                 ",".join(sorted({s for s in sources if s})) or None, detail],
            )

        srcs = [r.source for r in records if r]

        # names
        for lang, col in (("zh_cn", "name_zh_cn"), ("en", "name_en"), ("ja", "name_ja")):
            if row[col]:
                put(lang, "present", srcs)
            else:
                provided = [
                    r.source for r in records
                    if any(n.language == lang and n.value and n.value.strip() for n in r.names)
                ]
                if provided:
                    put(lang, "sync_failure", provided,
                        "source provided a name but the merge produced no value")
                else:
                    put(lang, "no_source", srcs,
                        "no ingested source provides a name in this language")

        # level / attribute
        for col, get_raw in (
            ("level", lambda r: r.level_raw or r.level),
            ("attribute", lambda r: r.attribute_raw or r.attribute),
        ):
            if row[col] and row[col] != "unknown":
                put(col, "present", srcs)
                continue
            raw_sources = [r for r in records if get_raw(r)]
            if not raw_sources:
                put(col, "no_source", srcs, "no ingested source provides this field")
                continue
            raw_values = [str(get_raw(r)).strip() for r in raw_sources if str(get_raw(r)).strip()]
            unresolved = conn.execute(
                "SELECT COUNT(*) FROM data_conflict "
                "WHERE entity_type='digimon' AND entity_id=? AND field=? AND resolved=0",
                [digimon_id, col],
            ).fetchone()[0]
            if unresolved:
                put(col, "conflict", [r.source for r in raw_sources],
                    f"unresolved source disagreement (raw values: {raw_values[:4]})")
            else:
                parser = parse_level if col == "level" else parse_attribute
                # parseable raw enum values that failed to persist are a sync
                # failure, not a "no_level" source gap
                parseable = []
                for raw in raw_values:
                    parsed_val = parser(raw)
                    if str(getattr(parsed_val, "value", parsed_val)) not in ("unknown", ""):
                        parseable.append(raw)
                if parseable:
                    put(col, "sync_failure", [r.source for r in raw_sources],
                        f"parseable raw values were not persisted: {parseable[:4]}")
                else:
                    put(col, "no_level", [r.source for r in raw_sources],
                        f"raw values do not map to a canonical value: {raw_values[:4]}")

        # image
        if row["main_image"]:
            put("image", "present", srcs)
        else:
            img = conn.execute(
                """SELECT download_status FROM digimon_image
                   WHERE digimon_id=? AND image_type='main_image'""",
                [digimon_id],
            ).fetchone()
            img_srcs = [r.source for r in records if r.image_url]
            if img and img["download_status"] == "failed":
                put("image", "sync_failure", img_srcs, "image download failed")
            elif img:
                put("image", "sync_failure", img_srcs,
                    f"image row exists but main_image empty (status {img['download_status']})")
            elif img_srcs:
                put("image", "sync_failure", img_srcs,
                    "source provided an image URL but no image row was written")
            else:
                put("image", "no_source", srcs,
                    "no ingested source carried an image URL (wikimon images not yet extracted)")

        # skills
        n_skills = conn.execute(
            "SELECT COUNT(*) FROM digimon_skill WHERE digimon_id=?", [digimon_id]
        ).fetchone()[0]
        if n_skills:
            put("skills", "present", srcs)
        else:
            sk_srcs = [r.source for r in records if r.skills]
            if sk_srcs:
                put("skills", "sync_failure", sk_srcs,
                    "sources provided skills but none were written")
            else:
                put("skills", "no_source", srcs, "no ingested source provides skills")

        # profile (any language)
        has_profile = any(row[c] for c in ("profile_zh_cn", "profile_en", "profile_ja"))
        if has_profile:
            put("profile", "present", srcs)
        else:
            pr_srcs = [
                r.source for r in records
                if any((r.profile.get(lang) or "").strip() for lang in ("zh_cn", "en", "ja"))
            ]
            if pr_srcs:
                put("profile", "sync_failure", pr_srcs,
                    "sources provided a profile but none was written")
            else:
                put("profile", "no_source", srcs, "no ingested source provides a profile")

    # ---- canonical value selection (documented source priority) ------------
    @staticmethod
    def _field_candidates(entity: MatchedEntity, raw_fn: Callable[[SourceDigimon], str],
                          raw_value_fn: Callable[[SourceDigimon], str | None] | None = None
                          ) -> list[tuple]:
        """[(canonical_value, source, source_id[, raw_value]), ...]."""
        out: list[tuple] = []
        for r in entity.records:
            if not r:
                continue
            raw = raw_fn(r)
            if not raw:
                continue
            entry = (raw, r.source, r.source_id)
            if raw_value_fn is not None:
                entry = (*entry, raw_value_fn(r))
            out.append(entry)
        return out

    @staticmethod
    def _unpack_candidate(c: tuple) -> tuple[str, str, str, str | None]:
        if len(c) >= 4:
            return c[0], c[1], c[2], c[3]
        return c[0], c[1], c[2], None

    @staticmethod
    def _pick_canonical(candidates: list[tuple], default: str = "unknown"):
        """Pick the canonical value by SOURCE_PRIORITY (never input order).

        Returns ``(value, choice)``. Every source candidate (including raw
        source value and priority) is kept in traceable order; a tie between
        distinct values at the same top priority is left unresolved.
        """
        concrete = [c for c in candidates if c and c[0] and c[0] != "unknown"]
        if not concrete:
            return default, None
        parsed = []
        for c in concrete:
            v, s, sid, raw_val = CanonicalStore._unpack_candidate(c)
            parsed.append((v, s, sid, raw_val))
        ranked: dict[str, dict[str, Any]] = {}
        for v, s, sid, _raw_val in parsed:
            prio = SOURCE_PRIORITY.get(s, 0)
            if v not in ranked or prio > ranked[v]["prio"]:
                ranked[v] = {"prio": prio, "source": s, "source_id": sid}
        top_prio = max(r["prio"] for r in ranked.values())
        top_values = [v for v, r in ranked.items() if r["prio"] == top_prio]
        chosen_v = top_values[0] if len(top_values) == 1 else None
        candidates_json = []
        for v, s, sid, raw_val in parsed:
            item: dict[str, Any] = {
                "value": v, "source": s, "source_id": sid,
                "priority": SOURCE_PRIORITY.get(s, 0),
            }
            if raw_val is not None:
                item["raw"] = raw_val
            if chosen_v is not None and v == chosen_v and SOURCE_PRIORITY.get(s, 0) == top_prio:
                item["selected"] = True
            candidates_json.append(item)
        if len(top_values) > 1:
            reason = f"equal source priority {top_prio} between {sorted(top_values)}; manual review required"
            return default, {
                "value": None, "source": None, "source_id": None,
                "candidates": candidates_json, "reason": reason, "needs_review": True,
            }
        v = top_values[0]
        reason = f"source priority: {ranked[v]['source']} (priority {top_prio})"
        return v, {
            "value": v, "source": ranked[v]["source"], "source_id": ranked[v]["source_id"],
            "candidates": candidates_json, "reason": reason, "needs_review": False,
        }

    @staticmethod
    def _source_last_updated(entity: MatchedEntity) -> str | None:
        """Source-reported update time, else actual fetch time, else None.

        Source update time and fetch/retrieval time are different facts:
        prefer ``source_last_updated``/``source_updated_at``; only when no
        record carries a source timestamp fall back to a real recorded fetch
        timestamp (``fetch_date``/``retrieved_at``). Never fabricate "now"
        when timestamps are absent.
        """
        from datetime import UTC as _UTC
        from datetime import datetime as _dt

        def _parse_ts(value: object) -> _dt | None:
            text = str(value).strip()
            if not text:
                return None
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            try:
                parsed = _dt.fromisoformat(text)
            except ValueError:
                try:
                    parsed = _dt.fromisoformat(text[:10] + "T00:00:00+00:00")
                except ValueError:
                    return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=_UTC)
            return parsed.astimezone(_UTC)

        def _best(stamps: list[object]) -> str | None:
            raw = [str(x) for x in stamps if x]
            if not raw:
                return None
            parsed = [(dt, val) for val in raw if (dt := _parse_ts(val)) is not None]
            if parsed:
                # compare as timezone-aware UTC instants, preserve source text
                return max(parsed, key=lambda p: p[0])[1]
            return max(raw)

        records = [r for r in entity.records if r]
        update_stamps = [
            r.extra.get("source_last_updated") or r.extra.get("source_updated_at")
            for r in records
        ]
        best_update = _best(update_stamps)
        if best_update is not None:
            return best_update
        fetched = [
            r.extra.get("fetch_date") or r.extra.get("retrieved_at")
            for r in records
        ]
        return _best(fetched)

    # ---- digimon row ------------------------------------------------------
    def _upsert_digimon_row(self, entity: MatchedEntity) -> int:
        conn = self.conn
        slug = entity.canonical_slug
        row = conn.execute("SELECT id FROM digimon WHERE canonical_slug = ?", [slug]).fetchone()
        now = _now()

        # --- gather merged values from all records ---
        zh = _pick_name([n for r in entity.records if r for n in r.names], "zh_cn")
        en = _pick_name([n for r in entity.records if r for n in r.names], "en")
        ja = _pick_name([n for r in entity.records if r for n in r.names], "ja")
        rom = _pick_name([n for r in entity.records if r for n in r.names], "romanized")
        zh_hk = _pick_name([n for r in entity.records if r for n in r.names], "zh_hk")
        zh_tw = _pick_name([n for r in entity.records if r for n in r.names], "zh_tw")
        en_dub = _pick_name([n for r in entity.records if r for n in r.names], "en_dub")

        # canonical world-view values selected by documented source priority;
        # every candidate and its real source/source_id is kept for auditing.
        levels = self._field_candidates(
            entity, lambda r: parse_level(r.level_raw or r.level).value,
            lambda r: r.level_raw or r.level,
        )
        attrs = self._field_candidates(
            entity, lambda r: parse_attribute(r.attribute_raw or r.attribute).value,
            lambda r: r.attribute_raw or r.attribute,
        )
        level_value, level_choice = self._pick_canonical(levels)
        attr_value, attr_choice = self._pick_canonical(attrs)

        xab_state = _tri_state(r.x_antibody for r in entity.records if r)
        official_state = _tri_state(r.is_official for r in entity.records if r)
        # columns remain backward-compatible booleans (only explicit True is 1);
        # the tri-state (None=unknown / False / True) is kept in provenance.
        xab = xab_state is True
        is_official = official_state is True

        def _chosen_raw(cands: list[tuple], choice: dict | None) -> str | None:
            if not choice or choice.get("value") is None:
                return None
            for cand in cands:
                cv, cs, csid, craw = CanonicalStore._unpack_candidate(cand)
                if (cv == choice.get("value") and cs == choice.get("source")
                        and csid == choice.get("source_id")):
                    return str(craw) if craw is not None else cv
            return None

        level_raw = _chosen_raw(levels, level_choice)
        attr_raw = _chosen_raw(attrs, attr_choice)
        level_2 = next((r.extra.get("level_2") for r in entity.records if r.extra.get("level_2")), None)

        # external ids
        dapi_id = next(
            (parsed for r in entity.records if r.source == "dapi"
             and (parsed := _safe_int_id(r.source_id)) is not None),
            None,
        )
        wikimon_title = next((r.source_id for r in entity.records if r.source == "wikimon"), None)
        official_slug = next((r.source_id for r in entity.records if r.source == "official"), None)
        digimons_net_slug = next((r.source_id for r in entity.records if r.source == "digimons_net"), None)

        # image: prefer dapi transparent art, then official, then wikimon
        image = self._pick_main_image(entity.records)

        # content hash (for incremental detection)
        content_hash = self._content_hash(entity)
        source_last_updated = self._source_last_updated(entity)

        # zh name "verified" reflects the chosen status on both INSERT and
        # UPDATE (previously only INSERT set it — T2.8).
        zh_verified = int(
            bool(zh) and NameStatus(zh.status) in (
                NameStatus.OFFICIAL, NameStatus.OFFICIAL_GAME,
                NameStatus.OFFICIAL_ANIME, NameStatus.COMMUNITY,
            )
        )

        if row:
            digimon_id = row["id"]
            conn.execute(
                """UPDATE digimon SET
                    canonical_slug=?, name_zh_cn=COALESCE(?, name_zh_cn),
                    name_zh_cn_source=COALESCE(?, name_zh_cn_source),
                    name_zh_cn_status=COALESCE(?, name_zh_cn_status),
                    name_zh_cn_verified=CASE WHEN ? IS NOT NULL THEN ? ELSE name_zh_cn_verified END,
                    name_en=COALESCE(?, name_en), name_ja=COALESCE(?, name_ja),
                    name_romanized=COALESCE(?, name_romanized),
                    name_zh_hk=COALESCE(?, name_zh_hk), name_zh_tw=COALESCE(?, name_zh_tw),
                    name_en_dub=COALESCE(?, name_en_dub),
                    level=?, level_raw=?, level_2=COALESCE(?, level_2), attribute=?, attribute_raw=?,
                    x_antibody=?, is_official_reference=?, main_image=COALESCE(?, main_image),
                    thumbnail=COALESCE(?, thumbnail),
                    dapi_id=COALESCE(?, dapi_id), wikimon_title=COALESCE(?, wikimon_title),
                    official_slug=COALESCE(?, official_slug),
                    digimons_net_slug=COALESCE(?, digimons_net_slug),
                    content_hash=?, source_last_updated=?, updated_at=?,
                    is_extended=?
                WHERE id=?""",
                [
                    slug, zh.value if zh else None, zh.source if zh else None,
                    zh.status if zh else None,
                    zh.value if zh else None, zh_verified,
                    en.value if en else None, ja.value if ja else None,
                    rom.value if rom else None, zh_hk.value if zh_hk else None,
                    zh_tw.value if zh_tw else None, en_dub.value if en_dub else None,
                    level_value, level_raw, level_2, attr_value, attr_raw,
                    1 if xab else 0, 1 if is_official else 0,
                    image.main if image else None, None,  # P0-1: thumbnail must be relative/NULL, never a remote URL
                    dapi_id, wikimon_title, official_slug, digimons_net_slug,
                    content_hash, source_last_updated, now, 0 if is_official else 1,
                    digimon_id,
                ],
            )
        else:
            cur = conn.execute(
                """INSERT INTO digimon(
                    canonical_slug, name_zh_cn, name_zh_cn_source, name_zh_cn_status,
                    name_zh_cn_verified, name_zh_hk, name_zh_tw, name_en, name_en_dub,
                    name_ja, name_romanized, level, level_raw, level_2, attribute, attribute_raw,
                    x_antibody, is_official_reference, is_extended, main_image, thumbnail,
                    dapi_id, wikimon_title, official_slug, digimons_net_slug,
                    content_hash, source_last_updated, updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    slug, zh.value if zh else None, zh.source if zh else None,
                    zh.status if zh else None, zh_verified,
                    zh_hk.value if zh_hk else None, zh_tw.value if zh_tw else None,
                    en.value if en else None, en_dub.value if en_dub else None,
                    ja.value if ja else None, rom.value if rom else None,
                    level_value, level_raw, level_2, attr_value, attr_raw,
                    1 if xab else 0, 1 if is_official else 0, 0 if is_official else 1,
                    image.main if image else None, None,  # P0-1: thumbnail must be relative/NULL, never a remote URL
                    dapi_id, wikimon_title, official_slug, digimons_net_slug,
                    content_hash, source_last_updated, now,
                ],
            )
            digimon_id = cur.lastrowid

        # provenance for core fields must hash the ACTUAL persisted values
        # (UPDATE COALESCE may have kept an existing name from an earlier run).
        persisted_names = conn.execute(
            "SELECT name_zh_cn, name_en, name_ja FROM digimon WHERE id = ?", [digimon_id]
        ).fetchone()
        names_value = {
            "zh_cn": persisted_names["name_zh_cn"] if persisted_names else None,
            "en": persisted_names["name_en"] if persisted_names else None,
            "ja": persisted_names["name_ja"] if persisted_names else None,
        }
        self._prov("digimon", digimon_id, "names", entity, value=names_value)
        self._prov("digimon", digimon_id, "level", entity, value=level_value)
        self._prov("digimon", digimon_id, "attribute", entity, value=attr_value)
        self._prov("digimon", digimon_id, "is_official_reference", entity, value=official_state)
        self._prov("digimon", digimon_id, "x_antibody", entity, value=xab_state)
        if image and image.main:
            self._prov("digimon", digimon_id, "main_image", entity, value=image.main)

        # record real cross-source disagreements now that the id is known
        self._record_value_conflicts("digimon", digimon_id, "level", levels, level_choice)
        self._record_value_conflicts("digimon", digimon_id, "attribute", attrs, attr_choice)
        return digimon_id

    def _pick_main_image(self, records: list[SourceDigimon]) -> Any:
        """Pick main_image + thumbnail URLs by source priority."""
        order = {"dapi": 3, "official": 2, "wikimon": 1, "digimons_net": 0, "digidb": 0, "manual": 2}
        main = None
        thumb = None
        best = -1
        for r in records:
            rank = order.get(r.source, 0)
            if r.image_url and rank > best:
                best = rank
                main = r.image_url
        for r in records:
            if r.image_url and r.image_url != main:
                thumb = r.image_url
                break
        class _Img:
            pass
        img = _Img()
        img.main = main
        img.thumb = thumb
        return img

    def _content_hash(self, entity: MatchedEntity) -> str:
        """Hash of the full normalized payload (P1-2).

        Covers every normalized field that affects the final entity — names,
        level/attribute, types/fields/groups, skills, profiles, evolutions,
        first appearance, image URLs — not just ``extra``. A change in any of
        them changes the per-entity content hash.
        """
        from pipeline.core.models import source_digimon_to_dict

        payload = json.dumps(
            [source_digimon_to_dict(r) for r in entity.records if r],
            sort_keys=True, default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

    def _reset_derived(self, digimon_id: int) -> None:
        # digimon_relation is not reset here: it uses from/to columns and is
        # appended by the edge resolver, not by per-entity upserts.
        # digimon_image thumbnail rows are preserved across syncs: they point
        # at local derived cache files (data/images/thumbs/) that survive a
        # rebuild — only main_image rows are re-derived from source records.
        for tbl in ("digimon_alias", "digimon_type", "digimon_field", "digimon_group",
                    "digimon_skill"):
            self.conn.execute(f"DELETE FROM {tbl} WHERE digimon_id = ?", [digimon_id])
        self.conn.execute(
            "DELETE FROM digimon_image WHERE digimon_id = ? AND image_type = 'main_image'",
            [digimon_id],
        )

    # ---- field mergers -----------------------------------------------------
    def _merge_names(self, digimon_id: int, rec: SourceDigimon) -> None:
        # row's chosen primary display names (from _upsert_digimon_row)
        primary = self.conn.execute(
            "SELECT name_zh_cn, name_en, name_ja FROM digimon WHERE id = ?", [digimon_id]
        ).fetchone()
        primary_map = {"zh_cn": primary["name_zh_cn"], "en": primary["name_en"], "ja": primary["name_ja"]}
        for n in rec.names:
            if not n.value or not n.value.strip():
                continue
            # primary display names live on the digimon row; alternative names
            # (dub, regional, romanized, ko, and alternate spellings of the
            # primary languages) are indexed as searchable aliases so e.g.
            # "Omnimon" -> omegamon and dapi's "Omegamon" both resolve (§7).
            if n.language in ("zh_cn", "en", "ja"):
                chosen = primary_map.get(n.language)
                if chosen and naming.normalize_key(n.value) != naming.normalize_key(chosen):
                    self._add_alias(digimon_id, n)
                continue
            self._add_alias(digimon_id, n)

    def _add_alias(self, digimon_id: int, n: SourceName) -> None:
        alias_type = self._alias_type(n)
        self.conn.execute(
            """INSERT OR IGNORE INTO digimon_alias
               (digimon_id, alias, language, region, alias_type, source, verified)
               VALUES(?,?,?,?,?,?,?)""",
            [
                digimon_id, n.value, n.language, None, alias_type,
                n.source or "?", 0,
            ],
        )

    def _alias_type(self, n: SourceName) -> str:
        lang = n.language
        if lang == "en_dub":
            return AliasType.DUB.value
        if lang == "romanized":
            return AliasType.ROMANIZATION.value
        if lang in ("zh_hk", "zh_tw"):
            return AliasType.ALTERNATIVE_SPELLING.value
        return AliasType.OFFICIAL.value

    def _merge_types(self, digimon_id: int, rec: SourceDigimon) -> None:
        for i, t in enumerate(rec.types):
            type_id = self._ensure_type(t)
            self.conn.execute(
                "INSERT OR IGNORE INTO digimon_type(digimon_id, type_id, is_primary, source) VALUES(?,?,?,?)",
                [digimon_id, type_id, 1 if i == 0 else 0, rec.source],
            )

    def _merge_fields(self, digimon_id: int, rec: SourceDigimon) -> None:
        for f in rec.fields:
            field_id = self._ensure_field(f)
            self.conn.execute(
                "INSERT OR IGNORE INTO digimon_field(digimon_id, field_id, source) VALUES(?,?,?)",
                [digimon_id, field_id, rec.source],
            )

    def _merge_groups(self, digimon_id: int, rec: SourceDigimon) -> None:
        for g in rec.groups:
            group_id = self._ensure_group(g)
            self.conn.execute(
                "INSERT OR IGNORE INTO digimon_group(digimon_id, group_id, source) VALUES(?,?,?)",
                [digimon_id, group_id, rec.source],
            )

    def _merge_skills(self, digimon_id: int, rec: SourceDigimon) -> None:
        for i, s in enumerate(rec.skills):
            skill_id = self._ensure_skill(s)
            self.conn.execute(
                """INSERT OR IGNORE INTO digimon_skill
                   (digimon_id, skill_id, skill_type, is_signature, source, sort_order)
                   VALUES(?,?,?,?,?,?)""",
                [digimon_id, skill_id, s.skill_type or "special_move",
                 1 if s.is_signature else 0, rec.source, i],
            )

    def _merge_profiles(self, digimon_id: int, records: list[SourceDigimon]) -> None:
        """Merge profile text per language by source priority.

        A higher-priority wikitext-only profile that cleans to empty does not
        overwrite an existing/low-priority valid profile. Provenance is kept per
        language (source + actual persisted value); the shared profile_source
        columns reflect the highest-priority language actually written.
        """
        best_written: tuple[int, str, SourceDigimon] | None = None
        for lang, col in (("zh_cn", "profile_zh_cn"), ("en", "profile_en"), ("ja", "profile_ja")):
            ranked: list[tuple[int, int, str, SourceDigimon]] = []
            for idx, r in enumerate(records):
                if not r:
                    continue
                text = (r.profile.get(lang) or "").strip()
                if not text:
                    continue
                prio = SOURCE_PRIORITY.get(r.source, 0)
                ranked.append((prio, idx, text, r))
            ranked.sort(key=lambda x: (-x[0], x[1]))
            chosen: tuple[str, SourceDigimon, int] | None = None
            for prio, _idx, text, rec in ranked:
                if "{{" in text or "[[" in text:
                    self._queue_wikitext_review(digimon_id, f"profile_{lang}", text)
                    visible = strip_residual_markup(text).strip()
                else:
                    visible = text.strip()
                if visible:
                    chosen = (visible, rec, prio)
                    break
                # cleaned-empty high-priority candidate: keep looking for a
                # lower-priority or existing valid value instead of writing NULL
            if chosen is None:
                continue  # leave existing valid DB value/source untouched
            visible, rec, prio = chosen
            self.conn.execute(
                f"UPDATE digimon SET {col}=? WHERE id=?", [visible, digimon_id]
            )
            self._prov("digimon", digimon_id, f"profile_{lang}", rec, value=visible)
            if best_written is None or prio > best_written[0]:
                best_written = (prio, rec.source, rec)
        if best_written is not None:
            _prio, source, rec = best_written
            self.conn.execute(
                "UPDATE digimon SET profile_source=?, profile_source_url=? WHERE id=?",
                [source, rec.extra.get("source_url"), digimon_id],
            )

    def _cache_dir_signature(self, cache_root: Path) -> tuple | None:
        try:
            st = cache_root.stat()
        except FileNotFoundError:
            return None
        except OSError:
            raise
        return (
            getattr(st, "st_dev", None),
            getattr(st, "st_ino", None),
            st.st_mtime_ns,
            st.st_size,
        )

    def _scan_image_index(self, cache_root: Path, to_rel: Callable) -> dict[int, str]:
        index: dict[int, str] = {}
        for f in sorted(cache_root.iterdir(), key=lambda p: p.name):
            if not f.is_file():
                continue
            m = re.match(r"digi_(\d{5})_", f.name)
            if not m:
                continue
            index.setdefault(int(m.group(1)), to_rel(cache_root, f))
        return index

    def _cached_main_rel(self, cache_root: Path, digimon_id: int, to_rel: Callable) -> str | None:
        """Deterministic cache-relative main-image path for `digimon_id`, or None.

        The directory index is cached only while the directory signature is
        unchanged; if files change (or the cached path disappears), it is
        rescanned. A scan failure is never cached as an authoritative empty
        index: the next call re-verifies instead of trusting stale/partial data.
        """
        try:
            sig = self._cache_dir_signature(cache_root)
        except OSError as exc:
            logger.warning("image cache index scan failed for %s: %s (will revalidate)", cache_root, exc)
            self._image_index = None
            self._image_cache_root = cache_root
            self._image_index_sig = None
            return None
        if sig is None:
            # cache dir does not exist (or vanished): empty only for now; a
            # later call re-checks because sig will differ once created.
            if self._image_cache_root == cache_root and self._image_index_sig is not None:
                self._image_index = {}
                self._image_index_sig = None
            elif self._image_cache_root != cache_root:
                self._image_index = {}
                self._image_cache_root = cache_root
                self._image_index_sig = None
            return None
        needs_scan = (
            self._image_index is None
            or self._image_cache_root != cache_root
            or self._image_index_sig != sig
        )
        if not needs_scan and self._image_index is not None:
            rel = self._image_index.get(digimon_id)
            if rel is not None:
                if (cache_root / rel).is_file():
                    return rel
                # indexed file disappeared while directory signature stayed the
                # same: force a rescan for another valid file with this id
                needs_scan = True
        if needs_scan:
            try:
                index = self._scan_image_index(cache_root, to_rel)
            except OSError as exc:
                logger.warning(
                    "image cache index scan failed for %s: %s (will revalidate)", cache_root, exc
                )
                self._image_index = None
                self._image_cache_root = cache_root
                self._image_index_sig = None
                return None
            self._image_index = index
            self._image_cache_root = cache_root
            self._image_index_sig = sig
        if self._image_index is None:
            return None
        rel = self._image_index.get(digimon_id)
        if rel is not None and not (cache_root / rel).is_file():
            return None
        return rel

    def _merge_image(self, digimon_id: int, rec: SourceDigimon) -> None:
        if not rec.image_url:
            return
        # P0-1 contract: local_path is stored CACHE-ROOT-RELATIVE (or NULL). If a
        # local cached file for this digimon already exists, preserve the
        # 'downloaded' state across syncs (files are keyed digi_<id>_<...>).
        local = None
        status = "pending"
        from pipeline.core.images import cache_root_for, to_cache_relative

        cache_root = cache_root_for(None, conn=self.conn)
        local = self._cached_main_rel(cache_root, digimon_id, to_cache_relative)
        if local:
            status = "downloaded"
        self.conn.execute(
            """INSERT INTO digimon_image
               (digimon_id, image_type, remote_url, source_page, local_path, download_status)
               VALUES(?,?,?,?,?,?)""",
            [digimon_id, "main_image", rec.image_url, rec.image_page, local, status],
        )
        # a surviving local thumbnail (derived cache under data/images/thumbs/)
        # is preserved across syncs and keeps digimon.thumbnail populated.
        thumb = self.conn.execute(
            "SELECT local_path FROM digimon_image WHERE digimon_id=? AND image_type='thumbnail'",
            [digimon_id],
        ).fetchone()
        if thumb and thumb["local_path"]:
            self.conn.execute(
                "UPDATE digimon SET thumbnail=? WHERE id=?",
                [thumb["local_path"], digimon_id],
            )

    def _merge_first_appearance(self, digimon_id: int, records: list[SourceDigimon]) -> None:
        """Pick first-appearance fields from the highest-priority source."""
        best_prio = -1
        best: SourceDigimon | None = None
        for r in records:
            if not (r.first_appearance_title or r.first_appearance_date):
                continue
            prio = SOURCE_PRIORITY.get(r.source, 0)
            if prio > best_prio:
                best = r
                best_prio = prio
        if best is None:
            return
        if best.first_appearance_title:
            self.conn.execute(
                "UPDATE digimon SET first_appearance_title = COALESCE(?, first_appearance_title), "
                "first_appearance_medium = COALESCE(?, first_appearance_medium) WHERE id = ?",
                [best.first_appearance_title, best.first_appearance_medium, digimon_id],
            )
            self._prov("digimon", digimon_id, "first_appearance_title", best,
                       value=best.first_appearance_title)
        if best.first_appearance_date:
            self.conn.execute(
                "UPDATE digimon SET first_appearance_date = COALESCE(?, first_appearance_date) WHERE id = ?",
                [best.first_appearance_date, digimon_id],
            )
            self._prov("digimon", digimon_id, "first_appearance_date", best,
                       value=best.first_appearance_date)

    def _merge_name_origin(self, digimon_id: int, records: list[SourceDigimon]) -> None:
        """Pick name origin from the highest-priority source that provides one."""
        best_prio = -1
        best: SourceDigimon | None = None
        for r in records:
            if not r.name_origin:
                continue
            prio = SOURCE_PRIORITY.get(r.source, 0)
            if prio > best_prio:
                best = r
                best_prio = prio
        if best and best.name_origin:
            text = best.name_origin
            # P1-2: strip residual wikitext for the visible value; keep the
            # original in the review queue so nothing is silently deleted.
            if "{{" in text or "[[" in text:
                visible = strip_residual_markup(text)
                self.conn.execute(
                    "UPDATE digimon SET name_origin = COALESCE(?, name_origin) WHERE id = ?",
                    [visible or None, digimon_id],
                )
                self._queue_wikitext_review(digimon_id, "name_origin", text)
            else:
                self.conn.execute(
                    "UPDATE digimon SET name_origin = COALESCE(?, name_origin) WHERE id = ?",
                    [text, digimon_id],
                )
            self._prov("digimon", digimon_id, "name_origin", best, value=text)

    def _queue_wikitext_review(self, digimon_id: int, field: str, text: str) -> None:
        """Flag a user-visible field that still carries unresolved wikitext."""
        slug_row = self.conn.execute(
            "SELECT canonical_slug FROM digimon WHERE id=?", [digimon_id]
        ).fetchone()
        self.queue_review(
            "digimon", digimon_id,
            f"{field} contains unresolved wikitext (P1-2)",
            {"canonical_slug": slug_row["canonical_slug"] if slug_row else None,
             "field": field, "value": text[:300]},
        )

    # ---- evolution edges ---------------------------------------------------
    def add_edge(self, from_id: int, to_id: int, evolution_type: str = "normal",
                 condition: str | None = None, source: str | None = None,
                 is_primary_line: bool = False, confidence: str = "high") -> None:
        self.conn.execute(
            """INSERT OR IGNORE INTO evolution_edge
               (from_digimon_id, to_digimon_id, evolution_type, condition, source,
                confidence, is_primary_line)
               VALUES(?,?,?,?,?,?,?)""",
            [from_id, to_id, evolution_type, condition, source, confidence,
             1 if is_primary_line else 0],
        )

    def add_relation(self, from_id: int, to_id: int, relation_type: str,
                     source: str | None = None, note: str | None = None) -> None:
        self.conn.execute(
            """INSERT OR IGNORE INTO digimon_relation
               (from_digimon_id, to_digimon_id, relation_type, source, note)
               VALUES(?,?,?,?,?)""",
            [from_id, to_id, relation_type, source, note],
        )

    # ---- provenance / conflicts --------------------------------------------
    def _prov(self, entity_type: str, entity_id: int, field: str,
              rec: SourceDigimon | MatchedEntity, *, value: Any = None,
              source_url: str | None = None) -> None:
        if isinstance(rec, SourceDigimon):
            source = rec.source
            url = source_url or rec.extra.get("source_url")
        else:
            source = ",".join(sorted({r.source for r in rec.records if r}))
            url = None
        # value_hash is the hash of the *normalized field value* itself, so a
        # change in the value (not just the source metadata) is detectable.
        value_hash = (
            hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode("utf-8")).hexdigest()[:16]
            if value is not None else None
        )
        self.conn.execute(
            """INSERT INTO provenance
               (entity_type, entity_id, field, source, source_url, retrieved_at, confidence, value_hash, run_id)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(entity_type, entity_id, field, source) DO UPDATE SET
                   source_url  = COALESCE(excluded.source_url, provenance.source_url),
                   retrieved_at = excluded.retrieved_at,
                   confidence  = excluded.confidence,
                   value_hash  = excluded.value_hash,
                   run_id      = excluded.run_id""",
            [entity_type, entity_id, field, source, url, _now(), "high", value_hash, self.run_id],
        )

    def _record_value_conflicts(self, entity_type: str, entity_id: int, field: str,
                                candidates: list[tuple[str, str, str]], choice: dict | None) -> None:
        """Record a real cross-source disagreement, keeping every candidate.

        ``candidates`` is [(canonical_value, source, source_id)]. "unknown"
        placeholders are not disagreements. The chosen value/source comes from
        the documented SOURCE_PRIORITY selection (never "first input source").
        A tie that cannot be safely resolved is flagged review_status='review'
        and also queued for manual review.
        """
        distinct: dict[str, dict[str, Any]] = {}
        full_candidates: list[dict[str, Any]] = []
        chosen_value = choice["value"] if choice else None
        for c in candidates:
            v, s, sid, raw_val = self._unpack_candidate(c)
            if v is None or v == "unknown":
                continue
            prio = SOURCE_PRIORITY.get(s, 0)
            if v not in distinct or prio > distinct[v]["prio"]:
                distinct[v] = {"source": s, "source_id": sid, "prio": prio}
            entry: dict[str, Any] = {
                "value": v, "source": s, "source_id": sid, "priority": prio,
            }
            if raw_val is not None:
                entry["raw"] = raw_val
            if chosen_value is not None and v == chosen_value:
                entry["selected"] = True
            full_candidates.append(entry)
        if len(distinct) < 2:
            return
        items = list(distinct.items())  # [(value, {source, source_id, prio})]
        (va, ca), (vb, cb) = items[0], items[1]
        resolution = choice["reason"] if choice else "unresolved"
        review_status = "review" if (choice is None or choice.get("needs_review")) else "auto"
        candidates_json = full_candidates
        self.conn.execute(
            """INSERT OR IGNORE INTO data_conflict
               (entity_type, entity_id, field, source_a, source_id_a, value_a,
                source_b, source_id_b, value_b, chosen_value, chosen_source,
                candidates, review_status, resolution)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                entity_type, entity_id, field,
                ca["source"], ca["source_id"], va,
                cb["source"], cb["source_id"], vb,
                chosen_value,
                choice["source"] if choice else None,
                json.dumps(candidates_json, ensure_ascii=False),
                review_status, resolution,
            ],
        )
        if review_status == "review":
            self.queue_review(
                entity_type, entity_id,
                f"{field} conflict cannot be resolved by source priority",
                {"field": field, "candidates": candidates_json,
                 "reason": resolution},
            )

    def queue_review(self, entity_type: str, entity_id: int | None, reason: str, detail: Any) -> None:
        # P1 fingerprint: a stable key over (entity_type, entity_id, reason,
        # canonical detail) so the same problem re-queued on a rebuild does not
        # duplicate, and a resolved/wontfix decision suppresses regeneration.
        # The partial unique index on fingerprint enforces this in the DB.
        fingerprint = review_fingerprint(entity_type, entity_id, reason, detail)
        # NOTE: the fingerprint index is partial (WHERE fingerprint IS NOT
        # NULL), so SQLite cannot use the ``ON CONFLICT(fingerprint)`` arbiter
        # (it requires an index whose predicate the statement can prove, and
        # it must match the index exactly). INSERT OR IGNORE gives the same
        # no-duplicate semantics for this insert-only path.
        self.conn.execute(
            """INSERT INTO manual_review_queue(entity_type, entity_id, reason, detail, run_id, fingerprint)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(fingerprint) WHERE fingerprint IS NOT NULL DO NOTHING""",
            [entity_type, entity_id, reason,
             json.dumps(detail, ensure_ascii=False, default=str),
             self.run_id, fingerprint],
        )

    # ---- finalize -----------------------------------------------------------
    def rebuild_fts(self) -> None:
        conn = self.conn
        has_main = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='digimon_fts'"
        ).fetchone() is not None
        has_trg = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='digimon_fts_trg'"
        ).fetchone() is not None
        if not has_main and not has_trg:
            return  # legacy/pre-FTS schema: nothing to rebuild
        rows = conn.execute(
            """SELECT d.id, d.canonical_slug, d.name_zh_cn, d.name_en, d.name_ja,
                      d.name_romanized, d.name_en_dub,
                      (SELECT GROUP_CONCAT(alias, ' ') FROM digimon_alias a WHERE a.digimon_id = d.id) AS aliases
               FROM digimon d"""
        ).fetchall()
        payload = [
            (r["id"], r["canonical_slug"] or "", r["name_zh_cn"] or "", r["name_en"] or "",
             r["name_ja"] or "", r["name_romanized"] or "", r["name_en_dub"] or "",
             r["aliases"] or "")
            for r in rows
        ]
        conn.execute("SAVEPOINT rebuild_fts")
        try:
            for table, exists in (("digimon_fts", has_main), ("digimon_fts_trg", has_trg)):
                if not exists:
                    continue
                # contentless FTS5 tables don't allow DELETE — use delete-all
                conn.execute(
                    f"INSERT INTO {table}({table}, rowid, canonical_slug, name_zh_cn, name_en, "
                    "name_ja, name_romanized, name_en_dub, aliases) "
                    "VALUES('delete-all', 0, '', '', '', '', '', '', '')"
                )
                conn.executemany(
                    f"INSERT INTO {table}(rowid, canonical_slug, name_zh_cn, name_en, name_ja, "
                    "name_romanized, name_en_dub, aliases) VALUES(?,?,?,?,?,?,?,?)",
                    payload,
                )
            conn.execute("RELEASE SAVEPOINT rebuild_fts")
        except BaseException:
            try:
                conn.execute("ROLLBACK TO SAVEPOINT rebuild_fts")
                conn.execute("RELEASE SAVEPOINT rebuild_fts")
            except sqlite3.Error:
                pass
            raise

    def write_snapshot(self, notes: str | None = None) -> dict[str, int]:
        counts = self.conn.execute(
            """SELECT
                (SELECT COUNT(*) FROM digimon) AS total,
                (SELECT COUNT(*) FROM digimon WHERE is_official_reference = 1) AS official,
                (SELECT COUNT(*) FROM digimon WHERE is_extended = 1 AND is_official_reference = 0) AS extended"""
        ).fetchone()
        self.conn.execute(
            """INSERT INTO snapshot(snapshot_date, official_count, extended_count, total_count, notes)
               VALUES(?,?,?,?,?)""",
            [_now()[:10], counts["official"], counts["extended"], counts["total"], notes],
        )
        self.conn.commit()
        return {"total": counts["total"], "official": counts["official"], "extended": counts["extended"]}

    def commit(self) -> None:
        self.conn.commit()
