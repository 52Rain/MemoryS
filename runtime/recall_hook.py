"""UserPromptSubmit / Antigravity PreInvocation recall hook: pure local, <50ms, zero-config universal recall."""
from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys

_RUNTIME = Path(__file__).resolve().parent
if str(_RUNTIME) not in sys.path:
    sys.path.insert(0, str(_RUNTIME))

try:
    from runtime.config import resolve_vault
    from runtime.memory_reader import VaultReader
    from runtime import memory_store as store
except ImportError:
    from config import resolve_vault
    from memory_reader import VaultReader
    import memory_store as store


PREF_CHAR_BUDGET = 1200  # Layer 1: always-on personal preferences (~600 tokens)
RECALL_CHAR_BUDGET = 2600  # Layer 2: universal card-level recall budget
OVERVIEW_CHAR_BUDGET = 1000  # Explicit project-overview concise fallback cap

RECALL_MIN_SCORE = 12  # Minimum prompt relevance score for any non-preference card
MENTION_MIN_BASE = 8  # Minimum prompt relevance score when project is explicitly mentioned
CWD_BOOST = 8  # Gentle ranking boost for cwd-inferred project (only if base_score >= RECALL_MIN_SCORE)
MENTION_BOOST = 14  # Ranking boost for explicitly mentioned project (only if base_score >= MENTION_MIN_BASE)

MAX_RECALL_CARDS = 5
MAX_FULL_BODY_CARDS = 3
MAX_OVERVIEW_CARDS = 6

_ZH_OVERVIEW_RE = re.compile(
    r"(?:规则|规范|口径|决定|决策|记忆|约束|要求|原则|交接|概览|概况|总结|现状|背景|有哪些|是什么|有什么|都有啥|怎么定)"
)
_EN_OVERVIEW_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:rules?|overview|decisions?|conventions?|guidelines?|handoff|summary|memor(?:y|ies)|polic(?:y|ies)|standards?|requirements?)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_OVERVIEW_META_STRIP_RE = re.compile(
    r"(?:"
    r"有哪些|都有啥|有什么|是什么|怎么定|怎么样|如何|什么|哪些|一下|帮我|请问|看下|查看|列出|查下|告诉我|说说|介绍"
    r"|项目记忆|项目规则|项目规范|项目决定|项目概览|记忆概览|知识库|记忆库|项目|记忆|规则|规范|口径|决定|决策|约束|要求|原则|交接|概览|概况|总结|现状|背景|清单|列表|全部|所有"
    r"|[的了吗呢呀吧]"
    r"|(?<![A-Za-z0-9_])(?:what|are|is|the|all|show|list|give|me|tell|about|for|of|in|on|rules?|overview|decisions?|conventions?|guidelines?|handoff|summary|memor(?:y|ies)|polic(?:y|ies)|standards?|requirements?|project)(?![A-Za-z0-9_])"
    r"|[\s,，。？?!！:：;；/\\\-_\"'‘’“”()（）【】\[\]]+"
    r")+",
    re.IGNORECASE,
)


def _is_antigravity_payload(payload: dict) -> bool:
    if payload.get("hookEventName") == "PreInvocation":
        return True
    if "invocationNum" in payload and (
        "lastUserInput" in payload or "conversationId" in payload
    ):
        return True
    return False


def _card_fingerprint(card) -> str:
    return f"{card.card_id}:{card.effective_from}"


def _state_file(payload: dict) -> Path | None:
    artifact_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    if not artifact_dir:
        return None
    return Path(artifact_dir).expanduser() / "scratch" / ".memorys_recall_state.json"


def _load_injected_keys(payload: dict) -> set[str]:
    conv_id = str(payload.get("conversationId") or "").strip()
    sf = _state_file(payload)
    if not conv_id or sf is None or not sf.is_file():
        return set()
    try:
        data = json.loads(sf.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            items = data.get(conv_id)
            if isinstance(items, list):
                return {str(x) for x in items}
    except (OSError, ValueError):
        pass
    return set()


def _save_injected_keys(payload: dict, keys: set[str]) -> None:
    conv_id = str(payload.get("conversationId") or "").strip()
    sf = _state_file(payload)
    if not conv_id or sf is None or not keys:
        return
    try:
        data: dict = {}
        if sf.is_file():
            loaded = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        existing = set(data.get(conv_id, [])) if isinstance(data.get(conv_id), list) else set()
        existing.update(keys)
        data[conv_id] = sorted(existing)
        if len(data) > 20:
            for old_key in list(data.keys())[:-20]:
                data.pop(old_key, None)
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        pass


def _card_provenance_tag(card) -> str:
    st = getattr(card, "source_type", "owner")
    tr = getattr(card, "trust", "")
    if st == "external_ref" and tr == "summary":
        return " [external_ref · summary — reference only, not a binding owner rule]"
    if st == "external_ref":
        return " [external_ref — reference only, not a binding owner rule]"
    if tr == "summary":
        return " [summary — verify before treating as verbatim rule]"
    return ""


def _format_card(
    card,
    *,
    include_body: bool = True,
    scope_label: str = "",
    max_body_chars: int | None = None,
) -> str:
    eff = card.effective_from or "active"
    meta_part = f"{scope_label}, effective: {eff}" if scope_label else f"effective: {eff}"
    tag = _card_provenance_tag(card)
    header = f"- [{card.card_id}]{tag} {card.summary} ({meta_part})"
    if not include_body or not card.body:
        return header
    body = card.body.strip()
    if max_body_chars is not None and len(body) > max_body_chars:
        body = body[: max_body_chars - 1].rstrip() + "…"
    return header + "\n  " + "\n  ".join(body.splitlines())


def _strip_matched_names(prompt: str, matched_names: list[str]) -> str:
    residual = prompt
    for name in sorted(set(matched_names), key=len, reverse=True):
        pat = VaultReader._name_pattern(name)
        if pat is not None:
            residual = pat.sub(" ", residual)
    return re.sub(r"\s+", " ", residual).strip()


def _is_project_overview_query(prompt: str) -> bool:
    if not prompt:
        return False
    return bool(_ZH_OVERVIEW_RE.search(prompt) or _EN_OVERVIEW_RE.search(prompt))


def _is_pure_overview_request(prompt: str, residual_prompt: str) -> bool:
    if not _is_project_overview_query(prompt):
        return False
    leftover = _OVERVIEW_META_STRIP_RE.sub("", residual_prompt or "").strip()
    return leftover == ""


def recall(
    payload: dict,
    vault_path: str | Path | None = None,
    *,
    app_data_dir: Path | None = None,
) -> dict:
    """Build recall context for UserPromptSubmit (Claude/Codex) or PreInvocation (Antigravity)."""
    is_ag = _is_antigravity_payload(payload)
    if is_ag:
        inv = payload.get("invocationNum", 0)
        try:
            if int(inv) != 0:
                return {}
        except (TypeError, ValueError):
            pass
        prompt = str(
            payload.get("lastUserInput")
            or payload.get("prompt")
            or payload.get("user_prompt")
            or ""
        ).strip()
        cwd = str(payload.get("cwd") or "").strip()
        if not cwd:
            ws_paths = payload.get("workspacePaths")
            if isinstance(ws_paths, list) and ws_paths:
                cwd = str(ws_paths[0] or "").strip()
        if not prompt:
            return {}
    else:
        prompt = str(payload.get("prompt") or payload.get("user_prompt") or "").strip()
        cwd = str(payload.get("cwd") or "").strip()
        if not prompt and not cwd:
            return {}

    vault = resolve_vault(vault_path)
    if not vault.is_dir():
        return {}

    reader = VaultReader(vault)
    today = date.today()
    already_injected = _load_injected_keys(payload) if is_ag else set()
    newly_injected: set[str] = set()
    sections: list[str] = []
    recalled_card_ids: list[str] = []
    has_annotated_ref = False

    # Layer 1: Always-on personal preferences (shared/preferences)
    pref_cards = [
        c
        for c in reader.cards.values()
        if c.scope == "shared/preferences"
        and c.applies(today, reader.cards)
        and _card_fingerprint(c) not in already_injected
    ]
    pref_cards.sort(
        key=lambda c: (1 if c.source_type == "owner" else 0, c.effective_from, c.card_id),
        reverse=True,
    )
    if pref_cards:
        lines = ["## Personal Preferences (Always-On)"]
        used = 0
        for c in pref_cards:
            full = _format_card(c, include_body=True)
            if used + len(full) <= PREF_CHAR_BUDGET:
                lines.append(full)
                used += len(full)
                newly_injected.add(_card_fingerprint(c))
                recalled_card_ids.append(c.card_id)
                if _card_provenance_tag(c):
                    has_annotated_ref = True
            else:
                short = _format_card(c, include_body=False)
                if used + len(short) <= PREF_CHAR_BUDGET + 200:
                    lines.append(short)
                    used += len(short)
                    newly_injected.add(_card_fingerprint(c))
                    recalled_card_ids.append(c.card_id)
                    if _card_provenance_tag(c):
                        has_annotated_ref = True
        if len(lines) > 1:
            sections.append("\n".join(lines))

    # Layer 2: Zero-config universal card-level recall across ALL active cards (shared/* + project/*)
    cwd_projects = {info.project_id: info for info in reader.infer_projects_from_cwd(cwd)}
    cwd_scopes = {info.scope for info in cwd_projects.values()}

    mention_matches = reader.find_project_matches_in_text(prompt) if prompt else []
    mentioned_projects = {info.project_id: info for info, _ in mention_matches}
    mentioned_scopes = {info.scope for info in mentioned_projects.values()}
    matched_alias_names = [name for _, names in mention_matches for name in names]
    residual_prompt = (
        _strip_matched_names(prompt, matched_alias_names) if matched_alias_names else ""
    )

    recalled_scopes: set[str] = set()
    layer2_had_match = False
    pure_project_overview = bool(
        mentioned_projects and _is_pure_overview_request(prompt, residual_prompt)
    )
    if prompt and not pure_project_overview:
        scored_hits: list[tuple[int, int, int, str, object]] = []
        for c in reader.cards.values():
            if c.scope == "shared/preferences":
                continue
            if not c.applies(today, reader.cards):
                continue

            base_score = reader.score_card(c, prompt)
            in_mentioned = c.scope in mentioned_scopes
            in_cwd = c.scope in cwd_scopes

            if in_mentioned:
                if base_score < MENTION_MIN_BASE:
                    continue
                topic_bonus = reader.score_card(c, residual_prompt) if residual_prompt else 0
                final_score = base_score + MENTION_BOOST + topic_bonus
                if in_cwd:
                    final_score += CWD_BOOST
            else:
                # Zero blind dump: cwd boost ONLY applies to cards with positive prompt relevance >= threshold.
                if base_score < RECALL_MIN_SCORE:
                    continue
                final_score = base_score + (CWD_BOOST if in_cwd else 0)

            owner_pref = 1 if c.source_type == "owner" else 0
            scored_hits.append((final_score, owner_pref, base_score, c.effective_from, c))

        if scored_hits:
            scored_hits.sort(
                key=lambda item: (item[0], item[1], item[2], item[3], item[4].card_id),
                reverse=True,
            )
            top_score = scored_hits[0][0]
            rel_cutoff = max(RECALL_MIN_SCORE, int(top_score * 0.35))
            selected = [
                item for item in scored_hits if item[0] >= rel_cutoff
            ][:MAX_RECALL_CARDS]
            if selected:
                layer2_had_match = True
            for _, _, _, _, c in selected:
                recalled_scopes.add(c.scope)
            fresh_selected = [
                item for item in selected if _card_fingerprint(item[4]) not in already_injected
            ]

            lines = ["## Relevant Memories"]
            used = 0
            for idx, (_, _, _, _, c) in enumerate(fresh_selected):
                label = reader.scope_label(c.scope)
                body_included = False
                if idx < MAX_FULL_BODY_CARDS:
                    entry = _format_card(c, include_body=True, scope_label=label)
                    if used + len(entry) > RECALL_CHAR_BUDGET and idx > 0:
                        entry = _format_card(c, include_body=False, scope_label=label)
                    elif idx == 0 and len(entry) > RECALL_CHAR_BUDGET:
                        entry = _format_card(
                            c,
                            include_body=True,
                            scope_label=label,
                            max_body_chars=max(200, RECALL_CHAR_BUDGET - 200),
                        )
                        body_included = True
                    else:
                        body_included = True
                else:
                    entry = _format_card(c, include_body=False, scope_label=label)
                if used + len(entry) <= RECALL_CHAR_BUDGET + 400 or idx == 0:
                    lines.append(entry)
                    used += len(entry)
                    recalled_card_ids.append(c.card_id)
                    if _card_provenance_tag(c):
                        has_annotated_ref = True
                    if body_included:
                        newly_injected.add(_card_fingerprint(c))
            if len(lines) > 1:
                sections.append("\n".join(lines))

    # Layer 2 fallback: concise capped project overview ONLY when user explicitly asks for
    # a mentioned project's overview/rules and no individual card from that project matched.
    if mentioned_projects and _is_project_overview_query(prompt):
        for pid, info in mentioned_projects.items():
            if info.scope in recalled_scopes:
                continue
            overview_key = f"overview:{pid}"
            if overview_key in already_injected:
                layer2_had_match = True
                continue
            proj_cards = [
                c
                for c in reader.cards.values()
                if c.scope == info.scope
                and c.applies(today, reader.cards)
                and _card_fingerprint(c) not in already_injected
            ]
            if not proj_cards:
                continue
            layer2_had_match = True
            proj_cards.sort(
                key=lambda c: (1 if c.source_type == "owner" else 0, c.effective_from, c.card_id),
                reverse=True,
            )
            lines = [f"## Project Memory Overview: {info.title} ({info.project_id})"]
            used = 0
            include_compact_body = len(proj_cards) <= 3
            shown = 0
            for c in proj_cards[:MAX_OVERVIEW_CARDS]:
                body_included = False
                if include_compact_body:
                    entry = _format_card(c, include_body=True, max_body_chars=240)
                    if used + len(entry) > OVERVIEW_CHAR_BUDGET:
                        entry = _format_card(c, include_body=False)
                    elif len((c.body or "").strip()) <= 240:
                        body_included = True
                else:
                    entry = _format_card(c, include_body=False)
                if used + len(entry) > OVERVIEW_CHAR_BUDGET and shown > 0:
                    break
                lines.append(entry)
                used += len(entry)
                shown += 1
                recalled_card_ids.append(c.card_id)
                if _card_provenance_tag(c):
                    has_annotated_ref = True
                if body_included:
                    newly_injected.add(_card_fingerprint(c))
            remaining = len(proj_cards) - shown
            if remaining > 0:
                lines.append(
                    f'- ... {remaining} more card(s); call memory_search(project="{info.title}") for details'
                )
            if len(lines) > 1:
                sections.append("\n".join(lines))
                newly_injected.add(overview_key)

    # Best-effort, ultra-fast telemetry in workspace.sqlite3 (never touches the Git Vault).
    if recalled_card_ids:
        store.record_card_recalls(
            recalled_card_ids,
            data_dir=app_data_dir,
            timeout=0.03,
            best_effort=True,
        )
    if prompt and not layer2_had_match:
        scope_hint = (
            next(iter(mentioned_scopes))
            if mentioned_scopes
            else (next(iter(cwd_scopes)) if cwd_scopes else "")
        )
        store.record_retrieval_gap(
            prompt,
            scope_hint=scope_hint,
            source="recall_hook",
            data_dir=app_data_dir,
            timeout=0.03,
            best_effort=True,
        )

    if not sections:
        return {}

    if is_ag:
        _save_injected_keys(payload, newly_injected)

    header_note = "Confirmed, read-only memories recalled for this turn."
    if has_annotated_ref:
        header_note += (
            "\nNote: Items tagged [external_ref] or [summary] are reference notes/summaries — "
            "do NOT treat them as binding owner-confirmed rules without checking."
        )

    context = (
        "[MemoryS Recall]\n"
        + header_note
        + "\n\n"
        + "\n\n".join(sections)
        + "\n\nTip: Use `memory_search` (supports `as_of`), `memory_read`, or `memory_trace` for historical rules or provenance. "
        "Call `memory_propose` only when the user explicitly asks to remember or confirms a durable rule or preference."
    )

    if is_ag:
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": context,
                    }
                }
            ]
        }

    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": context,
        }
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault")
    args = parser.parse_args()
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        out = recall(payload, vault_path=args.vault or None)
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    except Exception:
        sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
