"""Manage MemoryS draft proposals (SQLite), Vault initialization, and Git-backed publishing."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import sys
import uuid

try:
    from runtime.config import _looks_like_vault, app_data_dir, find_git, resolve_vault, vault_child, workspace_lock
    from runtime.memory_reader import (
        SCOPE_LABELS,
        ProjectInfo,
        VaultReader,
        _parse_date,
        _tokenize,
        dump_frontmatter,
        normalize_source_type,
        normalize_trust,
        parse_frontmatter,
        subject_key,
        validate_project_id,
    )
except ImportError:
    from config import _looks_like_vault, app_data_dir, find_git, resolve_vault, vault_child, workspace_lock
    from memory_reader import (
        SCOPE_LABELS,
        ProjectInfo,
        VaultReader,
        _parse_date,
        _tokenize,
        dump_frontmatter,
        normalize_source_type,
        normalize_trust,
        parse_frontmatter,
        subject_key,
        validate_project_id,
    )


_ASSIGNMENT_KEYS = (
    r"(?:api[_-]?key|secret[_-]?key|app[_-]?secret|client[_-]?secret|"
    r"access[_-]?token|refresh[_-]?token|auth[_-]?token|private[_-]?key|"
    r"password|passwd|secret|token)"
)

SECRET_PATTERNS = [
    re.compile(r"(?<![A-Za-z0-9_])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_])sk_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{32,}(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9_])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_])"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP |ENCRYPTED )?PRIVATE KEY-----"),
    re.compile(r"(?<![A-Za-z0-9_])xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?<![A-Za-z0-9_])(?:cli_[a-f0-9]{16,}|t-[a-z0-9]{20,}|u-[a-z0-9]{20,})(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
    re.compile(
        r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])"
    ),
    re.compile(r"(?<=://)[^\s/@:]+:[^\s/@]+@"),
    re.compile(
        rf'(?<![A-Za-z0-9_]){_ASSIGNMENT_KEYS}["\']?\s*[:=]\s*"(?!\[REDACTED\])[^"\r\n]{{8,}}"',
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9_]){_ASSIGNMENT_KEYS}[\"']?\s*[:=]\s*'(?!\[REDACTED\])[^'\r\n]{{8,}}'",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?<![A-Za-z0-9_]){_ASSIGNMENT_KEYS}['\"]?\s*[:=]\s*(?!\[REDACTED\]|['\"])[^\s,;'\"<>)}}\]\u3000-\u9fff\uff00-\uffef]{{8,}}",
        re.IGNORECASE,
    ),
]

FORBIDDEN_RECORD_PATTERN = re.compile(
    r"do\s+not\s+record|don['’]t\s+record|do\s+not\s+remember|don['’]t\s+remember|"
    r"do\s+not\s+save(?:\s+to\s+memory)?|don['’]t\s+save(?:\s+to\s+memory)?|"
    r"never\s+store\s+this|never\s+remember|keep\s+this\s+private|secret\s+do\s+not\s+save|"
    r"禁止外发|不要外发|禁止记录|不要记录|别记录|别记|不要保存|不可记录|私密勿存|"
    r"禁止写入记忆|不要写进记忆|不要写入记忆|保密|不要存|别存进记忆|勿记",
    re.IGNORECASE,
)

# Canonical English states + legacy Chinese states for seamless compatibility
CLOSED_STATES = {"published", "ignored", "restricted", "已发布", "已忽略", "受限"}
PENDING_STATES = {"pending", "待确认", "待审阅", "待修改", "待发布"}

MAX_RETRIEVAL_GAP_QUERY_CHARS = 160
MAX_RETRIEVAL_GAPS = 500
DEFAULT_STALE_DAYS = 90
HOT_STALE_MIN_RECALLS = 5

_TRIVIAL_CHATTER = frozenset(
    {
        "hi", "hello", "hey", "yo", "sup", "thanks", "thank you", "thx", "ty",
        "ok", "okay", "k", "yes", "no", "yep", "yup", "nope", "nah", "sure",
        "got it", "cool", "great", "nice", "good", "awesome", "perfect",
        "bye", "goodbye", "cya", "ping", "test", "testing", "continue",
        "proceed", "go on", "go ahead", "go for it", "please continue",
        "sounds good", "looks good", "lgtm", "done", "help", "status",
        "hello there", "hi there", "good morning", "good afternoon",
        "good evening", "good night",
        "你好", "您好", "你好呀", "你好啊", "嗨", "哈喽", "早", "早安",
        "早上好", "下午好", "晚上好", "晚安", "谢谢", "多谢", "感谢",
        "谢谢你", "感谢你", "谢谢啦", "辛苦了", "好的", "好", "好啊", "好呀",
        "好吧", "行", "行吧", "可以", "收到", "明白", "知道了", "了解",
        "没问题", "继续", "开始", "开始吧", "继续吧", "试试", "测试",
        "再见", "拜拜", "嗯", "嗯嗯", "哦", "喔", "啊", "哈哈", "哈哈哈",
        "赞", "不错", "太好了", "就这样", "是的", "对", "对的", "不是",
        "不用", "算了", "好的谢谢", "收到谢谢", "帮我看看", "看看",
    }
)


def contains_sensitive_or_forbidden(text: str) -> bool:
    """Return True if text matches any secret pattern or explicit opt-out directive."""
    if not text:
        return False
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            return True
    return FORBIDDEN_RECORD_PATTERN.search(text) is not None


def is_substantive_gap_query(query: str, *, source: str = "recall_hook") -> bool:
    """Return True when a zero-hit query is safe and substantive enough to log as a retrieval gap."""
    if not query or contains_sensitive_or_forbidden(query):
        return False
    cleaned = re.sub(r"\s+", " ", str(query)).strip()
    if not cleaned:
        return False
    if cleaned.startswith("/") and len(cleaned.split()) <= 2:
        return False
    stripped = re.sub(
        r"^[\s,，。？！?!~～.…:：;；/\\\-_\"'‘’“”()（）]+|[\s,，。？！?!~～.…:：;；/\\\-_\"'‘’“”()（）]+$",
        "",
        cleaned,
    )
    if not stripped:
        return False
    compact_cf = re.sub(r"[\s,，。？！?!~～.…]+", " ", stripped).strip().casefold()
    nospace_cf = re.sub(r"[\s,，。？！?!~～.…]+", "", stripped).casefold()
    if compact_cf in _TRIVIAL_CHATTER or nospace_cf in _TRIVIAL_CHATTER:
        return False

    tokens = _tokenize(stripped)
    if not tokens:
        return False

    if source == "mcp_search":
        return len(stripped) >= 3

    cjk_chars = re.findall(r"[\u3400-\u9fff]", stripped)
    if len(cjk_chars) >= 4:
        return True
    if len(cjk_chars) >= 2 and any(t.isascii() and len(t) >= 2 for t in tokens):
        return True
    if len(tokens) >= 2 and len(stripped) >= 6:
        return True
    if len(stripped) >= 8 and any(len(t) >= 5 for t in tokens):
        return True
    return False


def _normalize_gap_hash_input(query: str) -> str:
    cleaned = re.sub(r"\s+", " ", (query or "")).strip()
    stripped = re.sub(
        r"^[\s,，。？！?!~～.…:：;；/\\\-_\"'‘’“”()（）]+|[\s,，。？！?!~～.…:：;；/\\\-_\"'‘’“”()（）]+$",
        "",
        cleaned,
    )
    return stripped.casefold()


def normalize_state(raw: str) -> str:
    val = (raw or "").strip()
    if val in PENDING_STATES:
        return "pending"
    if val in {"published", "已发布"}:
        return "published"
    if val in {"ignored", "已忽略"}:
        return "ignored"
    if val in {"restricted", "受限"}:
        return "restricted"
    return val or "pending"


def validate_proposal_text(title: str, body: str, quote: str = "", *, scope: str = "",
                           use_when: tuple | list = (), client: str = "") -> None:
    """Reject secrets/credentials and explicit 'do not record' directives."""
    if not title or len(title) > 120 or not body or len(body) > 8000:
        raise ValueError("Title must be 1–120 characters and body 1–8000 characters.")
    if len(client) > 80 or any(len(item) > 100 for item in use_when):
        raise ValueError("Client must be at most 80 characters and each use_when item at most 100.")
    combined = "\n".join(part for part in (title, body, quote, scope, client, *use_when) if part)
    for pattern in SECRET_PATTERNS:
        if pattern.search(combined):
            raise ValueError(
                "Blocked: content appears to contain an API key, token, or private key."
            )
    if FORBIDDEN_RECORD_PATTERN.search(combined):
        raise ValueError(
            "Blocked: content contains a 'do not record / do not share' directive."
        )


def ensure_telemetry_schema(db: sqlite3.Connection) -> sqlite3.Connection:
    """Create lightweight telemetry tables in workspace.sqlite3 (never inside the Git Vault)."""
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS recall_stats(
            card_id TEXT PRIMARY KEY,
            recall_count INTEGER NOT NULL DEFAULT 0,
            last_recalled_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS retrieval_gaps(
            id TEXT PRIMARY KEY,
            query_hash TEXT UNIQUE NOT NULL,
            query_text TEXT NOT NULL,
            scope_hint TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            miss_count INTEGER NOT NULL DEFAULT 1,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
        );
        CREATE INDEX IF NOT EXISTS idx_retrieval_gaps_status_miss
            ON retrieval_gaps(status, miss_count DESC, last_seen_at DESC);
        """
    )
    return db


def ensure_schema(db: sqlite3.Connection) -> sqlite3.Connection:
    """Apply non-destructive schema creation and additive migrations."""
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings(
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS proposals(
            id TEXT PRIMARY KEY,
            project TEXT,
            path TEXT DEFAULT '',
            client TEXT DEFAULT '',
            offset INTEGER DEFAULT 0,
            quote TEXT DEFAULT '',
            body TEXT NOT NULL,
            date TEXT NOT NULL,
            state TEXT NOT NULL,
            opinion TEXT DEFAULT '',
            reviewer TEXT DEFAULT '',
            target TEXT DEFAULT '',
            base TEXT DEFAULT '',
            title TEXT DEFAULT '',
            scope TEXT DEFAULT '',
            kind TEXT DEFAULT 'decision',
            effective_from TEXT DEFAULT '',
            use_when TEXT DEFAULT '[]',
            created_at TEXT DEFAULT '',
            vault_path TEXT DEFAULT '',
            dedup_key TEXT NOT NULL DEFAULT '',
            source_type TEXT DEFAULT 'owner',
            trust TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS capture_cursors(
            source_path TEXT PRIMARY KEY,
            client TEXT NOT NULL,
            last_offset INTEGER NOT NULL DEFAULT 0,
            last_mtime REAL NOT NULL DEFAULT 0,
            last_scanned_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS capture_runs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            finished_at TEXT NOT NULL,
            summary_json TEXT NOT NULL
        );
        """
    )
    ensure_telemetry_schema(db)
    migrations = {
        "vault_path": "TEXT DEFAULT ''",
        "scope": "TEXT DEFAULT ''",
        "kind": "TEXT DEFAULT 'decision'",
        "effective_from": "TEXT DEFAULT ''",
        "use_when": "TEXT DEFAULT '[]'",
        "created_at": "TEXT DEFAULT ''",
        "dedup_key": "TEXT NOT NULL DEFAULT ''",
        "source_type": "TEXT DEFAULT 'owner'",
        "trust": "TEXT DEFAULT ''",
    }
    with db:
        db.execute("BEGIN IMMEDIATE")
        existing = {row[1] for row in db.execute("PRAGMA table_info(proposals)")}
        for col, col_def in migrations.items():
            if col not in existing:
                db.execute(f"ALTER TABLE proposals ADD COLUMN {col} {col_def}")
        db.execute("CREATE INDEX IF NOT EXISTS idx_proposals_dedup_key ON proposals(dedup_key)")
    return db


def connect_db_file(db_path: Path) -> sqlite3.Connection:
    """Connect to a specific SQLite workspace file and ensure additive migrations."""
    target = Path(db_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        try:
            os.chmod(target.parent, 0o700)
        except OSError:
            pass
    db = sqlite3.connect(target, timeout=20)
    try:
        return ensure_schema(db)
    except BaseException:
        db.close()
        raise


def connect_db(data_dir: Path | None = None) -> sqlite3.Connection:
    base = data_dir or app_data_dir()
    return connect_db_file(base / "workspace.sqlite3")


def _open_telemetry_db(data_dir: Path | None = None, *, timeout: float = 0.03) -> sqlite3.Connection:
    base = Path(data_dir or app_data_dir()).expanduser().resolve()
    base.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
    db = sqlite3.connect(base / "workspace.sqlite3", timeout=timeout)
    try:
        return ensure_telemetry_schema(db)
    except BaseException:
        db.close()
        raise


def record_card_recalls(
    card_ids: list[str] | set[str] | tuple[str, ...],
    data_dir: Path | None = None,
    *,
    db: sqlite3.Connection | None = None,
    timeout: float = 0.03,
    best_effort: bool = False,
) -> int:
    """Increment recall counters for one or more cards in workspace.sqlite3."""
    unique_ids: list[str] = []
    seen: set[str] = set()
    for cid in card_ids:
        clean = str(cid or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            unique_ids.append(clean)
    if not unique_ids:
        return 0

    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    own_conn = db is None
    conn: sqlite3.Connection | None = db
    try:
        if own_conn:
            conn = _open_telemetry_db(data_dir, timeout=timeout)
        else:
            assert conn is not None
            ensure_telemetry_schema(conn)
        with conn:
            conn.executemany(
                """
                INSERT INTO recall_stats(card_id, recall_count, last_recalled_at)
                VALUES (?, 1, ?)
                ON CONFLICT(card_id) DO UPDATE SET
                    recall_count = recall_count + 1,
                    last_recalled_at = excluded.last_recalled_at
                """,
                [(cid, now_iso) for cid in unique_ids],
            )
        return len(unique_ids)
    except Exception:
        if best_effort:
            return 0
        raise
    finally:
        if own_conn and conn is not None:
            conn.close()


def record_retrieval_gap(
    query_text: str,
    *,
    scope_hint: str = "",
    source: str = "recall_hook",
    data_dir: Path | None = None,
    db: sqlite3.Connection | None = None,
    timeout: float = 0.03,
    max_rows: int = MAX_RETRIEVAL_GAPS,
    best_effort: bool = False,
) -> bool:
    """Record a substantive, privacy-checked zero-hit query in workspace.sqlite3."""
    raw_query = str(query_text or "")
    # Hard privacy guard BEFORE truncation, hashing, or DB access.
    if contains_sensitive_or_forbidden(raw_query):
        return False
    if not is_substantive_gap_query(raw_query, source=source):
        return False

    clean_query = re.sub(r"\s+", " ", raw_query).strip()
    truncated = clean_query[:MAX_RETRIEVAL_GAP_QUERY_CHARS].rstrip()
    if not truncated or contains_sensitive_or_forbidden(truncated):
        return False

    clean_scope = re.sub(r"\s+", " ", str(scope_hint or "")).strip()[:120]
    if clean_scope and contains_sensitive_or_forbidden(clean_scope):
        clean_scope = ""
    clean_source = re.sub(r"\s+", " ", str(source or "recall_hook")).strip()[:40]

    hash_input = _normalize_gap_hash_input(truncated)
    if not hash_input:
        return False
    qhash = hashlib.sha256(hash_input.encode("utf-8")).hexdigest()[:24]
    gap_id = "gap-" + qhash[:16]
    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    cap = max(1, int(max_rows))

    own_conn = db is None
    conn: sqlite3.Connection | None = db
    try:
        if own_conn:
            conn = _open_telemetry_db(data_dir, timeout=timeout)
        else:
            assert conn is not None
            ensure_telemetry_schema(conn)
        with conn:
            conn.execute(
                """
                INSERT INTO retrieval_gaps(
                    id, query_hash, query_text, scope_hint, source,
                    miss_count, first_seen_at, last_seen_at, status
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'open')
                ON CONFLICT(query_hash) DO UPDATE SET
                    miss_count = retrieval_gaps.miss_count + 1,
                    last_seen_at = excluded.last_seen_at,
                    scope_hint = CASE
                        WHEN excluded.scope_hint != '' THEN excluded.scope_hint
                        ELSE retrieval_gaps.scope_hint
                    END,
                    source = CASE
                        WHEN excluded.source != '' THEN excluded.source
                        ELSE retrieval_gaps.source
                    END
                """,
                (gap_id, qhash, truncated, clean_scope, clean_source, now_iso, now_iso),
            )
            count_row = conn.execute("SELECT COUNT(*) FROM retrieval_gaps").fetchone()
            if count_row and int(count_row[0]) > cap:
                conn.execute(
                    """
                    DELETE FROM retrieval_gaps
                    WHERE id NOT IN (
                        SELECT id FROM retrieval_gaps
                        ORDER BY (status = 'open') DESC, miss_count DESC, last_seen_at DESC
                        LIMIT ?
                    )
                    """,
                    (cap,),
                )
        return True
    except Exception:
        if best_effort:
            return False
        raise
    finally:
        if own_conn and conn is not None:
            conn.close()


def dismiss_retrieval_gap(db: sqlite3.Connection, gap_id: str) -> dict:
    """Mark an open retrieval gap as dismissed in workspace.sqlite3."""
    ensure_telemetry_schema(db)
    gid = (gap_id or "").strip()
    if not gid:
        raise ValueError("Gap ID is required.")
    row = db.execute("SELECT id, status FROM retrieval_gaps WHERE id=?", (gid,)).fetchone()
    if not row:
        raise ValueError(f"Retrieval gap not found: {gid}")
    with db:
        db.execute("UPDATE retrieval_gaps SET status='dismissed' WHERE id=?", (gid,))
    return {"id": gid, "status": "dismissed"}


def build_health_report(
    db: sqlite3.Connection | None,
    vault_path: str | Path | None,
    *,
    stale_days: int = DEFAULT_STALE_DAYS,
    today: date | None = None,
    reader: VaultReader | None = None,
    hot_min_recalls: int = HOT_STALE_MIN_RECALLS,
) -> dict:
    """Compute lightweight memory health signals from the Git Vault and workspace.sqlite3 telemetry."""
    if isinstance(stale_days, (bool, float)):
        raise ValueError("stale_days must be an integer.")
    try:
        stale_threshold = int(stale_days)
    except (TypeError, ValueError):
        raise ValueError("stale_days must be an integer.") from None
    if stale_threshold < 1 or stale_threshold > 3650:
        raise ValueError("stale_days must be between 1 and 3650.")

    ref_day = today or date.today()
    vault_reader = reader or VaultReader(resolve_vault(vault_path))

    recall_map: dict[str, tuple[int, str]] = {}
    frequent_gaps: list[dict] = []
    if db is not None:
        try:
            for row in db.execute(
                "SELECT card_id, recall_count, last_recalled_at FROM recall_stats"
            ).fetchall():
                recall_map[str(row[0])] = (int(row[1] or 0), str(row[2] or ""))
        except sqlite3.OperationalError:
            pass

        try:
            gap_rows = db.execute(
                """
                SELECT id, query_hash, query_text, scope_hint, source,
                       miss_count, first_seen_at, last_seen_at, status
                FROM retrieval_gaps
                WHERE status = 'open'
                ORDER BY miss_count DESC, last_seen_at DESC, id ASC
                LIMIT 100
                """
            ).fetchall()
            for row in gap_rows:
                frequent_gaps.append(
                    {
                        "id": str(row[0]),
                        "query_hash": str(row[1]),
                        "query_text": str(row[2]),
                        "scope_hint": str(row[3] or ""),
                        "source": str(row[4] or ""),
                        "miss_count": int(row[5] or 0),
                        "first_seen_at": str(row[6] or ""),
                        "last_seen_at": str(row[7] or ""),
                        "status": str(row[8] or "open"),
                    }
                )
        except sqlite3.OperationalError:
            pass

    hot_stale_cards: list[dict] = []
    unverified_refs: list[dict] = []
    dormant_cards: list[dict] = []

    for card in vault_reader.cards.values():
        if card.status != "active":
            continue
        recall_count, last_recalled_at = recall_map.get(card.card_id, (0, ""))
        reviewed_str = card.reviewed_at
        reviewed_day = _parse_date(reviewed_str)
        age_days = (ref_day - reviewed_day).days if reviewed_day is not None else None
        scope_label = vault_reader.scope_label(card.scope)

        if recall_count >= hot_min_recalls and age_days is not None and age_days > stale_threshold:
            hot_stale_cards.append(
                {
                    "id": card.card_id,
                    "title": card.summary,
                    "scope": card.scope,
                    "scope_label": scope_label,
                    "source_type": card.source_type,
                    "trust": card.trust,
                    "effective_from": card.effective_from,
                    "reviewed_at": reviewed_str,
                    "age_days": age_days,
                    "recall_count": recall_count,
                    "last_recalled_at": last_recalled_at,
                }
            )

        if card.scope in {"shared/domain", "shared/methods"} and (
            card.source_type == "external_ref" or card.trust == "summary"
        ):
            unverified_refs.append(
                {
                    "id": card.card_id,
                    "title": card.summary,
                    "scope": card.scope,
                    "scope_label": scope_label,
                    "source_type": card.source_type,
                    "trust": card.trust,
                    "effective_from": card.effective_from,
                    "reviewed_at": reviewed_str,
                    "recall_count": recall_count,
                }
            )

        if (
            card.scope != "shared/preferences"
            and card.kind != "preference"
            and recall_count == 0
            and age_days is not None
            and age_days > stale_threshold
        ):
            dormant_cards.append(
                {
                    "id": card.card_id,
                    "title": card.summary,
                    "scope": card.scope,
                    "scope_label": scope_label,
                    "source_type": card.source_type,
                    "trust": card.trust,
                    "effective_from": card.effective_from,
                    "reviewed_at": reviewed_str,
                    "age_days": age_days,
                    "recall_count": 0,
                }
            )

    hot_stale_cards.sort(key=lambda item: (-item["recall_count"], -item["age_days"], item["id"]))
    unverified_refs.sort(
        key=lambda item: (
            0 if item["source_type"] == "external_ref" else 1,
            -item["recall_count"],
            item["id"],
        )
    )
    dormant_cards.sort(key=lambda item: (-item["age_days"], item["id"]))

    counts = {
        "frequent_gaps": len(frequent_gaps),
        "hot_stale_cards": len(hot_stale_cards),
        "unverified_refs": len(unverified_refs),
        "dormant_cards": len(dormant_cards),
        "total_actionable": (
            len(frequent_gaps)
            + len(hot_stale_cards)
            + len(unverified_refs)
            + len(dormant_cards)
        ),
    }

    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "stale_days": stale_threshold,
        "counts": counts,
        "frequent_gaps": frequent_gaps,
        "hot_stale_cards": hot_stale_cards,
        "unverified_refs": unverified_refs,
        "dormant_cards": dormant_cards,
    }


def get_capture_cursor(db: sqlite3.Connection, source_path: str) -> dict | None:
    row = db.execute(
        "SELECT source_path, client, last_offset, last_mtime, last_scanned_at "
        "FROM capture_cursors WHERE source_path=?",
        (source_path,),
    ).fetchone()
    return dict(row) if row else None


def upsert_capture_cursor(
    db: sqlite3.Connection,
    source_path: str,
    client: str,
    last_offset: int,
    last_mtime: float,
    last_scanned_at: str | None = None,
) -> None:
    scanned = (last_scanned_at or "").strip() or datetime.now().astimezone().isoformat(
        timespec="seconds"
    )
    with db:
        db.execute(
            """
            INSERT INTO capture_cursors(source_path, client, last_offset, last_mtime, last_scanned_at)
            VALUES (?,?,?,?,?)
            ON CONFLICT(source_path) DO UPDATE SET
                client=excluded.client,
                last_offset=excluded.last_offset,
                last_mtime=excluded.last_mtime,
                last_scanned_at=excluded.last_scanned_at
            """,
            (source_path, client, max(0, int(last_offset)), float(last_mtime), scanned),
        )


def record_capture_run(
    db: sqlite3.Connection,
    finished_at: str,
    summary: dict,
    keep_latest: int = 50,
) -> int:
    payload = json.dumps(summary, ensure_ascii=False)
    keep = max(1, int(keep_latest))
    with db:
        cur = db.execute(
            "INSERT INTO capture_runs(finished_at, summary_json) VALUES (?,?)",
            (finished_at, payload),
        )
        run_id = int(cur.lastrowid or 0)
        db.execute(
            """
            DELETE FROM capture_runs
            WHERE id NOT IN (
                SELECT id FROM capture_runs ORDER BY id DESC LIMIT ?
            )
            """,
            (keep,),
        )
    return run_id


def has_proposal_dedup_key(
    db: sqlite3.Connection,
    dedup_key: str,
    vault_path: str | Path | None = None,
) -> bool:
    """Return True if dedup_key exists in proposals across pending, published, or ignored states."""
    key = (dedup_key or "").strip()
    if not key:
        return False
    if vault_path is not None and str(vault_path).strip():
        vstr = str(Path(vault_path).expanduser().resolve())
        row = db.execute(
            "SELECT 1 FROM proposals WHERE dedup_key=? AND vault_path IN (?, '') LIMIT 1",
            (key, vstr),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT 1 FROM proposals WHERE dedup_key=? LIMIT 1",
            (key,),
        ).fetchone()
    return row is not None


def get_capture_status(db: sqlite3.Connection, vault_path: str | Path | None = None) -> dict:
    """Return latest auto-capture run summary, tracked session count, and auto-created pending count."""
    last_run_at: str | None = None
    last_summary: dict | None = None
    row = db.execute(
        "SELECT finished_at, summary_json FROM capture_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row:
        last_run_at = str(row["finished_at"])
        try:
            parsed = json.loads(row["summary_json"])
            if isinstance(parsed, dict):
                last_summary = parsed
        except (TypeError, ValueError):
            last_summary = None

    tracked_row = db.execute("SELECT COUNT(*) FROM capture_cursors").fetchone()
    tracked_sessions = int(tracked_row[0]) if tracked_row else 0

    placeholders = ",".join("?" for _ in CLOSED_STATES)
    if vault_path is not None and str(vault_path).strip():
        vstr = str(Path(vault_path).expanduser().resolve())
        pending_row = db.execute(
            f"SELECT COUNT(*) FROM proposals WHERE state NOT IN ({placeholders}) "
            "AND vault_path IN (?, '') AND (client LIKE 'Auto-Capture%' OR client LIKE '自动发现%')",
            (*CLOSED_STATES, vstr),
        ).fetchone()
    else:
        pending_row = db.execute(
            f"SELECT COUNT(*) FROM proposals WHERE state NOT IN ({placeholders}) "
            "AND (client LIKE 'Auto-Capture%' OR client LIKE '自动发现%')",
            (*CLOSED_STATES,),
        ).fetchone()
    auto_created_pending = int(pending_row[0]) if pending_row else 0
    return {
        "last_run_at": last_run_at,
        "last_summary": last_summary,
        "tracked_sessions": tracked_sessions,
        "auto_created_pending": auto_created_pending,
    }


def _git_root(vault: Path) -> Path:
    git_bin = find_git()
    proc = subprocess.run(
        [git_bin, "-C", str(vault), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise ValueError(f"Vault directory is not inside a Git repository: {vault}")
    return Path(proc.stdout.strip()).resolve()


def _git(repo_root: Path, *args: str, check_identity: bool = False) -> str:
    git_bin = find_git()
    cmd = [git_bin, "-C", str(repo_root)]
    if check_identity:
        name_check = subprocess.run(
            [git_bin, "-C", str(repo_root), "config", "user.name"],
            capture_output=True,
            text=True,
        )
        email_check = subprocess.run(
            [git_bin, "-C", str(repo_root), "config", "user.email"],
            capture_output=True,
            text=True,
        )
        if not name_check.stdout.strip() or not email_check.stdout.strip():
            cmd.extend(["-c", "user.name=MemoryS", "-c", "user.email=local@memorys.dev"])
    cmd.extend(args)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ValueError(f"Git operation failed: {detail or 'unknown error'}")
    return proc.stdout.strip()


def commit_vault_files(vault: Path, touched_paths: list[Path], message: str) -> str:
    repo_root = _git_root(vault)
    rels = []
    seen = set()
    for p in touched_paths:
        rel = p.resolve().relative_to(repo_root).as_posix()
        if rel not in seen:
            seen.add(rel)
            rels.append(rel)
    if not rels:
        return _git(repo_root, "rev-parse", "--short", "HEAD")
    # Restore only our entries if staging succeeds but the commit is rejected.
    git = [find_git(), "-C", str(repo_root), "--literal-pathspecs"]
    before = subprocess.check_output([*git, "ls-files", "--stage", "-z", "--", *rels])
    try:
        _git(repo_root, "--literal-pathspecs", "add", "--", *rels)
        status = _git(repo_root, "--literal-pathspecs", "status", "--porcelain", "--", *rels)
        if not status:
            return _git(repo_root, "rev-parse", "--short", "HEAD")
        _git(repo_root, "--literal-pathspecs", "commit", "--only", "-m", message, "--", *rels, check_identity=True)
    except BaseException:
        subprocess.run([*git, "update-index", "--force-remove", "--", *rels], check=True)
        subprocess.run([*git, "update-index", "-z", "--index-info"], input=before, check=True)
        raise
    return _git(repo_root, "rev-parse", "HEAD")


def _vault_index_file(vault: Path) -> Path:
    legacy = vault / "项目索引.md"
    if legacy.is_file() and not (vault / "PROJECTS.md").is_file():
        return legacy
    return vault / "PROJECTS.md"


def _vault_sources_file(vault: Path) -> Path:
    legacy = vault / "来源记录.md"
    if legacy.is_file() and not (vault / "SOURCES.md").is_file():
        return legacy
    return vault / "SOURCES.md"


def init_vault(target: str | Path, *, with_demo: bool = False) -> Path:
    """Initialize a fresh Git-backed MemoryS Obsidian vault."""
    vault = Path(target).expanduser().resolve()
    source = Path(__file__).resolve().parents[1]

    def is_checkout(path: Path) -> bool:
        return (path / "pyproject.toml").is_file() and (path / "runtime/memory_store.py").is_file()

    def in_isolated_temp(root: Path) -> bool:
        temp = Path(tempfile.gettempdir()).resolve()
        return temp != root and temp.is_relative_to(root) and temp in vault.parents

    for parent in (vault, *vault.parents):
        if is_checkout(parent) and not in_isolated_temp(parent):
            raise ValueError("Choose a separate vault directory outside the MemoryS source, e.g. ~/memorys-vault.")
    if is_checkout(source) and source.is_relative_to(vault):
        raise ValueError("Choose a separate directory for the vault, e.g. ~/memorys-vault.")

    existing_parent = next(path for path in (vault, *vault.parents) if path.exists())
    try:
        repo_root = _git_root(existing_parent)
    except ValueError:
        repo_root = None
    if repo_root and in_isolated_temp(repo_root):
        # Initialize an independent Git repository for this temporary vault.
        repo_root = None
    if repo_root and is_checkout(repo_root):
        raise ValueError("Choose a separate directory for the vault, e.g. ~/memorys-vault.")
    if repo_root and repo_root != vault and not _looks_like_vault(vault):
        raise ValueError("Cannot initialize a new vault inside an unrelated Git repository.")

    if with_demo:
        demo_src = Path(__file__).resolve().parent / "demo_vault"
        if not demo_src.is_dir():
            demo_src = source / "examples" / "demo-vault"
        if not demo_src.is_dir():
            raise FileNotFoundError("MemoryS demo vault template is missing.")

    created_files: list[Path] = []
    vault.mkdir(parents=True, exist_ok=True)
    for sub in ("projects", "notes/preferences", "notes/methods", "notes/domain", "templates"):
        vault_child(vault, vault / sub).mkdir(parents=True, exist_ok=True)

    if with_demo:
        for src_file in demo_src.rglob("*"):
            if src_file.is_file():
                dest = vault_child(vault, vault / src_file.relative_to(demo_src))
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_file, dest)
                    created_files.append(dest)

    start_md = vault / "START.md"
    start_md = vault_child(vault, start_md)
    if not start_md.exists():
        created_files.append(start_md)
        start_md.write_text(
            "# MemoryS Vault\n\n"
            "Local-first, human-governed memory vault for AI agents.\n\n"
            "- [Projects](PROJECTS.md)\n"
            "- [Sources](SOURCES.md)\n",
            encoding="utf-8",
        )
    projects_md = _vault_index_file(vault)
    projects_md = vault_child(vault, projects_md)
    if not projects_md.exists():
        created_files.append(projects_md)
        projects_md.write_text(
            "# Projects\n\nAuto-updated index of projects in this vault.\n",
            encoding="utf-8",
        )
    sources_md = _vault_sources_file(vault)
    sources_md = vault_child(vault, sources_md)
    if not sources_md.exists():
        created_files.append(sources_md)
        sources_md.write_text(
            "# Sources\n\nTrace published memory cards back to original quotes and events.\n\n```jsonl\n```\n",
            encoding="utf-8",
        )
    tpl_md = vault / "templates" / "memory-card.md"
    tpl_md = vault_child(vault, tpl_md)
    if not tpl_md.exists():
        created_files.append(tpl_md)
        tpl_md.write_text(
            "---\n"
            "id: card-id\n"
            "kind: decision\n"
            "scope: project/example\n"
            "status: active\n"
            "basis: owner_confirmed\n"
            "summary: Short one-line rule summary\n"
            "use_when:\n"
            "- keyword\n"
            "effective_from: '2026-01-01'\n"
            "---\n\n"
            "Describe the rule, constraints, and exceptions here.\n",
            encoding="utf-8",
        )
    gitignore = vault / ".gitignore"
    gitignore = vault_child(vault, gitignore)
    if not gitignore.exists():
        created_files.append(gitignore)
        gitignore.write_text(".obsidian/workspace*\n.DS_Store\n", encoding="utf-8")

    if repo_root is None:
        subprocess.run([find_git(), "init", "-q", "-b", "main", str(vault)], check=True)
    if created_files:
        commit_vault_files(vault, created_files, "Initialize MemoryS vault")
    return vault


def open_or_init_vault(target: str | Path, *, with_demo: bool = False) -> Path:
    vault = Path(target).expanduser().resolve()
    if _looks_like_vault(vault):
        return vault
    if vault.exists() and (not vault.is_dir() or any(vault.iterdir())):
        raise ValueError("Choose an existing MemoryS vault or an empty directory.")
    return init_vault(vault, with_demo=with_demo)


def normalize_scope(scope_input: str, reader: VaultReader) -> tuple[str, str, str]:
    """Normalize user/agent scope input into (scope, kind, display_project_name)."""
    raw = (scope_input or "").strip()
    if not raw:
        raise ValueError("Scope is required (e.g., shared/preferences or project/<name>).")
    shared_map = {
        "shared/preferences": ("shared/preferences", "preference", SCOPE_LABELS["shared/preferences"]),
        "preferences": ("shared/preferences", "preference", SCOPE_LABELS["shared/preferences"]),
        "preference": ("shared/preferences", "preference", SCOPE_LABELS["shared/preferences"]),
        "个人偏好": ("shared/preferences", "preference", SCOPE_LABELS["shared/preferences"]),
        "shared/methods": ("shared/methods", "method", SCOPE_LABELS["shared/methods"]),
        "methods": ("shared/methods", "method", SCOPE_LABELS["shared/methods"]),
        "method": ("shared/methods", "method", SCOPE_LABELS["shared/methods"]),
        "通用方法": ("shared/methods", "method", SCOPE_LABELS["shared/methods"]),
        "shared/domain": ("shared/domain", "domain", SCOPE_LABELS["shared/domain"]),
        "domain": ("shared/domain", "domain", SCOPE_LABELS["shared/domain"]),
        "领域知识": ("shared/domain", "domain", SCOPE_LABELS["shared/domain"]),
    }
    if raw.casefold() in shared_map:
        return shared_map[raw.casefold()]
    if raw in shared_map:
        return shared_map[raw]

    if raw.startswith("project/new:"):
        title = raw.split("project/new:", 1)[1].strip()
        if not title:
            raise ValueError("New project name cannot be empty.")
        existing = reader.resolve_project(title)
        if existing:
            return existing.scope, "decision", existing.title
        return f"project/new:{title}", "decision", title

    existing = reader.resolve_project(raw)
    if existing:
        return existing.scope, "decision", existing.title

    name = raw.split("/", 1)[1].strip() if raw.startswith("project/") else raw
    if not name:
        raise ValueError("Project name cannot be empty.")
    return f"project/new:{name}", "decision", name


def _parse_use_when(raw) -> list[str]:
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                loaded = json.loads(text)
                if isinstance(loaded, list):
                    return [str(x).strip() for x in loaded if str(x).strip()]
            except json.JSONDecodeError:
                pass
        items = [x.strip() for x in re.split(r"[,，\n]+", text) if x.strip()]
    else:
        items = []
    deduped = []
    for item in items:
        if item not in deduped:
            deduped.append(item)
    return deduped


def create_proposal(
    db: sqlite3.Connection,
    vault_path: str | Path | None,
    *,
    scope: str,
    title: str,
    body: str,
    effective_from: str = "",
    supersedes: str = "",
    quote: str = "",
    use_when: list[str] | str | None = None,
    client: str = "",
    path: str = "",
    offset: int = 0,
    dedup_key: str = "",
    source_type: str = "",
    trust: str = "",
) -> dict:
    """Create a pending proposal in workspace.sqlite3."""
    clean_title = (title or "").strip()
    clean_body = (body or "").strip()
    clean_quote = (quote or "").strip()
    eff_date = (effective_from or "").strip() or date.today().isoformat()
    if _parse_date(eff_date) is None:
        raise ValueError(f"Invalid effective_from date, expected YYYY-MM-DD: {eff_date}")

    norm_source_type = normalize_source_type(source_type, default="owner", strict=True)
    norm_trust = normalize_trust(trust, source_type=norm_source_type, default=None, strict=True)

    reader = VaultReader(resolve_vault(vault_path, read_fallback=False))
    norm_scope, kind, project_label = normalize_scope(scope, reader)

    target_id = (supersedes or "").strip()
    base_hash = ""
    if target_id:
        old_card = reader.cards.get(target_id)
        if not old_card:
            raise ValueError(f"Card to supersede not found: {target_id}")
        if old_card.scope != norm_scope:
            raise ValueError("Superseded card belongs to a different scope.")
        base_hash = hashlib.sha256(old_card.body.encode("utf-8")).hexdigest()[:10]

    triggers = _parse_use_when(use_when or [])
    if not triggers:
        triggers = [clean_title[:100]]

    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    pid = "prop-" + uuid.uuid4().hex[:12]
    clean_client = (client or "Agent").strip() or "Agent"

    clean_path = str(path or "").strip()
    clean_offset = max(0, int(offset or 0))
    clean_dedup = str(dedup_key or "").strip()

    validate_proposal_text(clean_title, clean_body, clean_quote, scope="\n".join((scope, norm_scope, project_label)),
                           use_when=triggers, client=clean_client)
    with db:
        db.execute(
            """
            INSERT INTO proposals(
                id, project, path, client, offset, quote, body, date, state,
                opinion, reviewer, target, base, title, scope, kind, effective_from, use_when,
                created_at, vault_path, dedup_key, source_type, trust
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                pid,
                project_label,
                clean_path,
                clean_client,
                clean_offset,
                clean_quote,
                clean_body,
                eff_date,
                "pending",
                "",
                "",
                target_id,
                base_hash,
                clean_title,
                norm_scope,
                kind,
                eff_date,
                json.dumps(triggers, ensure_ascii=False),
                now_iso,
                str(reader.vault),
                clean_dedup,
                norm_source_type,
                norm_trust,
            ),
        )
    return {
        "id": pid,
        "scope": norm_scope,
        "kind": kind,
        "project": project_label,
        "title": clean_title,
        "effective_from": eff_date,
        "target": target_id,
        "state": "pending",
        "client": clean_client,
        "source_type": norm_source_type,
        "trust": norm_trust,
    }


def pending_proposal(db: sqlite3.Connection, proposal_id: str, vault_path: str | Path | None):
    row = db.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
    if row and row["vault_path"] and row["vault_path"] != str(resolve_vault(vault_path, read_fallback=False)):
        raise ValueError("Proposal belongs to a different vault.")
    if not row or row["state"] not in PENDING_STATES:
        raise ValueError("Proposal state has changed; please refresh.")
    return row


def edit_proposal(
    db: sqlite3.Connection,
    vault_path: str | Path | None,
    *,
    proposal_id: str,
    scope: str,
    title: str,
    body: str,
    effective_from: str = "",
    supersedes: str = "",
    quote: str = "",
    use_when: list[str] | str | None = None,
    source_type: str | None = None,
    trust: str | None = None,
) -> dict:
    """Update a pending proposal in workspace.sqlite3."""
    row = pending_proposal(db, proposal_id, vault_path)
    row_dict = dict(row)
    clean_title = (title or "").strip()
    clean_body = (body or "").strip()
    clean_quote = (quote or "").strip()
    eff_date = (effective_from or "").strip() or row["effective_from"] or date.today().isoformat()
    if _parse_date(eff_date) is None:
        raise ValueError(f"Invalid effective_from date, expected YYYY-MM-DD: {eff_date}")

    existing_source_type = normalize_source_type(
        row_dict.get("source_type"), default="owner", strict=False
    )
    if source_type is None:
        norm_source_type = existing_source_type
    else:
        norm_source_type = normalize_source_type(source_type, default="owner", strict=True)

    existing_trust = normalize_trust(
        row_dict.get("trust"), source_type=existing_source_type, default="", strict=False
    )
    if trust is None:
        if norm_source_type == "external_ref" and not existing_trust:
            norm_trust = "summary"
        else:
            norm_trust = existing_trust
    else:
        norm_trust = normalize_trust(
            trust, source_type=norm_source_type, default=None, strict=True
        )

    reader = VaultReader(resolve_vault(vault_path, read_fallback=False))
    norm_scope, kind, project_label = normalize_scope(scope, reader)

    target_id = (supersedes or "").strip()
    base_hash = ""
    if target_id:
        old_card = reader.cards.get(target_id)
        if not old_card:
            raise ValueError(f"Card to supersede not found: {target_id}")
        if old_card.scope != norm_scope:
            raise ValueError("Superseded card belongs to a different scope.")
        base_hash = hashlib.sha256(old_card.body.encode("utf-8")).hexdigest()[:10]

    triggers = _parse_use_when(use_when or [])
    if not triggers:
        triggers = [clean_title[:100]]

    validate_proposal_text(clean_title, clean_body, clean_quote, scope="\n".join((scope, norm_scope, project_label)),
                           use_when=triggers, client=row["client"] or "")
    with db:
        db.execute(
            """
            UPDATE proposals
            SET project=?, title=?, body=?, quote=?, target=?, base=?, scope=?, kind=?,
                effective_from=?, date=?, use_when=?, source_type=?, trust=?,
                state='pending', opinion='', reviewer=''
            WHERE id=?
            """,
            (
                project_label,
                clean_title,
                clean_body,
                clean_quote,
                target_id,
                base_hash,
                norm_scope,
                kind,
                eff_date,
                eff_date,
                json.dumps(triggers, ensure_ascii=False),
                norm_source_type,
                norm_trust,
                proposal_id,
            ),
        )
    return {
        "id": proposal_id,
        "state": "pending",
        "source_type": norm_source_type,
        "trust": norm_trust,
    }


def ignore_proposal(db: sqlite3.Connection, proposal_id: str, vault_path: str | Path | None = None) -> None:
    pending_proposal(db, proposal_id, vault_path)
    with db:
        db.execute("UPDATE proposals SET state='ignored' WHERE id=?", (proposal_id,))


def list_proposals(db: sqlite3.Connection, reader: VaultReader) -> list[dict]:
    placeholders = ",".join("?" for _ in CLOSED_STATES)
    rows = db.execute(
        f"SELECT * FROM proposals WHERE state NOT IN ({placeholders}) "
        "AND vault_path IN (?, '') ORDER BY created_at DESC, date DESC, rowid DESC",
        (*CLOSED_STATES, str(reader.vault)),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        target_id = item.get("target") or ""
        old_card = reader.cards.get(target_id) if target_id else None
        scope = item.get("scope") or ""
        if not scope and item.get("project"):
            info = reader.resolve_project(item["project"])
            scope = info.scope if info else f"project/new:{item['project']}"
        item["scope"] = scope
        item["scope_label"] = (
            item["project"] if scope.startswith("project/new:") else reader.scope_label(scope)
        )
        item["effective_from"] = item.get("effective_from") or item.get("date") or date.today().isoformat()
        item["use_when"] = _parse_use_when(item.get("use_when") or "[]")
        item["before"] = old_card.body if old_card else ""
        item["before_summary"] = old_card.summary if old_card else ""
        item["title"] = item.get("title") or item["body"][:40]
        item["source"] = item.get("client") or "Manual"
        item["state"] = normalize_state(item.get("state", "pending"))
        item["source_type"] = normalize_source_type(
            item.get("source_type"), default="owner", strict=False
        )
        item["trust"] = normalize_trust(
            item.get("trust"), source_type=item["source_type"], default="", strict=False
        )
        out.append(item)
    return out


def _make_project_id(title: str, existing_ids: set[str]) -> str:
    ascii_slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")
    ascii_slug = ascii_slug[:32]
    if ascii_slug and len(ascii_slug) >= 2 and ascii_slug not in existing_ids:
        return ascii_slug
    digest = hashlib.sha256(title.strip().encode("utf-8")).hexdigest()[:16]
    candidate = f"p-{digest}"
    idx = 1
    while candidate in existing_ids:
        candidate = f"p-{digest}-{idx}"
        idx += 1
    return candidate


def _project_index(reader: VaultReader, index_path: Path) -> str:
    if index_path.name == "项目索引.md":
        lines = ["# 项目索引", "", "由库内项目首页生成。打开项目即可查看现行和历史记忆。", ""]
    else:
        lines = ["# Projects", "", "Auto-generated from project START.md files.", ""]
    for pid, info in sorted(
        reader.projects.items(), key=lambda kv: (kv[1].title.casefold(), kv[0])
    ):
        safe_title = re.sub(r"([\\\[\]])", r"\\\1", " ".join(info.title.splitlines()))
        lines.append(f"- [{safe_title}](projects/{pid}/START.md)")
    return "\n".join(lines) + "\n"


def _append_project_card_link(text: str, summary: str, card_id: str) -> str:
    target_link = f"{card_id}.md"
    if target_link in text:
        return text
    meta, body = parse_frontmatter(text)
    safe_label = re.sub(r"([\\\[\]])", r"\\\1", " ".join(summary.splitlines()))
    bullet = f"- [{safe_label}]({target_link})"
    lines = body.splitlines() if body else []
    insert_at = len(lines)
    for idx, line in enumerate(lines):
        if "SOURCES.md" in line or "来源记录.md" in line:
            insert_at = idx
            break
    lines.insert(insert_at, bullet)
    if insert_at + 1 < len(lines) and lines[insert_at + 1].strip():
        lines.insert(insert_at + 1, "")
    new_body = "\n".join(lines).strip()
    return dump_frontmatter(meta, new_body)


def _append_evidence_event(
    existing: str,
    evidence_path: Path,
    *,
    event_id: str,
    project: str,
    at: str,
    actor: str,
    text: str,
    location: str,
) -> str:
    row = json.dumps(
        {
            "event_id": event_id,
            "project": project,
            "at": at,
            "actor": actor,
            "synthetic": False,
            "location": location,
            "text": text,
        },
        ensure_ascii=False,
    )
    if not existing:
        header = (
            "# 来源记录\n\n通过事件 ID 查找正式记忆的原话和来源。\n\n```jsonl\n"
            if evidence_path.name == "来源记录.md"
            else "# Sources\n\nTrace published memory cards back to original quotes and events.\n\n```jsonl\n"
        )
        return header + row + "\n```\n"

    head, fence, rest = existing.partition("\n```jsonl\n")
    if fence:
        if rest.startswith("```"):
            jsonl_body, end_fence, tail = "", "\n```", rest[3:]
        elif "\n```" in rest:
            jsonl_body, end_fence, tail = rest.partition("\n```")
        else:
            jsonl_body, end_fence, tail = rest, "\n```", "\n"
        prefix = jsonl_body.rstrip("\n")
        updated_body = (prefix + "\n" + row) if prefix else row
        return head + fence + updated_body + end_fence + tail
    suffix = "" if existing.endswith("\n") else "\n"
    return existing + suffix + "\n```jsonl\n" + row + "\n```\n"


def _generate_card_id(scope: str, kind: str, title: str, body: str, proposal_id: str, existing_ids: set[str]) -> str:
    seed = f"{scope}|{kind}|{title}|{body}|{proposal_id}".encode("utf-8")
    digest = hashlib.sha256(seed).hexdigest()[:12]
    if scope.startswith("project/"):
        pid = scope.split("/", 1)[1]
        prefix = f"d-{pid}-"
    elif kind == "preference" or scope == "shared/preferences":
        prefix = "p-"
    elif kind == "method" or scope == "shared/methods":
        prefix = "m-"
    else:
        prefix = "k-"
    candidate = prefix + digest
    idx = 1
    while candidate in existing_ids:
        candidate = f"{prefix}{digest}-{idx}"
        idx += 1
    return candidate


def publish_proposals(
    db: sqlite3.Connection,
    vault_path: str | Path | None,
    proposal_ids: list[str],
) -> dict:
    """Publish one or more pending proposals directly into the Vault and commit to Git."""
    if not proposal_ids or len(set(proposal_ids)) != len(proposal_ids):
        raise ValueError("Select at least one pending proposal to publish.")

    vault = resolve_vault(vault_path, read_fallback=False)
    reader = VaultReader(vault)
    existing_ids = set(reader.cards)
    targets: set[str] = set()
    planned: dict[Path, str] = {}
    published_cards: list[dict] = []
    new_project_created = False

    def current_text(path: Path) -> str:
        if path in planned:
            return planned[path]
        return path.read_text(encoding="utf-8") if path.exists() else ""

    for pid_key in proposal_ids:
        p = dict(pending_proposal(db, pid_key, vault))
        title = (p.get("title") or p["body"][:40]).strip()
        body = p["body"].strip()
        quote = (p.get("quote") or "").strip()
        raw_scope = p.get("scope") or (
            f"project/{p['project']}" if p.get("project") else ""
        )
        triggers = _parse_use_when(p.get("use_when") or "[]") or [title[:100]]
        validate_proposal_text(title, body, quote, scope=raw_scope, use_when=triggers, client=p.get("client") or "")
        norm_scope, kind, proj_title = normalize_scope(raw_scope, reader)

        eff_from = (p.get("effective_from") or p.get("date") or date.today().isoformat()).strip()
        if _parse_date(eff_from) is None:
            raise ValueError(f"Invalid effective_from date: {eff_from}")

        if norm_scope.startswith("project/new:"):
            project_name = norm_scope.split("project/new:", 1)[1].strip()
            proj_id = _make_project_id(project_name, set(reader.projects))
            start_path = vault_child(vault, vault / "projects" / proj_id / "START.md")
            meta = {"project_id": proj_id, "title": project_name, "aliases": [project_name], "paths": []}
            project_body = f"# {project_name}\n\n[Sources](../../{_vault_sources_file(vault).name})"
            planned[start_path] = dump_frontmatter(meta, project_body)
            reader.projects[proj_id] = ProjectInfo(proj_id, project_name, start_path=start_path)
            norm_scope = f"project/{proj_id}"
            new_project_created = True

        new_id = _generate_card_id(norm_scope, kind, title, body, p["id"], existing_ids)
        existing_ids.add(new_id)

        target_id = (p.get("target") or "").strip()
        supersedes_list: list[str] = []
        subj = ""
        if target_id:
            old_card = reader.cards.get(target_id)
            if not old_card:
                raise ValueError(f"Card to supersede not found: {target_id}")
            if old_card.scope != norm_scope:
                raise ValueError("Superseded card belongs to a different scope.")
            if old_card.status != "active":
                raise ValueError("Only an active card may be superseded.")
            if target_id in targets:
                raise ValueError("Multiple drafts supersede the same target card.")
            targets.add(target_id)
            if p["base"] and hashlib.sha256(old_card.body.encode("utf-8")).hexdigest()[:10] != p["base"]:
                raise ValueError("Target card changed since draft creation; please review and update the draft.")
            supersedes_list.append(target_id)
            subj = old_card.subject_key

            old_meta = dict(old_card.meta)
            old_meta["status"] = "superseded"
            old_meta["superseded_by"] = new_id
            old_from = _parse_date(old_card.effective_from)
            new_from = _parse_date(eff_from)
            if old_from and new_from and new_from > old_from:
                old_meta["effective_until"] = (new_from - timedelta(days=1)).isoformat()
            else:
                old_meta["effective_until"] = eff_from
            planned[vault_child(vault, old_card.path)] = dump_frontmatter(old_meta, old_card.body)

        if not subj:
            scope_key = norm_scope.split("/", 1)[1] if norm_scope.startswith("project/") else norm_scope
            subj = subject_key(scope_key, title)

        source_refs: list[str] = []
        if quote:
            event_id = f"ev-{p['id']}"
            ev_proj = norm_scope.split("/", 1)[1] if norm_scope.startswith("project/") else norm_scope
            ev_path = vault_child(vault, _vault_sources_file(vault))
            planned[ev_path] = _append_evidence_event(
                current_text(ev_path), ev_path,
                event_id=event_id,
                project=ev_proj,
                at=eff_from,
                actor=p.get("client") or "owner",
                text=quote,
                location=f"MemoryS / {p.get('client') or 'manual'}",
            )
            source_refs.append(f"event:{event_id}")

        prop_source_type = normalize_source_type(
            p.get("source_type"), default="owner", strict=False
        )
        prop_trust = normalize_trust(
            p.get("trust"), source_type=prop_source_type, default=None, strict=False
        )

        card_meta: dict = {
            "id": new_id,
            "kind": kind,
            "scope": norm_scope,
            "status": "active",
            "basis": "owner_confirmed",
            "source_type": prop_source_type,
            "trust": prop_trust,
            "summary": title,
            "use_when": triggers,
            "effective_from": eff_from,
            "subject_key": subj,
        }
        if supersedes_list:
            card_meta["supersedes"] = supersedes_list
        if source_refs:
            card_meta["source_refs"] = source_refs

        if norm_scope.startswith("project/"):
            proj_id = norm_scope.split("/", 1)[1]
            start_path = vault_child(vault, reader.projects[proj_id].start_path)
            card_dir = start_path.parent
            planned[start_path] = _append_project_card_link(current_text(start_path), title, new_id)
        else:
            card_dir = vault / "notes" / norm_scope.split("/", 1)[1]
        card_path = vault_child(vault, card_dir / f"{new_id}.md")
        if card_path.exists() or card_path in planned:
            raise ValueError(f"Card file already exists: {card_path}")
        planned[card_path] = dump_frontmatter(card_meta, body)

        published_cards.append(
            {
                "id": new_id,
                "summary": title,
                "scope": norm_scope,
                "proposal_id": p["id"],
                "source_type": prop_source_type,
                "trust": prop_trust,
            }
        )

    if new_project_created:
        index_path = vault_child(vault, _vault_index_file(vault))
        planned[index_path] = _project_index(reader, index_path)

    summary_names = ", ".join(f"{c['summary']} ({c['id']})" for c in published_cards)
    commit_msg = f"memorys: publish {summary_names}"
    originals = {path: path.read_bytes() if path.exists() else None for path in planned}
    attempted = []
    created_dirs = []
    try:
        for path, content in planned.items():
            missing = []
            parent = path.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir()
                created_dirs.append(directory)
            attempted.append(path)
            path.write_text(content, encoding="utf-8")
        commit_hash = commit_vault_files(vault, list(planned), commit_msg)
    except BaseException:
        for path in reversed(attempted):
            if originals[path] is None:
                path.unlink(missing_ok=True)
            elif not path.exists() or path.read_bytes() != originals[path]:
                path.write_bytes(originals[path])
        for directory in reversed(created_dirs):
            directory.rmdir()
        raise

    with db:
        for item in published_cards:
            db.execute(
                "UPDATE proposals SET state='published', scope=? WHERE id=?",
                (item["scope"], item["proposal_id"]),
            )

    return {
        "revision": commit_hash[:10],
        "count": len(published_cards),
        "cards": published_cards,
    }


def archive_card(vault_path: str | Path | None, card_id: str) -> dict:
    """Mark an active card as archived and commit to Git immediately."""
    vault = resolve_vault(vault_path, read_fallback=False)
    reader = VaultReader(vault)
    card = reader.cards.get((card_id or "").strip())
    if not card:
        raise ValueError(f"Memory card not found: {card_id}")
    if card.status == "archived":
        raise ValueError("Memory card is already archived.")
    meta = dict(card.meta)
    meta["status"] = "archived"
    vault_child(vault, card.path).write_text(dump_frontmatter(meta, card.body), encoding="utf-8")
    commit_hash = commit_vault_files(
        vault, [card.path], f"memorys: archive {card.summary} ({card.card_id})"
    )
    return {"id": card.card_id, "status": "archived", "revision": commit_hash[:10]}


def mark_card_reviewed(
    vault_path: str | Path | None,
    card_id: str,
    reviewed_at: str = "",
) -> dict:
    """Update a card's reviewed_at frontmatter date (default today) and commit to Git."""
    review_day = (reviewed_at or "").strip() or date.today().isoformat()
    if _parse_date(review_day) is None:
        raise ValueError(f"Invalid reviewed_at date, expected YYYY-MM-DD: {review_day}")
    vault = resolve_vault(vault_path, read_fallback=False)
    reader = VaultReader(vault)
    card = reader.cards.get((card_id or "").strip())
    if not card:
        raise ValueError(f"Memory card not found: {card_id}")
    meta = dict(card.meta)
    meta["reviewed_at"] = review_day
    card_file = vault_child(vault, card.path)
    original_bytes = card_file.read_bytes()
    try:
        card_file.write_text(dump_frontmatter(meta, card.body), encoding="utf-8")
        commit_hash = commit_vault_files(
            vault, [card_file], f"memorys: mark reviewed {card.summary} ({card.card_id})"
        )
    except BaseException:
        if not card_file.exists() or card_file.read_bytes() != original_bytes:
            card_file.write_bytes(original_bytes)
        raise
    return {
        "id": card.card_id,
        "reviewed_at": review_day,
        "revision": commit_hash[:10],
    }


def update_project_meta(
    vault_path: str | Path | None,
    project_id: str,
    aliases: list[str] | str,
    paths: list[str] | str | None = None,
) -> dict:
    """Update a project's START.md aliases (and optionally local paths) and commit to Git."""
    vault = resolve_vault(vault_path, read_fallback=False)
    reader = VaultReader(vault)
    validate_project_id(project_id)
    info = reader.resolve_project(project_id)
    if not info:
        raise ValueError(f"Project not found: {project_id}")

    raw_meta, body = parse_frontmatter(info.start_path.read_text(encoding="utf-8"))
    clean_aliases = _parse_use_when(aliases)
    if paths is None:
        dedup_paths = list(info.paths)
    else:
        if isinstance(paths, str):
            clean_paths = [p.strip() for p in paths.splitlines() if p.strip()]
        else:
            clean_paths = [str(p).strip() for p in paths if str(p).strip()]
        dedup_paths = []
        for p in clean_paths:
            if p not in dedup_paths:
                dedup_paths.append(p)

    meta = {
        "project_id": info.project_id,
        "title": info.title,
        "aliases": clean_aliases,
        "paths": dedup_paths,
    }
    for k, v in raw_meta.items():
        if k not in meta:
            meta[k] = v

    vault_child(vault, info.start_path).write_text(dump_frontmatter(meta, body), encoding="utf-8")
    commit_hash = commit_vault_files(
        vault, [info.start_path], f"memorys: update project {info.title} ({info.project_id})"
    )
    return {
        "project_id": info.project_id,
        "title": info.title,
        "aliases": clean_aliases,
        "paths": dedup_paths,
        "revision": commit_hash[:10],
    }
