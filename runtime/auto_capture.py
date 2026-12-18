"""Pure-stdlib Auto-Capture MVP engine for MemoryS.

Watches read-only Codex, Claude Code, and Antigravity JSONL session logs,
applies pre-LLM opt-out filtering and secret redaction, runs deterministic L1
signal filtering, and optionally invokes an OpenAI-compatible model (L2) to
distill durable memory proposals into workspace.sqlite3.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

if __package__:
    from .memory_reader import (
        SCOPE_LABELS,
        VaultReader,
        _norm_token,
        _parse_date,
        _tokenize,
        normalize_source_type,
        normalize_trust,
    )
    from . import memory_store as store
else:  # Flat service directory in the native app bundle
    from memory_reader import (
        SCOPE_LABELS,
        VaultReader,
        _norm_token,
        _parse_date,
        _tokenize,
        normalize_source_type,
        normalize_trust,
    )
    import memory_store as store


SUPPORTED_CLIENTS = ("codex", "claude", "antigravity")

CLIENT_DISPLAY_LABELS = {
    "codex": "Auto-Capture · Codex",
    "claude": "Auto-Capture · Claude Code",
    "antigravity": "Auto-Capture · Antigravity",
}

MISSING_KEY_ERROR = (
    "Model API Key is not configured. Set up the optional AI model in Connections & Settings or pass --l1-only."
)

LOCAL_HTTP_HOSTS = {"localhost", "127.0.0.1", "::1"}

GENERIC_DIR_NAMES = {
    "",
    "/",
    "tmp",
    "private",
    "var",
    "users",
    "home",
    "desktop",
    "downloads",
    "documents",
    "_inbox",
    "inbox",
    "skills",
    "skillshare",
    "config",
    ".config",
    ".codex",
    ".claude",
    ".gemini",
    "projects",
    "workspace",
    "workspaces",
}

# Pre-LLM Opt-Out / Do-Not-Record gate (drops entire exchange window before L1/L2)
OPT_OUT_PATTERN = re.compile(
    r"不要记录|别记录|别记|禁止外发|不要外发|禁止记录|不要写进记忆|不要写入记忆|禁止写入记忆"
    r"|不要保存|不可记录|私密勿存|保密|不要存|别存进记忆|勿记"
    r"|do\s+not\s+remember|don['’]t\s+remember|don['’]t\s+save(?:\s+to\s+memory)?"
    r"|do\s+not\s+save(?:\s+to\s+memory)?|do\s+not\s+record|don['’]t\s+record"
    r"|never\s+remember|never\s+store\s+this|keep\s+this\s+private",
    re.IGNORECASE,
)

RETROSPECTIVE_OPT_OUT_PATTERN = re.compile(
    r"刚才|上面|前面|这段|以上|上一条|刚刚|previous|above|that\s+last",
    re.IGNORECASE,
)

# Pre-LLM secret/credential redaction patterns (superset of memory_store.SECRET_PATTERNS)
_STANDALONE_SECRET_PATTERNS = [
    # Complete multiline PEM private key block (restricted to PEM header/base64 lines so it never bridges across prose)
    re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP |ENCRYPTED )?PRIVATE KEY-----"
        r"(?:[ \t]+[A-Za-z0-9+/=]{8,})?"
        r"(?:[ \t]*\r?\n(?:(?:Proc-Type|DEK-Info|Comment|Version):[^\n]*|[ \t]*[A-Za-z0-9+/=]{4,128}[ \t]*|[ \t]*))*"
        r"[ \t]*\r?\n?[ \t]*-----END (?:RSA |EC |OPENSSH |DSA |PGP |ENCRYPTED )?PRIVATE KEY-----"
    ),
    # Unclosed / truncated PEM private key (optional RFC 1421 headers + optional blank line + inline/multi-line Base64 body)
    re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP |ENCRYPTED )?PRIVATE KEY-----"
        r"(?:[ \t]+[A-Za-z0-9+/=]{8,})?"
        r"(?:(?:[ \t]*\r?\n(?:Proc-Type|DEK-Info|Comment|Version):[^\n]*)+(?:[ \t]*\r?\n)?)?"
        r"(?:[ \t]*\r?\n[ \t]*[A-Za-z0-9+/=]{4,128}[ \t]*)*"
    ),
    # OpenAI / DeepSeek / Anthropic / Stripe sk- keys (ASCII boundaries so CJK-adjacent keys match)
    re.compile(r"(?<![A-Za-z0-9_])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"),
    # Stripe sk_live_ / sk_test_ keys
    re.compile(r"(?<![A-Za-z0-9_])sk_(?:live|test)_[A-Za-z0-9]{16,}"),
    # Google API keys
    re.compile(r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{32,}(?![A-Za-z0-9_-])"),
    # GitHub tokens
    re.compile(r"(?<![A-Za-z0-9_])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"),
    # AWS access keys
    re.compile(r"(?<![A-Za-z0-9_])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_])"),
    # Slack tokens
    re.compile(r"(?<![A-Za-z0-9_])xox[baprs]-[A-Za-z0-9-]{10,}"),
    # Feishu / Lark credentials
    re.compile(r"(?<![A-Za-z0-9_])(?:cli_[a-f0-9]{16,}|t-[a-z0-9]{20,}|u-[a-z0-9]{20,})(?![A-Za-z0-9_])"),
    # Case-insensitive Bearer tokens
    re.compile(r"(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
    # JWTs
    re.compile(
        r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])"
    ),
]

_URL_BASIC_AUTH_PATTERN = re.compile(r"(?<=://)[^\s/@:]+:[^\s/@]+@")

_ASSIGNMENT_KEYS = (
    r"(?:api[_-]?key|secret[_-]?key|app[_-]?secret|client[_-]?secret|"
    r"access[_-]?token|refresh[_-]?token|auth[_-]?token|private[_-]?key|"
    r"password|passwd|secret|token)"
)

_QUOTED_DOUBLE_SECRET_PATTERN = re.compile(
    rf'(?<![A-Za-z0-9_])({_ASSIGNMENT_KEYS}["\']?\s*[:=]\s*")'
    r'(?!\[REDACTED\])([^"\r\n]{8,})(")',
    re.IGNORECASE,
)

_QUOTED_SINGLE_SECRET_PATTERN = re.compile(
    rf"(?<![A-Za-z0-9_])({_ASSIGNMENT_KEYS}[\"']?\s*[:=]\s*')"
    r"(?!\[REDACTED\])([^'\r\n]{8,})(')",
    re.IGNORECASE,
)

_UNQUOTED_ASSIGNMENT_SECRET_PATTERN = re.compile(
    rf"(?<![A-Za-z0-9_])({_ASSIGNMENT_KEYS}['\"]?\s*[:=]\s*)"
    r"(?!\[REDACTED\]|['\"])([^\s,;'\"<>)}\]\u3000-\u9fff\uff00-\uffef]{8,})",
    re.IGNORECASE,
)

# L1 Deterministic signal markers (0 tokens, EN + ZH)
L1_TIER1_ZH = (
    "以后", "默认", "规范", "口径", "改为", "统一", "不要再", "别再",
    "记住", "规则", "约束", "命名", "约定", "原则", "偏好", "必须",
    "禁止", "标准", "切记", "一律", "不允许", "只允许", "改用", "废弃",
    "写进记忆", "写入记忆", "写进本地", "不再使用", "固定为", "长期有效",
)

L1_TIER2_ZH = (
    "审批", "流程", "定义", "规定", "生效", "风格", "习惯", "格式",
    "前缀", "后缀", "编号", "策略", "底线",
)

L1_TIER1_EN = (
    "from now on",
    "always use",
    "never use",
    "by default",
    "convention",
    "standard",
    "remember",
    "must always",
    "must never",
    "going forward",
    "prefer",
    "do not use",
    "don't use",
    "rule:",
    "naming convention",
)

L1_TIER2_EN = (
    "policy",
    "workflow",
    "deprecated",
    "effective from",
    "naming",
    "rule",
)

L1_CORRECTION_PATTERNS = [
    re.compile(r"以后.{0,12}(?:都|请|统一|默认|必须|不要|用|按|走|改)"),
    re.compile(r"(?:不要|别)再.{1,20}"),
    re.compile(r"(?:记住|切记)[：:，,]?"),
    re.compile(r"不对[，,。]?\s*(?:应该|改为|改成|是)"),
    re.compile(r"不是.{1,18}而是"),
    re.compile(r"(?:从现在起|今后|往后).{1,20}"),
    re.compile(r"\b(?:from now on|going forward|always use|never use)\b", re.IGNORECASE),
]

_CODE_FENCE_RE = re.compile(r"```[^\n]*\n[\s\S]*?```")
_DATA_URI_RE = re.compile(r"data:[a-zA-Z0-9/+.-]+;base64,[A-Za-z0-9+/=]{40,}")
_XML_STRIP_BLOCKS = [
    re.compile(r"<system-reminder>[\s\S]*?</system-reminder>", re.IGNORECASE),
    re.compile(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", re.IGNORECASE),
    re.compile(r"<EPHEMERAL_MESSAGE>[\s\S]*?</EPHEMERAL_MESSAGE>", re.IGNORECASE),
    re.compile(r"<MEMORY_CONTEXT>[\s\S]*?</MEMORY_CONTEXT>", re.IGNORECASE),
    re.compile(r"<SYSTEM_MESSAGE>[\s\S]*?</SYSTEM_MESSAGE>", re.IGNORECASE),
    re.compile(r"<environment_context>[\s\S]*?</environment_context>", re.IGNORECASE),
    re.compile(r"<permissions instructions>[\s\S]*?</permissions instructions>", re.IGNORECASE),
    re.compile(r"<collaboration_mode>[\s\S]*?</collaboration_mode>", re.IGNORECASE),
    re.compile(r"<command-message>[\s\S]*?</command-message>", re.IGNORECASE),
    re.compile(r"<command-name>[\s\S]*?</command-name>", re.IGNORECASE),
    re.compile(r"<command-args>[\s\S]*?</command-args>", re.IGNORECASE),
    re.compile(r"<local-command-stdout>[\s\S]*?</local-command-stdout>", re.IGNORECASE),
    re.compile(r"<local-command-caveat>[\s\S]*?</local-command-caveat>", re.IGNORECASE),
    re.compile(r"<ide_opened_file>[\s\S]*?</ide_opened_file>", re.IGNORECASE),
    re.compile(r"<ide_selection>[\s\S]*?</ide_selection>", re.IGNORECASE),
    re.compile(r"</?image(?:\s[^>]*)?>", re.IGNORECASE),
    re.compile(r"</?pasted_content(?:\s[^>]*)?>", re.IGNORECASE),
]
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.IGNORECASE)
_DATE_AFTER_RE = re.compile(r"(?:\d+\s*[年月日号]|今天|明天|昨天|本周|本月|上月)及?以后")

_CODEX_SKIP_PREFIXES = (
    "# AGENTS.md instructions",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<turn_aborted>",
    "<user_instructions>",
    "<app-context>",
    "<MEMORY_CONTEXT>",
    "<image name=",
)

_DEDUP_STRIP_RE = re.compile(r"[\s\-_—·.,，。:：;；!?！？()（）\[\]【】\"'“”‘’`]+")
_DEDUP_PREFIX_RE = re.compile(r"^(?:rule|convention|preference|standard|note|规则|规范|约定|原则|偏好|口径|标准|注意)[：:\s]*", re.IGNORECASE)

_EXTERNAL_REF_PATTERN = re.compile(
    r"https?://|"
    r"\b(?:external\s+ref(?:erence)?|third[- ]party|blog\s*post|blog|article|whitepaper|"
    r"official\s+docs?|documentation|according\s+to|best\s+practices?\s+from|"
    r"summar(?:y|ized)\s+(?:of|from)|excerpt\s+from|paper|tutorial|handbook|reference\s+guide)\b|"
    r"文章|博客|公众号|参考资料|外部参考|第三方|官方文档|白皮书|论文|研报|教程|摘录|原文|"
    r"总结自|最佳实践参考|业界经验|看到一篇|分享一篇|转载|外部文档|参考文章",
    re.IGNORECASE,
)

_OWNER_ADOPTION_PATTERN = re.compile(
    r"\b(?:from\s+now\s+on|going\s+forward|always\s+use|never\s+use|we\s+must|we\s+will|"
    r"our\s+(?:rule|standard|convention|policy)|adopt\s+this)\b|"
    r"以后|从现在起|今后|往后|统一按|我们规定|默认采用|固定为|必须按|一律|改用|不再使用",
    re.IGNORECASE,
)


def _classify_candidate_provenance(
    cand: dict,
    resolved_scope: str,
    title: str,
    body: str,
    quote: str,
    user_text: str,
    assistant_text: str,
    dialogue_text: str,
) -> tuple[str, str]:
    """Deterministically tag external articles, third-party refs, and AI summaries."""
    raw_st = normalize_source_type(cand.get("source_type"), default="owner", strict=False)
    raw_tr = normalize_trust(cand.get("trust"), source_type=raw_st, default="", strict=False)

    quote_in_user = _is_quote_grounded(quote, user_text)
    quote_in_assistant = _is_quote_grounded(quote, assistant_text)
    assistant_only_quote = quote_in_assistant and not quote_in_user

    cand_text = f"{title}\n{body}\n{quote}"
    cand_has_ext = bool(_EXTERNAL_REF_PATTERN.search(cand_text))
    dialogue_has_ext = bool(_EXTERNAL_REF_PATTERN.search(dialogue_text))
    user_explicit_adopt = bool(quote_in_user and _OWNER_ADOPTION_PATTERN.search(quote))

    if raw_st == "external_ref" or cand_has_ext:
        return "external_ref", "summary"

    if assistant_only_quote:
        if resolved_scope in {"shared/domain", "shared/methods"} or dialogue_has_ext:
            return "external_ref", "summary"
        return raw_st, "summary"

    if resolved_scope in {"shared/domain", "shared/methods"} and dialogue_has_ext and not user_explicit_adopt:
        return "external_ref", "summary"

    final_trust = raw_tr or ("summary" if raw_st == "external_ref" else "verbatim")
    return raw_st, final_trust


@dataclass
class Turn:
    role: str  # "user" | "assistant"
    text: str
    offset: int
    timestamp: str = ""


@dataclass
class ParsedSession:
    client: str
    session_id: str
    source_path: Path
    cwd: str = ""
    turns: list[Turn] = field(default_factory=list)
    start_offset: int = 0
    end_offset: int = 0
    mtime: float = 0.0
    is_subagent: bool = False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _default_source_roots() -> dict[str, Path]:
    home = Path.home()
    codex_home = Path(os.environ["CODEX_HOME"]).expanduser() if os.environ.get("CODEX_HOME") else home / ".codex"
    return {
        "codex": codex_home / "sessions",
        "claude": home / ".claude" / "projects",
        "antigravity": home / ".gemini" / "antigravity" / "brain",
    }


def _clean_text(text: str, *, max_chars: int = 2400) -> str:
    """Strip huge code blocks, data URIs, and excess blank lines while keeping concise examples."""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n")
    cleaned = _DATA_URI_RE.sub("[data-uri omitted]", cleaned)

    def _shrink_fence(match: re.Match) -> str:
        block = match.group(0)
        if len(block) > 600 or block.count("\n") > 12:
            return "[code block omitted]"
        return block

    cleaned = _CODE_FENCE_RE.sub(_shrink_fence, cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "…"
    return cleaned


def _strip_xml_wrappers(text: str) -> str:
    out = text or ""
    for pat in _XML_STRIP_BLOCKS:
        out = pat.sub("", out)
    return out.strip()


def sanitize_text(text: str) -> tuple[str, int]:
    """Redact credentials, API keys, JWTs, PEM blocks, URL basic-auth, and assignments."""
    if not text:
        return "", 0
    redacted_count = 0
    out = text
    for pat in _STANDALONE_SECRET_PATTERNS:
        out, n = pat.subn("[REDACTED]", out)
        redacted_count += n
    out, n = _URL_BASIC_AUTH_PATTERN.subn("[REDACTED]@", out)
    redacted_count += n
    out, n = _QUOTED_DOUBLE_SECRET_PATTERN.subn(r"\1[REDACTED]\3", out)
    redacted_count += n
    out, n = _QUOTED_SINGLE_SECRET_PATTERN.subn(r"\1[REDACTED]\3", out)
    redacted_count += n
    out, n = _UNQUOTED_ASSIGNMENT_SECRET_PATTERN.subn(r"\1[REDACTED]", out)
    redacted_count += n
    return out, redacted_count


def sanitize_turns(turns: list[Turn]) -> tuple[list[Turn], int, int]:
    """Apply mandatory pre-LLM opt-out dropping and secret redaction BEFORE truncation.

    Returns (sanitized_turns, redacted_segments, dropped_windows).
    """
    windows: list[list[Turn]] = []
    for turn in turns:
        if turn.role == "user" or not windows:
            windows.append([turn])
        else:
            windows[-1].append(turn)

    drop_indices: set[int] = set()
    for idx, win in enumerate(windows):
        win_text = "\n".join(t.text for t in win)
        if OPT_OUT_PATTERN.search(win_text):
            drop_indices.add(idx)
            if idx > 0 and RETROSPECTIVE_OPT_OUT_PATTERN.search(win_text):
                drop_indices.add(idx - 1)

    sanitized: list[Turn] = []
    redacted_segments = 0
    for idx, win in enumerate(windows):
        if idx in drop_indices:
            continue
        for turn in win:
            redacted_txt, count = sanitize_text(turn.text)
            redacted_segments += count
            max_chars = 2400 if turn.role == "user" else 2000
            clean_txt = _clean_text(redacted_txt, max_chars=max_chars)
            if clean_txt.strip():
                sanitized.append(
                    Turn(
                        role=turn.role,
                        text=clean_txt,
                        offset=turn.offset,
                        timestamp=turn.timestamp,
                    )
                )
    return sanitized, redacted_segments, len(drop_indices)


def _read_jsonl_incremental(path: Path, start_offset: int) -> tuple[list[tuple[int, dict]], int]:
    """Read JSONL objects starting at byte offset; never advance past a trailing partial line."""
    records: list[tuple[int, dict]] = []
    safe_offset = max(0, int(start_offset))
    with path.open("rb") as handle:
        handle.seek(safe_offset)
        while True:
            line_start = handle.tell()
            raw_line = handle.readline()
            if not raw_line:
                break
            line_end = handle.tell()
            stripped = raw_line.strip()
            if not stripped:
                safe_offset = line_end
                continue
            try:
                obj = json.loads(stripped.decode("utf-8", errors="replace"))
            except ValueError:
                if not raw_line.endswith(b"\n"):
                    break
                safe_offset = line_end
                continue
            safe_offset = line_end
            if isinstance(obj, dict):
                records.append((line_start, obj))
    return records, safe_offset


def _peek_header_records(path: Path, max_bytes: int = 131072, max_lines: int = 40) -> list[dict]:
    """Read initial JSONL records for session metadata when resuming from a non-zero offset."""
    out: list[dict] = []
    try:
        with path.open("rb") as handle:
            read_bytes = 0
            for _ in range(max_lines):
                raw = handle.readline()
                if not raw:
                    break
                read_bytes += len(raw)
                stripped = raw.strip()
                if stripped:
                    try:
                        obj = json.loads(stripped.decode("utf-8", errors="replace"))
                        if isinstance(obj, dict):
                            out.append(obj)
                    except ValueError:
                        pass
                if read_bytes >= max_bytes:
                    break
    except OSError:
        return []
    return out


def _extract_content_text(content, allowed_types: tuple[str, ...]) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                if item.strip():
                    parts.append(item)
            elif isinstance(item, dict):
                itype = str(item.get("type") or "")
                if itype in allowed_types:
                    txt = item.get("text")
                    if isinstance(txt, str) and txt.strip():
                        parts.append(txt)
        return "\n".join(parts)
    return ""


def _parse_codex_session(path: Path, start_offset: int, mtime: float) -> ParsedSession:
    session = ParsedSession(
        client="codex",
        session_id=path.stem,
        source_path=path,
        start_offset=start_offset,
        end_offset=start_offset,
        mtime=mtime,
    )

    if start_offset > 0:
        for obj in _peek_header_records(path):
            t = obj.get("type")
            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if t == "session_meta":
                if pl.get("id") or pl.get("session_id"):
                    session.session_id = str(pl.get("id") or pl.get("session_id"))
                if pl.get("cwd"):
                    session.cwd = str(pl["cwd"])
                if pl.get("parent_thread_id") or pl.get("agent_role"):
                    session.is_subagent = True
            elif t == "turn_context" and pl.get("cwd") and not session.cwd:
                session.cwd = str(pl["cwd"])

    records, end_offset = _read_jsonl_incremental(path, start_offset)
    session.end_offset = end_offset

    primary_turns: list[Turn] = []
    fallback_user_turns: list[Turn] = []
    fallback_assistant_turns: list[Turn] = []

    for line_offset, obj in records:
        rec_type = obj.get("type")
        ts = str(obj.get("timestamp") or "")
        pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

        if rec_type == "session_meta":
            if pl.get("id") or pl.get("session_id"):
                session.session_id = str(pl.get("id") or pl.get("session_id"))
            if pl.get("cwd"):
                session.cwd = str(pl["cwd"])
            if pl.get("parent_thread_id") or pl.get("agent_role"):
                session.is_subagent = True
            continue

        if rec_type == "turn_context":
            if pl.get("cwd"):
                session.cwd = str(pl["cwd"])
            continue

        if rec_type == "response_item" and pl.get("type") == "message":
            role = str(pl.get("role") or "")
            if role == "user":
                raw_parts = pl.get("content")
                if isinstance(raw_parts, list):
                    kept: list[str] = []
                    for part in raw_parts:
                        if isinstance(part, dict) and part.get("type") in ("input_text", "text"):
                            txt = str(part.get("text") or "").strip()
                            if txt and not txt.startswith(_CODEX_SKIP_PREFIXES):
                                kept.append(txt)
                    raw_text = "\n".join(kept)
                else:
                    raw_text = _extract_content_text(raw_parts, ("input_text", "text"))
                cleaned = _strip_xml_wrappers(raw_text).replace("\r\n", "\n").strip()
                if cleaned and not cleaned.startswith(_CODEX_SKIP_PREFIXES):
                    primary_turns.append(Turn("user", cleaned, line_offset, ts))
            elif role == "assistant":
                phase = pl.get("phase")
                if phase == "commentary":
                    continue
                raw_text = _extract_content_text(pl.get("content"), ("output_text", "text"))
                if raw_text.strip().startswith("::"):
                    continue
                cleaned = raw_text.replace("\r\n", "\n").strip()
                if cleaned:
                    primary_turns.append(Turn("assistant", cleaned, line_offset, ts))
            continue

        if rec_type == "event_msg":
            ev_type = pl.get("type")
            if ev_type == "user_message":
                txt = _strip_xml_wrappers(str(pl.get("message") or "")).replace("\r\n", "\n").strip()
                if txt and not txt.startswith(_CODEX_SKIP_PREFIXES):
                    fallback_user_turns.append(Turn("user", txt, line_offset, ts))
            elif ev_type == "item_completed":
                item = pl.get("item") if isinstance(pl.get("item"), dict) else {}
                if item.get("type") == "UserMessage":
                    raw_txt = _extract_content_text(item.get("content"), ("text", "input_text"))
                    txt = _strip_xml_wrappers(raw_txt).replace("\r\n", "\n").strip()
                    if txt and not txt.startswith(_CODEX_SKIP_PREFIXES):
                        fallback_user_turns.append(Turn("user", txt, line_offset, ts))
            elif ev_type == "agent_message":
                if pl.get("phase") != "commentary":
                    txt = str(pl.get("message") or "").replace("\r\n", "\n").strip()
                    if txt and not txt.startswith("::"):
                        fallback_assistant_turns.append(Turn("assistant", txt, line_offset, ts))
            elif ev_type == "task_complete":
                txt = str(pl.get("last_agent_message") or "").replace("\r\n", "\n").strip()
                if txt:
                    fallback_assistant_turns.append(Turn("assistant", txt, line_offset, ts))

    has_primary_user = any(t.role == "user" for t in primary_turns)
    has_primary_assistant = any(t.role == "assistant" for t in primary_turns)

    if has_primary_user:
        turns = list(primary_turns)
        if not has_primary_assistant and fallback_assistant_turns:
            turns.extend(fallback_assistant_turns)
            turns.sort(key=lambda t: t.offset)
        session.turns = turns
    else:
        combined = fallback_user_turns + fallback_assistant_turns
        combined.sort(key=lambda t: t.offset)
        session.turns = combined

    return session


def _parse_claude_session(path: Path, start_offset: int, mtime: float) -> ParsedSession:
    session = ParsedSession(
        client="claude",
        session_id=path.stem,
        source_path=path,
        start_offset=start_offset,
        end_offset=start_offset,
        mtime=mtime,
    )

    if start_offset > 0:
        for obj in _peek_header_records(path):
            if obj.get("sessionId"):
                session.session_id = str(obj["sessionId"])
            if obj.get("cwd"):
                session.cwd = str(obj["cwd"])
            att = obj.get("attachment")
            if isinstance(att, dict) and isinstance(att.get("snapshot"), dict):
                wd = att["snapshot"].get("workingDirectory")
                if wd and not session.cwd:
                    session.cwd = str(wd)

    records, end_offset = _read_jsonl_incremental(path, start_offset)
    session.end_offset = end_offset

    raw_turns: list[tuple[str, str, int, str, bool]] = []
    for line_offset, obj in records:
        if obj.get("sessionId"):
            session.session_id = str(obj["sessionId"])
        if obj.get("cwd"):
            session.cwd = str(obj["cwd"])
        att = obj.get("attachment")
        if isinstance(att, dict) and isinstance(att.get("snapshot"), dict):
            wd = att["snapshot"].get("workingDirectory")
            if wd:
                session.cwd = str(wd)

        if obj.get("isSidechain") is True or obj.get("isMeta") is True:
            continue

        rec_type = obj.get("type")
        ts = str(obj.get("timestamp") or "")
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        content = msg.get("content") if "content" in msg else obj.get("content")

        if rec_type == "user":
            raw_text = _extract_content_text(content, ("text",))
            cleaned = _strip_xml_wrappers(raw_text).replace("\r\n", "\n").strip()
            if not cleaned:
                continue
            if cleaned.startswith("Base directory for this skill:"):
                continue
            raw_turns.append(("user", cleaned, line_offset, ts, True))
        elif rec_type == "assistant":
            has_tool_use = False
            if isinstance(content, list):
                has_tool_use = any(
                    isinstance(b, dict) and b.get("type") in ("tool_use", "server_tool_use")
                    for b in content
                )
            raw_text = _extract_content_text(content, ("text",))
            cleaned = raw_text.replace("\r\n", "\n").strip()
            if cleaned:
                raw_turns.append(("assistant", cleaned, line_offset, ts, not has_tool_use))

    collapsed: list[Turn] = []
    pending_assistant: list[tuple[str, int, str, bool]] = []

    def _flush_assistant() -> None:
        if not pending_assistant:
            return
        finals = [item for item in pending_assistant if item[3]]
        chosen = finals[-1] if finals else pending_assistant[-1]
        collapsed.append(Turn("assistant", chosen[0], chosen[1], chosen[2]))
        pending_assistant.clear()

    for role, txt, off, ts, is_final in raw_turns:
        if role == "user":
            _flush_assistant()
            collapsed.append(Turn("user", txt, off, ts))
        else:
            pending_assistant.append((txt, off, ts, is_final))
    _flush_assistant()

    session.turns = collapsed
    return session


def _infer_antigravity_cwd(text: str) -> str:
    if not text:
        return ""
    for pattern in (
        r"Command Working Directory:\s*((?:/|[A-Za-z]:\\)[^\r\n]+)",
        r"Active Workspaces:\s*\r?\n\s*-\s*((?:/|[A-Za-z]:\\)[^\r\n]+)",
        r"Working Directory:\s*((?:/|[A-Za-z]:\\)[^\r\n]+)",
    ):
        m = re.search(pattern, text)
        if m:
            return m.group(1).strip()
    return ""


def _parse_antigravity_session(path: Path, start_offset: int, mtime: float) -> ParsedSession:
    if len(path.parents) >= 3 and path.parent.name == "logs":
        sid = path.parents[2].name
    else:
        sid = path.parent.name or path.stem

    session = ParsedSession(
        client="antigravity",
        session_id=sid,
        source_path=path,
        start_offset=start_offset,
        end_offset=start_offset,
        mtime=mtime,
    )

    if start_offset > 0:
        for obj in _peek_header_records(path, max_lines=20):
            if obj.get("cwd") and not session.cwd:
                session.cwd = str(obj["cwd"])
            elif obj.get("type") == "USER_INPUT" and not session.cwd:
                hint = _infer_antigravity_cwd(str(obj.get("content") or ""))
                if hint:
                    session.cwd = hint

    records, end_offset = _read_jsonl_incremental(path, start_offset)
    session.end_offset = end_offset

    turns: list[Turn] = []
    for line_offset, obj in records:
        rec_type = obj.get("type")
        ts = str(obj.get("created_at") or "")

        if obj.get("cwd") and not session.cwd:
            session.cwd = str(obj["cwd"])

        if rec_type == "USER_INPUT":
            source = str(obj.get("source") or "")
            if source and source not in ("USER_EXPLICIT", "USER"):
                continue
            raw_content = str(obj.get("content") or "")
            if not session.cwd:
                hint = _infer_antigravity_cwd(raw_content)
                if hint:
                    session.cwd = hint
            if "<SYSTEM_MESSAGE>" in raw_content and "<USER_REQUEST>" not in raw_content:
                continue
            req_matches = _USER_REQUEST_RE.findall(raw_content)
            if req_matches:
                extracted = "\n\n".join(m.strip() for m in req_matches if m.strip())
            else:
                extracted = _strip_xml_wrappers(raw_content)
            cleaned = extracted.replace("\r\n", "\n").strip()
            if cleaned:
                turns.append(Turn("user", cleaned, line_offset, ts))
        elif rec_type == "PLANNER_RESPONSE":
            if obj.get("tool_calls"):
                continue
            raw_content = str(obj.get("content") or "")
            cleaned = raw_content.replace("\r\n", "\n").strip()
            if cleaned:
                turns.append(Turn("assistant", cleaned, line_offset, ts))

    session.turns = turns
    return session


def _parse_session(client: str, path: Path, start_offset: int, mtime: float) -> ParsedSession:
    if client == "codex":
        return _parse_codex_session(path, start_offset, mtime)
    if client == "claude":
        return _parse_claude_session(path, start_offset, mtime)
    if client == "antigravity":
        return _parse_antigravity_session(path, start_offset, mtime)
    raise ValueError(f"Unsupported client type: {client}")


def evaluate_l1_signal(turns: list[Turn]) -> tuple[bool, int, list[str], Turn | None]:
    """Deterministic L1 filter (0 tokens). Returns (matched, score, markers, best_user_turn)."""
    user_turns = [t for t in turns if t.role == "user" and t.text.strip()]
    if not user_turns:
        return False, 0, [], None

    total_user_len = sum(len(t.text.strip()) for t in user_turns)
    max_turn_len = max(len(t.text.strip()) for t in user_turns)
    if total_user_len < 12 or max_turn_len < 10:
        return False, 0, [], None

    best_score = 0
    best_turn: Turn | None = None
    all_markers: list[str] = []
    session_score = 0

    for turn in user_turns:
        txt = turn.text.strip()
        if len(txt) < 10:
            continue
        txt_eval = _DATE_AFTER_RE.sub("", txt)
        low = txt_eval.casefold()
        t1_hits: list[str] = []
        t2_hits: list[str] = []

        for kw in L1_TIER1_ZH:
            if kw in txt_eval:
                t1_hits.append(kw)
        for kw in L1_TIER1_EN:
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", low):
                t1_hits.append(kw)
        for kw in L1_TIER2_ZH:
            if kw in txt_eval:
                t2_hits.append(kw)
        for kw in L1_TIER2_EN:
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", low):
                t2_hits.append(kw)

        corr_hits = sum(1 for pat in L1_CORRECTION_PATTERNS if pat.search(txt_eval))
        turn_score = len(t1_hits) * 2 + len(t2_hits) + corr_hits * 2

        is_pure_question = (
            not t1_hits
            and corr_hits == 0
            and (
                txt.endswith(("?", "？", "吗", "吗？", "吗?"))
                or "支持下面的场景吗" in txt
                or "怎么" in txt[:24]
                or "为什么" in txt[:24]
            )
        )
        if is_pure_question and len(t2_hits) <= 2:
            turn_score = min(turn_score, 1)

        if turn_score > best_score:
            best_score = turn_score
            best_turn = turn
        session_score = max(session_score, turn_score)
        for m in t1_hits + t2_hits:
            if m not in all_markers:
                all_markers.append(m)

    matched = session_score >= 2 and best_turn is not None and (
        len(best_turn.text.strip()) >= 12 or total_user_len >= 20
    )
    return matched, session_score, all_markers[:8], best_turn


def _discover_session_files(
    roots: dict[str, Path],
    allowed_clients: list[str],
    *,
    since_hours: float,
    now_ts: float,
) -> list[tuple[float, int, str, Path]]:
    cutoff = now_ts - max(0.0, float(since_hours)) * 3600.0 if since_hours > 0 else 0.0
    discovered: list[tuple[float, int, str, Path]] = []

    for client in allowed_clients:
        root = roots.get(client)
        if not root:
            continue
        root_path = Path(root).expanduser()
        if not root_path.exists():
            continue

        paths: list[Path] = []
        try:
            if client == "codex":
                paths = list(root_path.rglob("rollout-*.jsonl"))
            elif client == "claude":
                paths = [
                    p
                    for p in root_path.rglob("*.jsonl")
                    if "subagents" not in p.parts and not p.name.startswith("agent-")
                ]
            elif client == "antigravity":
                paths = list(root_path.glob("*/.system_generated/logs/transcript.jsonl"))
        except OSError:
            continue

        for p in paths:
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size <= 0:
                continue
            if cutoff and st.st_mtime < cutoff:
                continue
            discovered.append((st.st_mtime, st.st_size, client, p))

    discovered.sort(key=lambda item: item[0], reverse=True)
    return discovered


def _validate_model_config(model_config: dict | None) -> tuple[dict | None, str | None]:
    """Validate OpenAI-compatible model config. Returns (normalized_cfg, error_msg)."""
    if not isinstance(model_config, dict):
        return None, MISSING_KEY_ERROR

    url = str(model_config.get("url") or "").strip().rstrip("/")
    model = str(model_config.get("model") or "").strip()
    provider = str(model_config.get("provider") or "AI").strip() or "AI"
    api_key = str(model_config.get("api_key") or model_config.get("key") or "").strip()

    if not url or not model:
        return None, MISSING_KEY_ERROR

    parsed = urlsplit(url)
    is_local = parsed.scheme == "http" and parsed.hostname in LOCAL_HTTP_HOSTS
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not (parsed.scheme == "https" or is_local)
    ):
        return None, "Invalid model API URL: only HTTPS or localhost HTTP (localhost / 127.0.0.1) is allowed."

    if not api_key and not is_local:
        return None, MISSING_KEY_ERROR

    endpoint = url if url.endswith("/chat/completions") else f"{url}/chat/completions"
    return {
        "provider": provider,
        "url": url,
        "endpoint": endpoint,
        "model": model,
        "api_key": api_key,
    }, None


def _call_llm(cfg: dict, messages: list[dict], *, timeout: int = 45) -> tuple[str, int | None]:
    """Invoke OpenAI-compatible chat completions endpoint via pure stdlib urllib."""
    payload = json.dumps(
        {
            "model": cfg["model"],
            "messages": messages,
            "temperature": 0.1,
            "stream": False,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    req = urllib.request.Request(cfg["endpoint"], data=payload, headers=headers)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as res:
            raw = res.read(2_000_000)
        decoded = json.loads(raw.decode("utf-8", errors="replace"))
        content = decoded["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Model returned empty completion content.")
        return content.strip(), None
    except urllib.error.HTTPError as err:
        return "", err.code
    except (OSError, KeyError, IndexError, ValueError) as exc:
        raise RuntimeError(f"Model request failed: {exc}") from None


def _extract_json_candidates(reply_text: str) -> list[dict]:
    """Parse strict JSON candidates list from model response, stripping optional markdown fences."""
    text = (reply_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()

    parsed = None
    try:
        parsed = json.loads(text)
    except ValueError:
        start_obj = text.find("{")
        end_obj = text.rfind("}")
        start_arr = text.find("[")
        end_arr = text.rfind("]")
        slices = []
        if start_obj != -1 and end_obj > start_obj:
            slices.append(text[start_obj : end_obj + 1])
        if start_arr != -1 and end_arr > start_arr:
            slices.append(text[start_arr : end_arr + 1])
        for candidate_str in slices:
            try:
                parsed = json.loads(candidate_str)
                break
            except ValueError:
                continue

    if isinstance(parsed, dict):
        items = parsed.get("candidates")
        if not isinstance(items, list):
            items = parsed.get("items")
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def _safe_resolve_project(reader: VaultReader, identifier: str):
    try:
        return reader.resolve_project(identifier)
    except ValueError:
        return None


def _match_projects_for_session(reader: VaultReader, cwd: str, user_text: str) -> list:
    matched = []
    seen_ids: set[str] = set()

    def _add(info) -> None:
        if info and info.project_id not in seen_ids:
            seen_ids.add(info.project_id)
            matched.append(info)

    for info in reader.infer_projects_from_cwd(cwd):
        _add(info)

    if cwd:
        p = Path(cwd)
        for name in [p.name, p.parent.name if p.parent != p else ""]:
            if name and name.casefold() not in GENERIC_DIR_NAMES:
                _add(_safe_resolve_project(reader, name))

    text_hits = reader.match_projects_in_text(user_text)
    if text_hits:
        norm_text = _norm_token(user_text)
        has_non_meta = any(info.project_id != "memorys" for info in text_hits)

        def _score_proj(info) -> tuple[int, int]:
            alias_hits = sum(
                1 for name in info.all_names() if _norm_token(name) and _norm_token(name) in norm_text
            )
            meta_penalty = 0 if (info.project_id == "memorys" and has_non_meta) else 1
            return (meta_penalty, alias_hits)

        for info in sorted(text_hits, key=_score_proj, reverse=True):
            _add(info)

    return matched


def _infer_default_scope(reader: VaultReader, cwd: str, user_text: str) -> str:
    matched = _match_projects_for_session(reader, cwd, user_text)
    if matched:
        return matched[0].scope
    low = user_text.casefold()
    if any(kw in user_text for kw in ("偏好", "回复风格", "回答风格", "用中文", "简体中文")) or any(
        kw in low for kw in ("prefer", "preference", "response style")
    ):
        return "shared/preferences"
    if any(kw in user_text for kw in ("方法", "流程", "规范", "评审")) or any(
        kw in low for kw in ("convention", "workflow", "standard", "guideline")
    ):
        return "shared/methods"
    return "shared/domain"


def _resolve_candidate_scope(
    raw_scope: str,
    reader: VaultReader,
    cwd: str,
    matched_projects: list,
) -> str:
    """Resolve candidate scope cleanly without spamming bogus random project names."""
    s = (raw_scope or "").strip()
    shared_aliases = {
        "shared/preferences": "shared/preferences",
        "preferences": "shared/preferences",
        "preference": "shared/preferences",
        "个人偏好": "shared/preferences",
        "shared/methods": "shared/methods",
        "methods": "shared/methods",
        "method": "shared/methods",
        "通用方法": "shared/methods",
        "shared/domain": "shared/domain",
        "domain": "shared/domain",
        "领域知识": "shared/domain",
    }
    if s in shared_aliases:
        return shared_aliases[s]
    if s.casefold() in shared_aliases:
        return shared_aliases[s.casefold()]

    if s:
        existing = _safe_resolve_project(reader, s)
        if existing:
            return existing.scope
        if s.startswith("project/new:"):
            candidate_name = s.split("project/new:", 1)[1].strip()
        elif s.startswith("project/"):
            candidate_name = s.split("/", 1)[1].strip()
        else:
            candidate_name = s

        existing2 = _safe_resolve_project(reader, candidate_name)
        if existing2:
            return existing2.scope

        # Only allow creating a new project scope if it matches a real non-generic cwd folder
        if cwd and candidate_name and not any(ch in candidate_name for ch in ("/", "\\", "..", ":")):
            cwd_name = Path(cwd).name
            if (
                cwd_name
                and cwd_name.casefold() not in GENERIC_DIR_NAMES
                and _norm_token(candidate_name) == _norm_token(cwd_name)
            ):
                return f"project/new:{cwd_name}"

    if matched_projects:
        return matched_projects[0].scope
    return "shared/domain"


def _normalize_for_dedup(text: str) -> str:
    t = _DEDUP_PREFIX_RE.sub("", (text or "").strip().casefold())
    return _DEDUP_STRIP_RE.sub("", t)


def compute_dedup_key(scope: str, title: str, supersedes: str = "") -> str:
    norm_scope = (scope or "").strip().casefold()
    norm_title = _normalize_for_dedup(title)
    seed = f"{norm_scope}|{norm_title}"
    if supersedes:
        seed += f"|supersedes:{supersedes.strip()}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _normalize_for_quote(text: str) -> str:
    return re.sub(r"[\s`\"'“”‘’]+", "", (text or "").casefold())


def _is_quote_grounded(quote: str, dialogue_text: str) -> bool:
    """Verify the extracted quote is genuinely grounded in the sanitized session dialogue."""
    norm_q = _normalize_for_quote(quote)
    if len(norm_q) < 6:
        return False
    norm_d = _normalize_for_quote(dialogue_text)
    if not norm_d:
        return False
    if norm_q in norm_d:
        return True

    segments = [
        _normalize_for_quote(seg)
        for seg in re.split(r"(?:\.{3}|…+|……)", quote)
        if len(_normalize_for_quote(seg)) >= 6
    ]
    if segments and all(seg in norm_d for seg in segments):
        return True

    if len(norm_q) >= 12:
        step = 4
        shingles = [norm_q[i : i + step] for i in range(0, len(norm_q) - step + 1)]
        if shingles:
            hit_ratio = sum(1 for sh in shingles if sh in norm_d) / len(shingles)
            has_anchor = any(
                norm_q[i : i + 8] in norm_d for i in range(0, len(norm_q) - 7)
            )
            if hit_ratio >= 0.8 and has_anchor:
                return True
    return False


def _find_quote_offset(quote: str, turns: list[Turn], fallback_offset: int) -> int:
    norm_q = _normalize_for_quote(quote)
    if norm_q:
        for turn in turns:
            if turn.role == "user" and norm_q[:16] in _normalize_for_quote(turn.text):
                return turn.offset
        for turn in turns:
            if norm_q[:16] in _normalize_for_quote(turn.text):
                return turn.offset
    for turn in turns:
        if turn.role == "user":
            return turn.offset
    return fallback_offset


def _is_duplicate_of_active_card(
    reader: VaultReader,
    scope: str,
    title: str,
    body: str,
    supersedes: str,
) -> bool:
    """Check if an existing active card in the same scope already captures this rule."""
    if supersedes:
        return False
    norm_title = _normalize_for_dedup(title)
    cand_tokens = _tokenize(f"{title} {body}")
    for card in reader.cards.values():
        if card.status != "active" or card.scope != scope:
            continue
        if _normalize_for_dedup(card.summary) == norm_title and norm_title:
            return True
        card_tokens = _tokenize(f"{card.summary} {card.body}")
        if cand_tokens and card_tokens:
            overlap = len(cand_tokens & card_tokens) / max(1, len(cand_tokens | card_tokens))
            if overlap >= 0.82:
                return True
    return False


def _build_active_cards_summary(reader: VaultReader, matched_projects: list, limit: int = 40) -> list[dict]:
    preferred_scopes = {p.scope for p in matched_projects} | set(SCOPE_LABELS.keys())
    prioritized: list[tuple[int, dict]] = []
    for card in reader.cards.values():
        if card.status != "active":
            continue
        prio = 0 if card.scope in preferred_scopes else 1
        prioritized.append(
            (
                prio,
                {
                    "id": card.card_id,
                    "scope": card.scope,
                    "summary": card.summary,
                    "effective_from": card.effective_from,
                    "snippet": card.body[:160],
                },
            )
        )
    prioritized.sort(key=lambda item: (item[0], item[1]["scope"], item[1]["id"]))
    return [item[1] for item in prioritized[:limit]]


def _format_dialogue_for_llm(turns: list[Turn], max_total_chars: int = 12000) -> str:
    blocks: list[str] = []
    total = 0
    for turn in turns:
        label = "USER" if turn.role == "user" else "ASSISTANT"
        chunk = f"[{label}]\n{turn.text.strip()}"
        if total + len(chunk) > max_total_chars:
            remaining = max_total_chars - total
            if remaining > 200:
                blocks.append(chunk[:remaining].rstrip() + "…")
            break
        blocks.append(chunk)
        total += len(chunk) + 2
    return "\n\n".join(blocks)


def _build_l2_messages(
    session: ParsedSession,
    turns: list[Turn],
    reader: VaultReader,
    matched_projects: list,
    max_proposals: int,
) -> tuple[list[dict], str]:
    dialogue_text = _format_dialogue_for_llm(turns)
    known_scopes = [
        "shared/preferences (Personal preferences: writing, style, tool habits)",
        "shared/methods (Shared methods: reusable engineering/collaboration workflows)",
        "shared/domain (Domain knowledge: cross-project terminology and business rules)",
    ]
    for info in sorted(reader.projects.values(), key=lambda x: x.title.casefold()):
        aliases = ", ".join(info.aliases[:6])
        label = f"{info.scope} ({info.title}" + (f"; aliases: {aliases})" if aliases else ")")
        known_scopes.append(label)

    active_cards = _build_active_cards_summary(reader, matched_projects)
    cwd_hint = session.cwd or "(unknown)"
    today_str = date.today().isoformat()

    system_prompt = (
        "You are MemoryS's long-term memory distiller. Extract ONLY durable, reusable rules, "
        "business definitions, naming conventions, explicit preferences, or finalized architectural/process "
        "decisions from a sanitized user-AI conversation.\n"
        "Strict rules:\n"
        "1. High precision over recall: NEVER extract one-off task progress, debugging chatter, casual Q&A, "
        "unconfirmed discussions, or ephemeral data.\n"
        "2. Avoid duplicates: compare against active_cards; skip anything already covered. If the user explicitly "
        "revises or replaces an active card, set supersedes to that card's id.\n"
        "3. Scope accuracy: prefer the best match from available_scopes; do not invent arbitrary project names.\n"
        "4. Verifiable quote: quote MUST be a verbatim excerpt copied from the conversation (do not paraphrase or fabricate).\n"
        "5. Write title, body, and use_when in the same language as the conversation.\n"
        f"6. Output at most {max_proposals} candidates; if nothing qualifies, return {{\"candidates\": []}}.\n"
        "7. Distinguish owner rules from external references & summaries:\n"
        '   - Set "source_type": "owner" ONLY when the user explicitly confirms or decides a binding personal/team/project rule.\n'
        '   - Set "source_type": "external_ref" and "trust": "summary" whenever the material comes from an external article, blog, third-party docs, pasted webpage/paper, or an AI-generated summary (especially in shared/domain and shared/methods). Never silently promote external references or summaries into binding owner verbatim rules.\n'
        '   - Set "trust": "verbatim" only when directly confirmed by the user; otherwise "summary".\n'
        "8. Output strictly valid JSON with no extra prose. Schema:\n"
        '{"candidates": [{"scope": "shared/preferences|shared/methods|shared/domain|project/<id>", '
        '"title": "Concise 1-80 char title", "body": "Clear complete rule body", '
        f'"effective_from": "{today_str}", "supersedes": "", '
        '"source_type": "owner|external_ref", "trust": "verbatim|summary", '
        '"quote": "Verbatim quote from dialogue", "use_when": ["keyword1", "keyword2"], "confidence": 0.85}]}'
    )

    user_payload = {
        "client": session.client,
        "cwd": cwd_hint,
        "today": today_str,
        "available_scopes": known_scopes,
        "active_cards": active_cards,
        "dialogue": dialogue_text,
    }
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]
    return messages, dialogue_text


def _open_readonly_db(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _make_proposal_record(
    scope: str,
    title: str,
    body: str,
    quote: str = "",
    state: str = "",
    supersedes: str = "",
) -> dict:
    return {
        "scope": (scope or "").strip().casefold(),
        "norm_title": _normalize_for_dedup(title),
        "norm_body": _normalize_for_dedup(body),
        "norm_quote": _normalize_for_dedup(quote),
        "body_tokens": _tokenize(body),
        "combined_tokens": _tokenize(f"{title} {body}"),
        "state": store.normalize_state(state),
        "supersedes": (supersedes or "").strip(),
    }


def _jaccard_overlap(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(1, len(a | b))


def _is_duplicate_of_existing_proposal(
    existing_proposals: list[dict],
    scope: str,
    title: str,
    body: str,
    quote: str,
    supersedes: str,
) -> bool:
    """Check overlapping candidates against all existing proposals (pending, published, ignored)."""
    scope_cf = (scope or "").strip().casefold()
    norm_title = _normalize_for_dedup(title)
    norm_body = _normalize_for_dedup(body)
    norm_quote = _normalize_for_dedup(quote)
    body_tokens = _tokenize(body)
    combined_tokens = _tokenize(f"{title} {body}")

    for ep in existing_proposals:
        if ep["scope"] != scope_cf:
            continue

        body_jaccard = _jaccard_overlap(body_tokens, ep["body_tokens"])
        combined_jaccard = _jaccard_overlap(combined_tokens, ep["combined_tokens"])

        # When legitimately superseding an already-published card, only block if body itself is unchanged
        if supersedes and ep["state"] == "published" and ep["supersedes"] != supersedes:
            if (norm_body and norm_body == ep["norm_body"]) or body_jaccard >= 0.85:
                return True
            continue

        if norm_title and norm_title == ep["norm_title"]:
            return True
        if norm_body and norm_body == ep["norm_body"]:
            return True
        if body_jaccard >= 0.72 or combined_jaccard >= 0.72:
            return True
        if norm_body and ep["norm_body"]:
            shorter, longer = (
                (norm_body, ep["norm_body"])
                if len(norm_body) <= len(ep["norm_body"])
                else (ep["norm_body"], norm_body)
            )
            if len(shorter) >= 12 and shorter in longer and (len(shorter) / max(1, len(longer))) >= 0.65:
                return True
        if len(norm_quote) >= 12 and norm_quote == ep["norm_quote"] and combined_jaccard >= 0.45:
            return True
    return False


def _load_cursors_and_dedup(
    db: sqlite3.Connection | None,
    reader: VaultReader,
    vault_path: Path,
) -> tuple[dict[str, dict], set[str], list[dict]]:
    """Load existing cursors, dedup_keys, and full proposal fingerprints across all states."""
    cursors: dict[str, dict] = {}
    dedup_keys: set[str] = set()
    existing_proposals: list[dict] = []
    if db is None:
        return cursors, dedup_keys, existing_proposals

    try:
        for row in db.execute(
            "SELECT source_path, client, last_offset, last_mtime, last_scanned_at FROM capture_cursors"
        ).fetchall():
            cursors[str(row["source_path"])] = dict(row)
    except sqlite3.OperationalError:
        pass

    try:
        cols = {row[1] for row in db.execute("PRAGMA table_info(proposals)").fetchall()}
        select_cols = ["scope", "project", "title", "body", "quote", "state", "target"]
        if "dedup_key" in cols:
            select_cols.append("dedup_key")
        col_sql = ", ".join(c for c in select_cols if c in cols)
        if "vault_path" in cols:
            rows = db.execute(
                f"SELECT {col_sql} FROM proposals WHERE vault_path IN (?, '')",
                (str(vault_path),),
            ).fetchall()
        else:
            rows = db.execute(f"SELECT {col_sql} FROM proposals").fetchall()
        for row in rows:
            item = dict(row)
            dk = str(item.get("dedup_key") or "").strip()
            if dk:
                dedup_keys.add(dk)
            raw_scope = str(item.get("scope") or "").strip()
            if not raw_scope and item.get("project"):
                info = _safe_resolve_project(reader, str(item["project"]))
                raw_scope = info.scope if info else f"project/{item['project']}"
            title = str(item.get("title") or item.get("body") or "")[:120]
            body = str(item.get("body") or "")
            quote = str(item.get("quote") or "")
            state = str(item.get("state") or "")
            target = str(item.get("target") or "")
            if raw_scope and (title or body):
                existing_proposals.append(
                    _make_proposal_record(raw_scope, title, body, quote, state, target)
                )
    except sqlite3.OperationalError:
        pass

    return cursors, dedup_keys, existing_proposals


def get_capture_status(workspace_db: Path, vault_path: str | Path | None = None) -> dict:
    """Read-only status summary for MemoryS UI snapshot and CLI."""
    empty = {
        "last_run_at": None,
        "last_summary": None,
        "tracked_sessions": 0,
        "auto_created_pending": 0,
    }
    db_path = Path(workspace_db).expanduser().resolve()
    conn = _open_readonly_db(db_path)
    if conn is None:
        return empty

    with contextlib.closing(conn):
        out = dict(empty)
        try:
            row = conn.execute(
                "SELECT finished_at, summary_json FROM capture_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row:
                out["last_run_at"] = str(row["finished_at"])
                try:
                    parsed = json.loads(row["summary_json"])
                    if isinstance(parsed, dict):
                        out["last_summary"] = parsed
                except (TypeError, ValueError):
                    out["last_summary"] = None
        except sqlite3.OperationalError:
            pass

        try:
            row = conn.execute("SELECT COUNT(*) FROM capture_cursors").fetchone()
            out["tracked_sessions"] = int(row[0]) if row else 0
        except sqlite3.OperationalError:
            pass

        try:
            placeholders = ",".join("?" for _ in store.CLOSED_STATES)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(proposals)").fetchall()}
            if vault_path is not None and str(vault_path).strip() and "vault_path" in cols:
                vstr = str(Path(vault_path).expanduser().resolve())
                row = conn.execute(
                    f"SELECT COUNT(*) FROM proposals WHERE state NOT IN ({placeholders}) "
                    "AND vault_path IN (?, '') AND (client LIKE 'Auto-Capture%' OR client LIKE '自动发现%')",
                    (*store.CLOSED_STATES, vstr),
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM proposals WHERE state NOT IN ({placeholders}) "
                    "AND (client LIKE 'Auto-Capture%' OR client LIKE '自动发现%')",
                    (*store.CLOSED_STATES,),
                ).fetchone()
            out["auto_created_pending"] = int(row[0]) if row else 0
        except sqlite3.OperationalError:
            pass

        return out


def run_capture(
    vault_dir: Path,
    workspace_db: Path,
    *,
    model_config: dict | None = None,
    since_hours: float = 24.0,
    idle_minutes: float = 5.0,
    clients: list[str] | None = None,
    dry_run: bool = False,
    l1_only: bool = False,
    max_sessions: int = 30,
    max_proposals_per_session: int = 3,
    max_total_proposals: int = 12,
    source_roots: dict[str, Path] | None = None,
) -> dict:
    """Scan local AI session logs and distill durable memories into the pending proposal queue."""
    vault_path = Path(vault_dir).expanduser().resolve()
    db_path = Path(workspace_db).expanduser().resolve()

    result: dict = {
        "ok": True,
        "dry_run": bool(dry_run),
        "scanned_sessions": 0,
        "skipped_active_sessions": 0,
        "skipped_unchanged_sessions": 0,
        "l1_matched_sessions": 0,
        "llm_calls": 0,
        "redacted_segments": 0,
        "created_count": 0,
        "deduped_count": 0,
        "by_client": {"codex": 0, "claude": 0, "antigravity": 0},
        "candidates": [],
        "errors": [],
        "finished_at": _now_iso(),
    }

    validated_cfg: dict | None = None
    if not l1_only:
        validated_cfg, cfg_err = _validate_model_config(model_config)
        if cfg_err:
            result["ok"] = False
            result["errors"].append(cfg_err)
            result["finished_at"] = _now_iso()
            return result

    if source_roots is None:
        roots = _default_source_roots()
    else:
        roots = {str(k).strip().casefold(): Path(v) for k, v in source_roots.items()}

    if clients is None:
        allowed_clients = [c for c in SUPPORTED_CLIENTS if c in roots]
    else:
        norm_clients = [str(c).strip().casefold() for c in clients if str(c).strip()]
        if "all" in norm_clients:
            allowed_clients = [c for c in SUPPORTED_CLIENTS if c in roots]
        else:
            allowed_clients = [c for c in norm_clients if c in SUPPORTED_CLIENTS and c in roots]

    reader = VaultReader(vault_path)

    should_write_db = (not dry_run) and (not l1_only)
    db: sqlite3.Connection | None = None
    try:
        if should_write_db:
            db = store.connect_db_file(db_path)
        else:
            db = _open_readonly_db(db_path)

        cursors, known_dedup_keys, existing_proposals = _load_cursors_and_dedup(db, reader, vault_path)

        now_ts = time.time()
        files = _discover_session_files(
            roots, allowed_clients, since_hours=since_hours, now_ts=now_ts
        )

        accepted_total = 0
        auth_aborted = False
        llm_success_calls = 0

        for mtime, size, client, path in files:
            if result["scanned_sessions"] >= max(0, int(max_sessions)):
                break
            if not l1_only and accepted_total >= max(0, int(max_total_proposals)):
                break

            if idle_minutes > 0 and (now_ts - mtime) < float(idle_minutes) * 60.0:
                result["skipped_active_sessions"] += 1
                continue

            resolved_str = str(path.resolve())
            cursor = cursors.get(resolved_str)
            start_offset = 0
            if cursor is not None:
                prev_offset = int(cursor.get("last_offset") or 0)
                if size == prev_offset:
                    result["skipped_unchanged_sessions"] += 1
                    continue
                if size > prev_offset:
                    start_offset = prev_offset
                else:
                    start_offset = 0

            try:
                session = _parse_session(client, path, start_offset, mtime)
            except OSError as exc:
                result["errors"].append(f"Failed to read session ({client}/{path.name}): {exc}")
                continue

            result["scanned_sessions"] += 1
            result["by_client"][client] += 1

            if session.is_subagent or not any(t.role == "user" for t in session.turns):
                if should_write_db and db is not None:
                    store.upsert_capture_cursor(
                        db, resolved_str, client, session.end_offset, mtime
                    )
                continue

            sanitized_turns, redacted_count, _dropped = sanitize_turns(session.turns)
            result["redacted_segments"] += redacted_count

            if not any(t.role == "user" for t in sanitized_turns):
                if should_write_db and db is not None:
                    store.upsert_capture_cursor(
                        db, resolved_str, client, session.end_offset, mtime
                    )
                continue

            l1_hit, _score, _markers, best_turn = evaluate_l1_signal(sanitized_turns)
            if not l1_hit:
                if should_write_db and db is not None:
                    store.upsert_capture_cursor(
                        db, resolved_str, client, session.end_offset, mtime
                    )
                continue

            result["l1_matched_sessions"] += 1

            user_combined = "\n".join(t.text for t in sanitized_turns if t.role == "user")
            matched_projects = _match_projects_for_session(reader, session.cwd, user_combined)

            if l1_only:
                preview_quote = (best_turn.text if best_turn else user_combined)[:180].strip()
                first_line = preview_quote.splitlines()[0] if preview_quote else ""
                preview_title = (first_line[:48] + ("…" if len(first_line) > 48 else "")).strip()
                inferred_scope = _infer_default_scope(reader, session.cwd, user_combined)
                result["candidates"].append(
                    {
                        "client": client,
                        "session_id": session.session_id,
                        "scope": inferred_scope,
                        "title": preview_title or "L1 signal excerpt",
                        "confidence": 0.0,
                        "quote": preview_quote,
                        "status": "l1_candidate",
                        "proposal_id": None,
                    }
                )
                continue

            assert validated_cfg is not None
            per_session_limit = min(
                max(1, int(max_proposals_per_session)),
                max(1, int(max_total_proposals) - accepted_total),
            )
            messages, dialogue_text = _build_l2_messages(
                session, sanitized_turns, reader, matched_projects, per_session_limit
            )
            result["llm_calls"] += 1
            try:
                reply_text, http_status = _call_llm(validated_cfg, messages)
            except RuntimeError as exc:
                result["errors"].append(f"{client}/{session.session_id}: {exc}")
                continue

            if http_status is not None:
                result["errors"].append(
                    f"Model API returned HTTP {http_status} ({client}/{session.session_id}). Check API Key, URL, and Model ID."
                )
                if http_status in (401, 403):
                    auth_aborted = True
                    break
                continue

            llm_success_calls += 1
            raw_candidates = _extract_json_candidates(reply_text)
            session_accepted = 0
            assistant_combined = "\n".join(
                t.text for t in sanitized_turns if t.role == "assistant"
            )

            for cand in raw_candidates:
                if session_accepted >= per_session_limit:
                    break
                if accepted_total >= max(0, int(max_total_proposals)):
                    break

                title = str(cand.get("title") or "").strip()
                body = str(cand.get("body") or "").strip()
                quote = str(cand.get("quote") or "").strip()
                raw_scope = str(cand.get("scope") or "").strip()
                raw_supersedes = str(cand.get("supersedes") or "").strip()
                raw_eff = str(cand.get("effective_from") or "").strip()
                raw_use_when = cand.get("use_when")

                try:
                    confidence = float(cand.get("confidence", 0.0))
                except (TypeError, ValueError):
                    confidence = 0.0

                if not title or len(title) > 120 or not body or len(body) > 8000:
                    continue
                if confidence < 0.75:
                    continue
                if not _is_quote_grounded(quote, dialogue_text):
                    continue

                if OPT_OUT_PATTERN.search(f"{title}\n{body}\n{quote}"):
                    continue
                try:
                    store.validate_proposal_text(title, body, quote)
                except ValueError:
                    continue

                resolved_scope = _resolve_candidate_scope(
                    raw_scope, reader, session.cwd, matched_projects
                )

                eff_date = raw_eff if _parse_date(raw_eff) is not None else date.today().isoformat()
                cand_source_type, cand_trust = _classify_candidate_provenance(
                    cand,
                    resolved_scope,
                    title,
                    body,
                    quote,
                    user_combined,
                    assistant_combined,
                    dialogue_text,
                )

                supersedes = ""
                if raw_supersedes:
                    old_card = reader.cards.get(raw_supersedes)
                    if (
                        old_card
                        and old_card.scope == resolved_scope
                        and old_card.status == "active"
                    ):
                        supersedes = raw_supersedes

                dedup_key = compute_dedup_key(resolved_scope, title, supersedes)

                is_dup = (
                    dedup_key in known_dedup_keys
                    or (
                        should_write_db
                        and db is not None
                        and store.has_proposal_dedup_key(db, dedup_key, vault_path=vault_path)
                    )
                    or _is_duplicate_of_existing_proposal(
                        existing_proposals, resolved_scope, title, body, quote, supersedes
                    )
                    or _is_duplicate_of_active_card(
                        reader, resolved_scope, title, body, supersedes
                    )
                )

                if is_dup:
                    result["deduped_count"] += 1
                    result["candidates"].append(
                        {
                            "client": client,
                            "session_id": session.session_id,
                            "scope": resolved_scope,
                            "title": title,
                            "confidence": round(confidence, 3),
                            "quote": quote,
                            "source_type": cand_source_type,
                            "trust": cand_trust,
                            "status": "deduped",
                            "proposal_id": None,
                        }
                    )
                    continue

                known_dedup_keys.add(dedup_key)
                existing_proposals.append(
                    _make_proposal_record(
                        resolved_scope, title, body, quote, "pending", supersedes
                    )
                )

                if dry_run:
                    session_accepted += 1
                    accepted_total += 1
                    result["candidates"].append(
                        {
                            "client": client,
                            "session_id": session.session_id,
                            "scope": resolved_scope,
                            "title": title,
                            "confidence": round(confidence, 3),
                            "quote": quote,
                            "source_type": cand_source_type,
                            "trust": cand_trust,
                            "status": "dry_run",
                            "proposal_id": None,
                        }
                    )
                    continue

                assert db is not None
                turn_offset = _find_quote_offset(quote, sanitized_turns, session.start_offset)
                try:
                    created = store.create_proposal(
                        db,
                        vault_path,
                        scope=resolved_scope,
                        title=title,
                        body=body,
                        effective_from=eff_date,
                        supersedes=supersedes,
                        quote=quote,
                        use_when=raw_use_when if isinstance(raw_use_when, (list, str)) else [],
                        client=CLIENT_DISPLAY_LABELS.get(client, f"Auto-Capture · {client}"),
                        path=resolved_str,
                        offset=turn_offset,
                        dedup_key=dedup_key,
                        source_type=cand_source_type,
                        trust=cand_trust,
                    )
                except ValueError as exc:
                    result["errors"].append(f"Proposal blocked ({title}): {exc}")
                    continue

                session_accepted += 1
                accepted_total += 1
                result["created_count"] += 1
                result["candidates"].append(
                    {
                        "client": client,
                        "session_id": session.session_id,
                        "scope": created["scope"],
                        "title": title,
                        "confidence": round(confidence, 3),
                        "quote": quote,
                        "source_type": created["source_type"],
                        "trust": created["trust"],
                        "status": "created",
                        "proposal_id": created["id"],
                    }
                )

            if should_write_db and db is not None:
                store.upsert_capture_cursor(
                    db, resolved_str, client, session.end_offset, mtime
                )

        if auth_aborted or (result["llm_calls"] > 0 and llm_success_calls == 0 and result["errors"]):
            result["ok"] = False

        result["finished_at"] = _now_iso()

        if should_write_db and db is not None:
            compact_summary = {
                "ok": result["ok"],
                "scanned_sessions": result["scanned_sessions"],
                "skipped_active_sessions": result["skipped_active_sessions"],
                "skipped_unchanged_sessions": result["skipped_unchanged_sessions"],
                "l1_matched_sessions": result["l1_matched_sessions"],
                "llm_calls": result["llm_calls"],
                "redacted_segments": result["redacted_segments"],
                "created_count": result["created_count"],
                "deduped_count": result["deduped_count"],
                "by_client": dict(result["by_client"]),
                "errors": list(result["errors"][:10]),
                "finished_at": result["finished_at"],
            }
            store.record_capture_run(db, result["finished_at"], compact_summary, keep_latest=50)

        return result
    finally:
        if db is not None:
            db.close()
