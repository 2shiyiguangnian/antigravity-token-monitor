#!/usr/bin/env python3
"""
Pure-stdlib, read-only SQLite & Protobuf wire parser for Antigravity local
conversation databases.

Privacy & Safety guarantees:
- Zero network requests.
- Zero access to credentials, OAuth tokens, config.json, or cloud APIs.
- Strict read-only SQLite access (`mode=ro` + `PRAGMA query_only = ON`) with
  automatic temporary-copy fallback if a WAL lock occurs, ensuring zero lock
  contention with a running Antigravity instance.
- Never reads or returns conversation message bodies.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

T = TypeVar("T")

PRICING_FILE = Path(__file__).resolve().parent / "pricing.json"

DEFAULT_PRICING: Dict[str, Any] = {
    "usd_to_cny": 7.2,
    "default": {
        "input": 1.25,
        "output": 10.0,
        "cache_read": 0.125,
        "cache_write": 1.56,
    },
    "rules": [],
}


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CallEvent:
    timestamp: int  # Unix epoch seconds (request start)
    model: str
    model_slug: str
    input_tokens: int
    output_tokens: int
    thinking_tokens: int
    text_output_tokens: int
    cache_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    ttft_sec: Optional[float]  # Time to first token (seconds)
    gen_sec: Optional[float]  # Streaming generation duration (seconds)
    total_sec: Optional[float]  # Total request latency (seconds)
    ctx_used: Optional[int]  # Context tokens used
    ctx_limit: Optional[int]  # Model context window limit

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_tokens

    @property
    def speed_tps(self) -> Optional[float]:
        """
        Effective output speed (tokens/sec).
        Uses streaming duration when >= 0.2s to avoid single-chunk burst spikes;
        falls back to total duration for ultra-short buffered responses.
        """
        if self.output_tokens <= 0:
            return None
        if self.gen_sec is not None and self.gen_sec >= 0.2:
            return round(self.output_tokens / self.gen_sec, 1)
        if self.total_sec is not None and self.total_sec > 0.05:
            return round(self.output_tokens / self.total_sec, 1)
        if self.gen_sec is not None and self.gen_sec > 0.01:
            return round(self.output_tokens / self.gen_sec, 1)
        return None


@dataclass
class ParsedConversation:
    conv_id: str
    created_ts: int
    last_ts: int
    calls: List[CallEvent] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Local Offline Pricing Estimator (Zero Network)
# ---------------------------------------------------------------------------


class LocalPricingTable:
    """Loads local pricing.json (with mtime cache) for offline cost estimation."""

    def __init__(self, path: Path = PRICING_FILE) -> None:
        self._path = path
        self._mtime_ns: int = -1
        self._config: Dict[str, Any] = DEFAULT_PRICING

    def _reload_if_needed(self) -> Dict[str, Any]:
        try:
            st = self._path.stat()
            if st.st_mtime_ns != self._mtime_ns:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._config = data
                self._mtime_ns = st.st_mtime_ns
        except Exception:
            pass
        return self._config

    @property
    def usd_to_cny(self) -> float:
        cfg = self._reload_if_needed()
        try:
            val = float(cfg.get("usd_to_cny", 7.2))
            return val if val > 0 else 7.2
        except (TypeError, ValueError):
            return 7.2

    def lookup_rates(self, model_name: str, model_slug: str = "") -> Dict[str, float]:
        cfg = self._reload_if_needed()
        haystack = f"{model_slug} {model_name}".lower()
        for rule in cfg.get("rules", []):
            if not isinstance(rule, dict):
                continue
            keywords = rule.get("match", [])
            if any(isinstance(k, str) and k.lower() in haystack for k in keywords):
                return self._normalize_rates(rule, cfg.get("default", DEFAULT_PRICING["default"]))
        return self._normalize_rates(cfg.get("default", {}), DEFAULT_PRICING["default"])

    @staticmethod
    def _normalize_rates(src: Dict[str, Any], fallback: Dict[str, Any]) -> Dict[str, float]:
        out: Dict[str, float] = {}
        for k in ("input", "output", "cache_read", "cache_write"):
            try:
                out[k] = float(src.get(k, fallback.get(k, 0.0)))
            except (TypeError, ValueError):
                out[k] = float(fallback.get(k, 0.0))
        return out

    def estimate_call_usd(self, ev: CallEvent) -> Tuple[float, float]:
        """Return (estimated_cost_usd, cache_savings_usd) for a single call."""
        r = self.lookup_rates(ev.model, ev.model_slug)
        cost = (
            ev.input_tokens * r["input"]
            + ev.output_tokens * r["output"]
            + ev.cache_read_tokens * r["cache_read"]
            + ev.cache_creation_tokens * r["cache_write"]
        ) / 1_000_000.0
        savings = max(0.0, ev.cache_read_tokens * (r["input"] - r["cache_read"]) / 1_000_000.0)
        return cost, savings


# ---------------------------------------------------------------------------
# Zero-dependency Protobuf Wire Decoder
# ---------------------------------------------------------------------------


def _decode_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def decode_pb_fields(buf: bytes) -> Dict[int, List[Tuple[int, Any]]]:
    """Decode raw protobuf wire bytes into {field_number: [(wire_type, value), ...]}."""
    fields: Dict[int, List[Tuple[int, Any]]] = defaultdict(list)
    pos = 0
    n = len(buf)
    while pos < n:
        try:
            tag, pos = _decode_varint(buf, pos)
        except ValueError:
            break
        field_num = tag >> 3
        wire_type = tag & 0x7
        if field_num == 0:
            break
        if wire_type == 0:  # varint
            try:
                val, pos = _decode_varint(buf, pos)
            except ValueError:
                break
            fields[field_num].append((0, val))
        elif wire_type == 1:  # 64-bit
            if pos + 8 > n:
                break
            val = int.from_bytes(buf[pos : pos + 8], "little")
            pos += 8
            fields[field_num].append((1, val))
        elif wire_type == 2:  # length-delimited
            try:
                length, pos = _decode_varint(buf, pos)
            except ValueError:
                break
            if length < 0 or pos + length > n:
                break
            val = buf[pos : pos + length]
            pos += length
            fields[field_num].append((2, val))
        elif wire_type == 5:  # 32-bit
            if pos + 4 > n:
                break
            val = int.from_bytes(buf[pos : pos + 4], "little")
            pos += 4
            fields[field_num].append((5, val))
        else:
            break
    return fields


def _first_varint(fields: Dict[int, List[Tuple[int, Any]]], num: int, default: int = 0) -> int:
    entries = fields.get(num)
    if not entries:
        return default
    for wtype, val in entries:
        if wtype == 0:
            return int(val)
    return default


def _first_bytes(fields: Dict[int, List[Tuple[int, Any]]], num: int) -> Optional[bytes]:
    entries = fields.get(num)
    if not entries:
        return None
    for wtype, val in entries:
        if wtype == 2:
            return val
    return None


def _first_str(fields: Dict[int, List[Tuple[int, Any]]], num: int, default: str = "") -> str:
    raw = _first_bytes(fields, num)
    if raw is None:
        return default
    return raw.decode("utf-8", errors="replace").strip()


def _parse_timestamp_float(buf: Optional[bytes]) -> float:
    if not buf:
        return 0.0
    ts_fields = decode_pb_fields(buf)
    sec = _first_varint(ts_fields, 1, 0)
    nanos = _first_varint(ts_fields, 2, 0)
    if 946684800 <= sec <= 7258118400:
        return sec + (nanos / 1_000_000_000.0 if 0 <= nanos < 1_000_000_000 else 0.0)
    return 0.0


def _parse_timestamp_seconds(buf: Optional[bytes]) -> int:
    return int(_parse_timestamp_float(buf))


def _parse_duration_seconds(buf: Optional[bytes]) -> Optional[float]:
    if not buf:
        return None
    d = decode_pb_fields(buf)
    sec = _first_varint(d, 1, 0)
    nanos = _first_varint(d, 2, 0)
    if sec > 7200 or nanos >= 1_000_000_000:
        return None
    total = sec + nanos / 1_000_000_000.0
    return total if total > 0.0 else None


def _parse_model_usage(buf: bytes) -> Dict[str, Any]:
    u = decode_pb_fields(buf)
    enum_id = _first_varint(u, 1, 0)
    input_tokens = _first_varint(u, 2, 0)
    output_tokens = _first_varint(u, 3, 0)
    cache_creation = _first_varint(u, 4, 0)
    cache_read = _first_varint(u, 5, 0)
    resp_id = _first_str(u, 7, "")
    thinking_tokens = _first_varint(u, 9, 0)
    text_output_tokens = _first_varint(u, 10, 0)
    if text_output_tokens == 0 and output_tokens > 0 and thinking_tokens <= output_tokens:
        text_output_tokens = output_tokens - thinking_tokens
    return {
        "enum_id": enum_id,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "text_output_tokens": text_output_tokens,
        "cache_creation_tokens": cache_creation,
        "cache_read_tokens": cache_read,
        "cache_tokens": cache_read + cache_creation,
        "resp_id": resp_id,
    }


# ---------------------------------------------------------------------------
# Cross-platform Data Directory Discovery
# ---------------------------------------------------------------------------


def resolve_app_data_dir() -> Path:
    """Locate the active Antigravity data directory across Windows/macOS/Linux."""
    explicit = os.environ.get("ANTIGRAVITY_DATA_DIR", "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if p.exists():
            return p

    sidecar_app_data = os.environ.get("ANTIGRAVITY_SIDECAR_APP_DATA_DIR", "").strip()
    if sidecar_app_data:
        p = Path(sidecar_app_data)
        if p.exists():
            return p

    exec_data = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if exec_data:
        cur = Path(exec_data)
        for parent in [cur, *cur.parents]:
            if parent.name == "sidecar_data" and parent.parent.exists():
                return parent.parent

    return Path.home() / ".gemini" / "antigravity"


# ---------------------------------------------------------------------------
# Read-only Non-Locking SQLite Access
# ---------------------------------------------------------------------------


def _stat_signature(db_path: Path) -> Tuple[int, int, int, int]:
    """Return (mtime_ns, size, wal_mtime_ns, wal_size) for cache invalidation."""
    st = db_path.stat()
    wal = Path(f"{db_path}-wal")
    if wal.exists():
        try:
            wst = wal.stat()
            return (st.st_mtime_ns, st.st_size, wst.st_mtime_ns, wst.st_size)
        except OSError:
            pass
    return (st.st_mtime_ns, st.st_size, 0, 0)


def _connect_ro(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=0.5, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA busy_timeout = 500;")
    return conn


def with_readonly_db(db_path: Path, reader: Callable[[sqlite3.Connection], T]) -> T:
    """
    Execute `reader(conn)` strictly read-only.
    Falls back to a short-lived temporary read-only snapshot copy if SQLite
    reports a lock or WAL access conflict.
    """
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = _connect_ro(db_path)
        return reader(conn)
    except sqlite3.OperationalError:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            conn = None

        with tempfile.TemporaryDirectory(prefix="ag_tok_ro_") as tmp_dir:
            dst = Path(tmp_dir) / db_path.name
            shutil.copy2(db_path, dst)
            for suffix in ("-wal", "-shm"):
                side = Path(f"{db_path}{suffix}")
                if side.exists():
                    try:
                        shutil.copy2(side, Path(f"{dst}{suffix}"))
                    except OSError:
                        pass
            tmp_conn = _connect_ro(dst)
            try:
                return reader(tmp_conn)
            finally:
                tmp_conn.close()
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Database Readers
# ---------------------------------------------------------------------------


def _read_titles_from_summaries(conn: sqlite3.Connection) -> Dict[str, Tuple[str, int]]:
    """
    Read only metadata rows (`chunk_index = -1`) from conversation_summaries.db.
    Never queries `user_body` or `agent_body`.
    """
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
    }
    if "conversations_fts" not in tables:
        return {}

    result: Dict[str, Tuple[str, int]] = {}
    rows = conn.execute(
        "SELECT conversation_id, title, last_modified_time "
        "FROM conversations_fts WHERE chunk_index = -1"
    ).fetchall()
    for conv_id, title, last_mod_ns in rows:
        if not conv_id:
            continue
        clean_title = (title or "").strip()
        mod_sec = int(last_mod_ns // 1_000_000_000) if isinstance(last_mod_ns, int) and last_mod_ns > 0 else 0
        result[str(conv_id)] = (clean_title, mod_sec)
    return result


def _parse_conversation_conn(
    conn: sqlite3.Connection,
    fallback_id: str,
    fallback_mtime: int,
) -> ParsedConversation:
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }

    conv_id = fallback_id
    if "trajectory_meta" in tables:
        row = conn.execute("SELECT cascade_id FROM trajectory_meta LIMIT 1").fetchone()
        if row and row[0]:
            conv_id = str(row[0])

    created_ts = 0
    if "trajectory_metadata_blob" in tables:
        row = conn.execute(
            "SELECT data FROM trajectory_metadata_blob WHERE id = 'main' LIMIT 1"
        ).fetchone()
        if not row:
            row = conn.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        if row and row[0]:
            tmb = decode_pb_fields(bytes(row[0]))
            created_ts = _parse_timestamp_seconds(_first_bytes(tmb, 2))

    resp_meta_map: Dict[str, Tuple[str, str, Optional[float], Optional[float], Optional[int], Optional[int]]] = {}
    enum_model_map: Dict[int, Tuple[str, str]] = {}
    gm_fallback_records: List[Dict[str, Any]] = []

    if "gen_metadata" in tables:
        for (gblob,) in conn.execute("SELECT data FROM gen_metadata ORDER BY idx").fetchall():
            if not gblob:
                continue
            gd = decode_pb_fields(bytes(gblob))
            cm_bytes = _first_bytes(gd, 1)
            if not cm_bytes:
                continue
            cm = decode_pb_fields(cm_bytes)
            enum_id = _first_varint(cm, 3, 0)
            slug = _first_str(cm, 19, "")
            display_name = _first_str(cm, 21, "")
            model_label = display_name or slug or (f"Model #{enum_id}" if enum_id else "未知模型")

            ttft_sec = _parse_duration_seconds(_first_bytes(cm, 11))
            gen_sec = _parse_duration_seconds(_first_bytes(cm, 12))

            ctx_used: Optional[int] = None
            ctx_limit: Optional[int] = None
            c9_bytes = _first_bytes(cm, 9)
            if c9_bytes:
                c9 = decode_pb_fields(c9_bytes)
                c10_bytes = _first_bytes(c9, 10)
                if c10_bytes:
                    c10 = decode_pb_fields(c10_bytes)
                    u_val = _first_varint(c10, 1, 0)
                    l_val = _first_varint(c10, 4, 0)
                    if u_val > 0:
                        ctx_used = u_val
                    if l_val > 0:
                        ctx_limit = l_val

            kv: Dict[str, str] = {}
            for wtype, entry in cm.get(20, []):
                if wtype == 2:
                    em = decode_pb_fields(entry)
                    k = _first_str(em, 1, "")
                    v = _first_str(em, 2, "")
                    if k:
                        kv[k] = v

            if enum_id and (display_name or slug):
                enum_model_map[enum_id] = (model_label, slug)

            usage_bytes = _first_bytes(cm, 4)
            if usage_bytes:
                usage = _parse_model_usage(usage_bytes)
                rid = usage["resp_id"]
                if rid:
                    resp_meta_map[rid] = (model_label, slug, ttft_sec, gen_sec, ctx_used, ctx_limit)
                if usage["input_tokens"] + usage["output_tokens"] + usage["cache_tokens"] > 0:
                    last_step_idx = -1
                    if "last_step_index" in kv:
                        try:
                            last_step_idx = int(kv["last_step_index"])
                        except ValueError:
                            last_step_idx = -1
                    gm_fallback_records.append(
                        {
                            "rid": rid,
                            "last_step_idx": last_step_idx,
                            "model": model_label,
                            "slug": slug,
                            "usage": usage,
                            "ttft_sec": ttft_sec,
                            "gen_sec": gen_sec,
                            "ctx_used": ctx_used,
                            "ctx_limit": ctx_limit,
                        }
                    )

    calls: List[CallEvent] = []
    seen_resp_ids = set()
    step_ts_by_idx: Dict[int, int] = {}
    max_ts = created_ts

    if "steps" in tables:
        for idx, mblob in conn.execute("SELECT idx, metadata FROM steps ORDER BY idx").fetchall():
            if not mblob:
                continue
            md = decode_pb_fields(bytes(mblob))
            t_start = _parse_timestamp_float(_first_bytes(md, 1))
            t_first = _parse_timestamp_float(_first_bytes(md, 6))
            t_end = _parse_timestamp_float(_first_bytes(md, 7)) or _parse_timestamp_float(_first_bytes(md, 8))

            ts = int(t_start or t_end)
            if ts > 0:
                step_ts_by_idx[idx] = ts
                if ts > max_ts:
                    max_ts = ts

            usage_bytes = _first_bytes(md, 9)
            if not usage_bytes:
                continue
            usage = _parse_model_usage(usage_bytes)
            if usage["input_tokens"] + usage["output_tokens"] + usage["cache_tokens"] <= 0:
                continue

            rid = usage["resp_id"]
            if rid:
                seen_resp_ids.add(rid)

            enum_id = usage["enum_id"] or _first_varint(md, 11, 0)
            gm_info = resp_meta_map.get(rid)
            if gm_info:
                model_name, model_slug, ttft_sec, gen_sec, ctx_used, ctx_limit = gm_info
            else:
                enum_info = enum_model_map.get(enum_id)
                model_name = enum_info[0] if enum_info else (f"Model #{enum_id}" if enum_id else "未知模型")
                model_slug = enum_info[1] if enum_info else ""
                ttft_sec = None
                gen_sec = None
                ctx_used = None
                ctx_limit = None

            if ttft_sec is None and t_start > 0 and t_first > t_start and (t_first - t_start) < 7200:
                ttft_sec = t_first - t_start
            if gen_sec is None and t_first > 0 and t_end > t_first and (t_end - t_first) < 7200:
                gen_sec = t_end - t_first

            total_sec: Optional[float] = None
            if ttft_sec is not None and gen_sec is not None:
                total_sec = ttft_sec + gen_sec
            elif t_start > 0 and t_end > t_start and (t_end - t_start) < 7200:
                total_sec = t_end - t_start
            elif gen_sec is not None:
                total_sec = gen_sec
            elif ttft_sec is not None:
                total_sec = ttft_sec

            event_ts = ts or created_ts or fallback_mtime
            calls.append(
                CallEvent(
                    timestamp=event_ts,
                    model=model_name,
                    model_slug=model_slug,
                    input_tokens=usage["input_tokens"],
                    output_tokens=usage["output_tokens"],
                    thinking_tokens=usage["thinking_tokens"],
                    text_output_tokens=usage["text_output_tokens"],
                    cache_tokens=usage["cache_tokens"],
                    cache_read_tokens=usage["cache_read_tokens"],
                    cache_creation_tokens=usage["cache_creation_tokens"],
                    ttft_sec=round(ttft_sec, 3) if ttft_sec is not None else None,
                    gen_sec=round(gen_sec, 3) if gen_sec is not None else None,
                    total_sec=round(total_sec, 3) if total_sec is not None else None,
                    ctx_used=ctx_used,
                    ctx_limit=ctx_limit,
                )
            )

    for rec in gm_fallback_records:
        rid = rec["rid"]
        if rid and rid in seen_resp_ids:
            continue
        if rid:
            seen_resp_ids.add(rid)
        usage = rec["usage"]
        ttft_sec = rec["ttft_sec"]
        gen_sec = rec["gen_sec"]
        total_sec = (
            (ttft_sec + gen_sec)
            if (ttft_sec is not None and gen_sec is not None)
            else (gen_sec or ttft_sec)
        )
        event_ts = step_ts_by_idx.get(rec["last_step_idx"]) or max_ts or created_ts or fallback_mtime
        if event_ts > max_ts:
            max_ts = event_ts
        calls.append(
            CallEvent(
                timestamp=event_ts,
                model=rec["model"],
                model_slug=rec["slug"],
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
                thinking_tokens=usage["thinking_tokens"],
                text_output_tokens=usage["text_output_tokens"],
                cache_tokens=usage["cache_tokens"],
                cache_read_tokens=usage["cache_read_tokens"],
                cache_creation_tokens=usage["cache_creation_tokens"],
                ttft_sec=round(ttft_sec, 3) if ttft_sec is not None else None,
                gen_sec=round(gen_sec, 3) if gen_sec is not None else None,
                total_sec=round(total_sec, 3) if total_sec is not None else None,
                ctx_used=rec["ctx_used"],
                ctx_limit=rec["ctx_limit"],
            )
        )

    last_ts = max(max_ts, created_ts, fallback_mtime)
    return ParsedConversation(
        conv_id=conv_id,
        created_ts=created_ts or fallback_mtime,
        last_ts=last_ts,
        calls=calls,
    )


# ---------------------------------------------------------------------------
# Cached Store & Aggregator
# ---------------------------------------------------------------------------


def _range_cutoff(range_key: str, now: datetime) -> int:
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if range_key == "today":
        return int(today_start.timestamp())
    if range_key == "7d":
        return int((today_start - timedelta(days=6)).timestamp())
    return 0


def _pct(part: int, whole: int) -> float:
    if whole <= 0:
        return 0.0
    return round((part / whole) * 100.0, 1)


class TokenMonitorStore:
    """Thread-safe, mtime-cached local token analytics store."""

    def __init__(self, app_data_dir: Optional[Path] = None) -> None:
        self._explicit_dir = app_data_dir
        self._lock = threading.Lock()
        self._conv_cache: Dict[str, Tuple[Tuple[int, int, int, int], ParsedConversation]] = {}
        self._titles_sig: Optional[Tuple[int, int, int, int]] = None
        self._titles_map: Dict[str, Tuple[str, int]] = {}
        self._pricing = LocalPricingTable()

    def app_data_dir(self) -> Path:
        return self._explicit_dir if self._explicit_dir is not None else resolve_app_data_dir()

    def _load_titles(self, app_dir: Path) -> Dict[str, Tuple[str, int]]:
        sum_db = app_dir / "conversation_summaries.db"
        if not sum_db.exists():
            self._titles_sig = None
            self._titles_map = {}
            return self._titles_map
        try:
            sig = _stat_signature(sum_db)
        except OSError:
            return self._titles_map
        if sig == self._titles_sig:
            return self._titles_map
        try:
            self._titles_map = with_readonly_db(sum_db, _read_titles_from_summaries)
            self._titles_sig = sig
        except Exception:
            pass
        return self._titles_map

    def _load_conversations(self, app_dir: Path) -> Tuple[List[ParsedConversation], int]:
        conv_dir = app_dir / "conversations"
        if not conv_dir.exists() or not conv_dir.is_dir():
            self._conv_cache.clear()
            return [], 0

        try:
            db_files = [
                p for p in conv_dir.iterdir()
                if p.is_file() and p.suffix == ".db"
            ]
        except OSError:
            return list(v[1] for v in self._conv_cache.values()), 0

        active_keys = set()
        results: List[ParsedConversation] = []
        skipped_errors = 0

        for db_path in db_files:
            key = str(db_path)
            active_keys.add(key)
            try:
                sig = _stat_signature(db_path)
            except OSError:
                skipped_errors += 1
                continue

            cached = self._conv_cache.get(key)
            if cached is not None and cached[0] == sig:
                results.append(cached[1])
                continue

            if sig[1] == 0:
                continue

            fallback_mtime = int(sig[0] // 1_000_000_000)
            try:
                parsed = with_readonly_db(
                    db_path,
                    lambda conn, fid=db_path.stem, fm=fallback_mtime: _parse_conversation_conn(
                        conn, fid, fm
                    ),
                )
                self._conv_cache[key] = (sig, parsed)
                results.append(parsed)
            except Exception:
                skipped_errors += 1
                if cached is not None:
                    results.append(cached[1])

        for stale in list(self._conv_cache.keys()):
            if stale not in active_keys:
                del self._conv_cache[stale]

        return results, skipped_errors

    def _snapshot(self) -> Tuple[Dict[str, Tuple[str, int]], List[ParsedConversation], int]:
        with self._lock:
            app_dir = self.app_data_dir()
            titles = self._load_titles(app_dir)
            conversations, skipped_errors = self._load_conversations(app_dir)
            return dict(titles), list(conversations), skipped_errors

    def get_stats(self, range_key: str = "today", sort_by: str = "tokens") -> Dict[str, Any]:
        if range_key not in ("today", "7d", "all"):
            range_key = "today"
        if sort_by not in ("tokens", "time", "cost"):
            sort_by = "tokens"

        now = datetime.now().astimezone()
        cutoff_ts = _range_cutoff(range_key, now)
        titles, conversations, skipped_errors = self._snapshot()

        total_in = 0
        total_out = 0
        total_think = 0
        total_text_out = 0
        total_cache = 0
        total_calls = 0
        total_cost_usd = 0.0
        total_savings_usd = 0.0

        sum_ttft = 0.0
        cnt_ttft = 0
        sum_total_dur = 0.0
        cnt_total_dur = 0
        speed_out_tokens = 0
        speed_gen_sec = 0.0

        model_buckets: Dict[str, Dict[str, Any]] = {}
        conv_items: List[Dict[str, Any]] = []

        for conv in conversations:
            c_in = 0
            c_out = 0
            c_think = 0
            c_text_out = 0
            c_cache = 0
            c_calls = 0
            c_last_ts = 0
            c_cost = 0.0
            c_savings = 0.0
            c_sum_dur = 0.0
            c_cnt_dur = 0
            c_speed_out = 0
            c_speed_gen = 0.0
            c_peak_ctx = 0
            c_ctx_limit = 0
            c_model_totals: Dict[str, int] = defaultdict(int)

            for ev in conv.calls:
                if ev.timestamp < cutoff_ts:
                    continue
                ev_cost, ev_savings = self._pricing.estimate_call_usd(ev)

                c_in += ev.input_tokens
                c_out += ev.output_tokens
                c_think += ev.thinking_tokens
                c_text_out += ev.text_output_tokens
                c_cache += ev.cache_tokens
                c_calls += 1
                c_cost += ev_cost
                c_savings += ev_savings
                if ev.timestamp > c_last_ts:
                    c_last_ts = ev.timestamp
                c_model_totals[ev.model] += ev.total_tokens

                if ev.ctx_used and ev.ctx_used > c_peak_ctx:
                    c_peak_ctx = ev.ctx_used
                if ev.ctx_limit and ev.ctx_limit > c_ctx_limit:
                    c_ctx_limit = ev.ctx_limit

                if ev.ttft_sec is not None:
                    sum_ttft += ev.ttft_sec
                    cnt_ttft += 1
                if ev.total_sec is not None:
                    sum_total_dur += ev.total_sec
                    cnt_total_dur += 1
                    c_sum_dur += ev.total_sec
                    c_cnt_dur += 1
                if ev.gen_sec is not None and ev.gen_sec >= 0.2 and ev.output_tokens > 0:
                    speed_out_tokens += ev.output_tokens
                    speed_gen_sec += ev.gen_sec
                    c_speed_out += ev.output_tokens
                    c_speed_gen += ev.gen_sec

                bucket = model_buckets.get(ev.model)
                if bucket is None:
                    bucket = {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "thinking_tokens": 0,
                        "cache_tokens": 0,
                        "total_tokens": 0,
                        "call_count": 0,
                        "cost_usd": 0.0,
                        "savings_usd": 0.0,
                        "speed_out": 0,
                        "speed_gen": 0.0,
                        "sum_ttft": 0.0,
                        "cnt_ttft": 0,
                    }
                    model_buckets[ev.model] = bucket
                bucket["input_tokens"] += ev.input_tokens
                bucket["output_tokens"] += ev.output_tokens
                bucket["thinking_tokens"] += ev.thinking_tokens
                bucket["cache_tokens"] += ev.cache_tokens
                bucket["total_tokens"] += ev.total_tokens
                bucket["call_count"] += 1
                bucket["cost_usd"] += ev_cost
                bucket["savings_usd"] += ev_savings
                if ev.gen_sec is not None and ev.gen_sec >= 0.2 and ev.output_tokens > 0:
                    bucket["speed_out"] += ev.output_tokens
                    bucket["speed_gen"] += ev.gen_sec
                if ev.ttft_sec is not None:
                    bucket["sum_ttft"] += ev.ttft_sec
                    bucket["cnt_ttft"] += 1

            if c_calls == 0:
                continue

            total_in += c_in
            total_out += c_out
            total_think += c_think
            total_text_out += c_text_out
            total_cache += c_cache
            total_calls += c_calls
            total_cost_usd += c_cost
            total_savings_usd += c_savings

            title_entry = titles.get(conv.conv_id)
            raw_title = title_entry[0] if title_entry and title_entry[0] else ""
            title = raw_title if raw_title else f"未命名会话 ({conv.conv_id[:8]})"
            primary_model = max(c_model_totals.items(), key=lambda kv: kv[1])[0]
            conv_total = c_in + c_out + c_cache

            conv_items.append(
                {
                    "short_id": conv.conv_id[:8],
                    "title": title,
                    "last_ts": c_last_ts or conv.last_ts,
                    "primary_model": primary_model,
                    "models_count": len(c_model_totals),
                    "call_count": c_calls,
                    "input_tokens": c_in,
                    "output_tokens": c_out,
                    "thinking_tokens": c_think,
                    "text_output_tokens": c_text_out,
                    "cache_tokens": c_cache,
                    "total_tokens": conv_total,
                    "cost_usd": round(c_cost, 6),
                    "savings_usd": round(c_savings, 6),
                    "avg_speed_tps": round(c_speed_out / c_speed_gen, 1) if c_speed_gen > 0 else None,
                    "avg_duration_sec": round(c_sum_dur / c_cnt_dur, 2) if c_cnt_dur > 0 else None,
                    "peak_ctx_used": c_peak_ctx or None,
                    "ctx_limit": c_ctx_limit or None,
                }
            )

        total_tokens = total_in + total_out + total_cache
        prompt_total = total_in + total_cache

        models_list = []
        for model_name, b in sorted(
            model_buckets.items(),
            key=lambda kv: (-kv[1]["total_tokens"], kv[0]),
        ):
            models_list.append(
                {
                    "model": model_name,
                    "input_tokens": b["input_tokens"],
                    "output_tokens": b["output_tokens"],
                    "thinking_tokens": b["thinking_tokens"],
                    "cache_tokens": b["cache_tokens"],
                    "total_tokens": b["total_tokens"],
                    "call_count": b["call_count"],
                    "share_pct": _pct(b["total_tokens"], total_tokens),
                    "cost_usd": round(b["cost_usd"], 6),
                    "savings_usd": round(b["savings_usd"], 6),
                    "avg_speed_tps": round(b["speed_out"] / b["speed_gen"], 1) if b["speed_gen"] > 0 else None,
                    "avg_ttft_sec": round(b["sum_ttft"] / b["cnt_ttft"], 2) if b["cnt_ttft"] > 0 else None,
                }
            )

        if sort_by == "time":
            conv_items.sort(key=lambda item: (-item["last_ts"], -item["total_tokens"]))
        elif sort_by == "cost":
            conv_items.sort(key=lambda item: (-item["cost_usd"], -item["total_tokens"]))
        else:
            conv_items.sort(key=lambda item: (-item["total_tokens"], -item["last_ts"]))

        return {
            "range": range_key,
            "sort": sort_by,
            "updated_at": int(now.timestamp()),
            "usd_to_cny": self._pricing.usd_to_cny,
            "scanned_dbs": len(conversations),
            "skipped_dbs": skipped_errors,
            "summary": {
                "total_tokens": total_tokens,
                "input_tokens": total_in,
                "output_tokens": total_out,
                "thinking_tokens": total_think,
                "text_output_tokens": total_text_out,
                "cache_tokens": total_cache,
                "input_pct": _pct(total_in, total_tokens),
                "output_pct": _pct(total_out, total_tokens),
                "cache_pct": _pct(total_cache, total_tokens),
                "cache_hit_rate": _pct(total_cache, prompt_total),
                "call_count": total_calls,
                "conversation_count": len(conv_items),
                "cost_usd": round(total_cost_usd, 6),
                "savings_usd": round(total_savings_usd, 6),
                "avg_speed_tps": round(speed_out_tokens / speed_gen_sec, 1) if speed_gen_sec > 0 else None,
                "avg_ttft_sec": round(sum_ttft / cnt_ttft, 2) if cnt_ttft > 0 else None,
                "avg_duration_sec": round(sum_total_dur / cnt_total_dur, 2) if cnt_total_dur > 0 else None,
            },
            "models": models_list,
            "conversations": conv_items[:50],
        }

    def get_requests(
        self,
        range_key: str = "today",
        sort_by: str = "time",
        conv_short_id: str = "",
        limit: int = 80,
    ) -> Dict[str, Any]:
        if range_key not in ("today", "7d", "all"):
            range_key = "today"
        if sort_by not in ("time", "tokens", "cost", "duration", "speed"):
            sort_by = "time"
        limit = max(10, min(300, int(limit)))
        filter_id = (conv_short_id or "").strip().lower()

        now = datetime.now().astimezone()
        cutoff_ts = _range_cutoff(range_key, now)
        titles, conversations, skipped_errors = self._snapshot()

        rows: List[Dict[str, Any]] = []
        filter_title = ""

        for conv in conversations:
            short_id = conv.conv_id[:8].lower()
            if filter_id and short_id != filter_id:
                continue
            title_entry = titles.get(conv.conv_id)
            raw_title = title_entry[0] if title_entry and title_entry[0] else ""
            title = raw_title if raw_title else f"未命名会话 ({conv.conv_id[:8]})"
            if filter_id:
                filter_title = title

            for idx, ev in enumerate(conv.calls, start=1):
                if ev.timestamp < cutoff_ts:
                    continue
                ev_cost, ev_savings = self._pricing.estimate_call_usd(ev)
                ctx_pct = (
                    round((ev.ctx_used / ev.ctx_limit) * 100.0, 1)
                    if (ev.ctx_used and ev.ctx_limit and ev.ctx_limit > 0)
                    else None
                )
                rows.append(
                    {
                        "seq": idx,
                        "conv_short_id": conv.conv_id[:8],
                        "conv_title": title,
                        "timestamp": ev.timestamp,
                        "model": ev.model,
                        "input_tokens": ev.input_tokens,
                        "output_tokens": ev.output_tokens,
                        "thinking_tokens": ev.thinking_tokens,
                        "text_output_tokens": ev.text_output_tokens,
                        "cache_tokens": ev.cache_tokens,
                        "total_tokens": ev.total_tokens,
                        "ttft_sec": ev.ttft_sec,
                        "gen_sec": ev.gen_sec,
                        "total_sec": ev.total_sec,
                        "speed_tps": ev.speed_tps,
                        "ctx_used": ev.ctx_used,
                        "ctx_limit": ev.ctx_limit,
                        "ctx_pct": ctx_pct,
                        "cost_usd": round(ev_cost, 6),
                        "savings_usd": round(ev_savings, 6),
                    }
                )

        if sort_by == "tokens":
            rows.sort(key=lambda r: (-r["total_tokens"], -r["timestamp"]))
        elif sort_by == "cost":
            rows.sort(key=lambda r: (-r["cost_usd"], -r["timestamp"]))
        elif sort_by == "duration":
            rows.sort(key=lambda r: (-(r["total_sec"] or 0.0), -r["timestamp"]))
        elif sort_by == "speed":
            rows.sort(key=lambda r: (-(r["speed_tps"] or 0.0), -r["timestamp"]))
        else:
            rows.sort(key=lambda r: (-r["timestamp"], -r["seq"]))

        total_count = len(rows)
        return {
            "range": range_key,
            "sort": sort_by,
            "conv_short_id": filter_id,
            "conv_title": filter_title,
            "updated_at": int(now.timestamp()),
            "usd_to_cny": self._pricing.usd_to_cny,
            "scanned_dbs": len(conversations),
            "skipped_dbs": skipped_errors,
            "total_requests": total_count,
            "requests": rows[:limit],
        }


# ---------------------------------------------------------------------------
# CLI Self-Check Entrypoint (privacy-safe: aggregates only)
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Read-only local self-check for Antigravity Token Monitor."
    )
    ap.add_argument(
        "--check",
        action="store_true",
        help="Print privacy-safe aggregated stats for today, 7d, and all.",
    )
    args = ap.parse_args()

    store = TokenMonitorStore()
    if args.check:
        report: Dict[str, Any] = {}
        for rng in ("today", "7d", "all"):
            data = store.get_stats(range_key=rng, sort_by="tokens")
            reqs = store.get_requests(range_key=rng, sort_by="time", limit=5)
            report[rng] = {
                "scanned_dbs": data["scanned_dbs"],
                "skipped_dbs": data["skipped_dbs"],
                "summary": data["summary"],
                "models": [
                    {
                        "model": m["model"],
                        "total_tokens": m["total_tokens"],
                        "share_pct": m["share_pct"],
                        "cost_usd": m["cost_usd"],
                        "avg_speed_tps": m["avg_speed_tps"],
                        "call_count": m["call_count"],
                    }
                    for m in data["models"]
                ],
                "conversation_count": len(data["conversations"]),
                "request_count": reqs["total_requests"],
                "sample_request_metrics": [
                    {
                        "model": r["model"],
                        "total_tokens": r["total_tokens"],
                        "speed_tps": r["speed_tps"],
                        "ttft_sec": r["ttft_sec"],
                        "total_sec": r["total_sec"],
                        "cost_usd": r["cost_usd"],
                        "ctx_pct": r["ctx_pct"],
                    }
                    for r in reqs["requests"][:2]
                ],
            }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
