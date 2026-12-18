"""Stdio MCP server for MemoryS (read + trace + human-gated draft proposal queue)."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sys
from typing import Any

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


SERVER_INFO = {"name": "memorys", "version": "0.1.0"}
PROTOCOL_VERSION = "2024-11-05"
INSTRUCTIONS = (
    "MemoryS governed knowledge service: search active or historical rules (memory_search), "
    "read full memory cards and supersession chains (memory_read), trace original quotes and sources "
    "(memory_trace), and submit draft proposals to the human review queue (memory_propose). "
    "Proposals never write directly to the published vault until confirmed by the user in the MemoryS UI. "
    "Call memory_propose proactively ONLY when the user explicitly asks to remember/save a rule or confirms "
    "a durable cross-session rule, preference, or architectural decision; never call it speculatively for "
    "one-off Q&A, debugging chatter, or unconfirmed drafts, and never include secrets, tokens, or credentials."
)

TOOLS = [
    {
        "name": "memory_search",
        "description": (
            "Search published MemoryS cards by query, project name/ID/alias, or scope. "
            "Supports historical point-in-time lookups via as_of (YYYY-MM-DD)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords or subject_key; leave empty to list cards in scope",
                },
                "project": {
                    "type": "string",
                    "description": "Project title, alias, or project_id (e.g. acme-billing)",
                },
                "scope": {
                    "type": "string",
                    "description": "Scope filter (shared/preferences, shared/methods, shared/domain, or project/<id>)",
                },
                "as_of": {
                    "type": "string",
                    "description": "Optional business date (YYYY-MM-DD) for point-in-time rule lookup",
                },
                "include_history": {
                    "type": "boolean",
                    "description": "Include superseded and archived cards (default false)",
                },
                "source_type": {
                    "type": "string",
                    "enum": ["owner", "external_ref"],
                    "description": "Optional source provenance filter ('owner' for binding rules, 'external_ref' for external reference notes)",
                },
            },
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "memory_read",
        "description": "Read a single memory card's full metadata, markdown body, path, and supersession chain.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "Memory card ID"},
            },
            "required": ["card_id"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "memory_trace",
        "description": "Resolve a card's source_refs against SOURCES.md (or legacy 来源记录.md) to return provenance quotes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string", "description": "Memory card ID"},
            },
            "required": ["card_id"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "memory_propose",
        "description": (
            "Submit a draft memory card or revision to the MemoryS pending review queue (does NOT modify the published vault). "
            "Use ONLY when the user explicitly asks to remember/record a rule or confirms a durable cross-session rule, preference, "
            "or architectural decision — never for one-off Q&A, debugging chatter, or unconfirmed drafts. "
            "Never include secrets, API keys, tokens, passwords, or private keys; explicit 'do not record' directives are blocked."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "description": "Target scope or project name (shared/preferences, shared/methods, shared/domain, or project/<id>)",
                },
                "title": {"type": "string", "description": "Concise summary title (1-120 chars)"},
                "body": {"type": "string", "description": "Full rule, decision, or preference body"},
                "effective_from": {
                    "type": "string",
                    "description": "Effective date YYYY-MM-DD (defaults to today)",
                },
                "supersedes": {
                    "type": "string",
                    "description": "Optional existing card ID that this revision supersedes",
                },
                "quote": {
                    "type": "string",
                    "description": "Optional verbatim quote or source reference for provenance",
                },
                "use_when": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional retrieval trigger keywords",
                },
                "client": {
                    "type": "string",
                    "description": "Optional submitting client name (e.g. Claude Code, Codex, Antigravity, Cursor)",
                },
                "source_type": {
                    "type": "string",
                    "enum": ["owner", "external_ref"],
                    "description": "Optional provenance type: 'owner' (binding owner-confirmed rule, default) or 'external_ref' (external article/reference material)",
                },
                "trust": {
                    "type": "string",
                    "enum": ["verbatim", "summary"],
                    "description": "Optional trust level: 'verbatim' (direct confirmation/quote) or 'summary' (synthesized/organized summary)",
                },
            },
            "required": ["scope", "title", "body"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
]


def handle_tool_call(
    name: str,
    arguments: dict[str, Any] | None,
    vault_path: str | Path | None = None,
    app_data_dir: Path | None = None,
) -> dict[str, Any]:
    args = arguments or {}
    vault = resolve_vault(vault_path, read_fallback=name != "memory_propose")
    if name == "memory_search":
        reader = VaultReader(vault)
        query_str = str(args.get("query") or "")
        project_str = str(args.get("project") or "")
        scope_str = str(args.get("scope") or "")
        items = reader.search(
            query=query_str,
            project=project_str,
            scope=scope_str,
            as_of=str(args.get("as_of") or "") or None,
            include_history=bool(args.get("include_history", False)),
            source_type=str(args.get("source_type") or ""),
        )
        data_dir = app_data_dir or store.app_data_dir()
        if query_str.strip():
            if items:
                store.record_card_recalls(
                    [c["id"] for c in items[:5]],
                    data_dir=data_dir,
                    timeout=0.05,
                    best_effort=True,
                )
            else:
                scope_hint = reader._normalize_scope_filter(scope_str, project_str)
                store.record_retrieval_gap(
                    query_str,
                    scope_hint=scope_hint,
                    source="mcp_search",
                    data_dir=data_dir,
                    timeout=0.05,
                    best_effort=True,
                )
        return {"count": len(items), "cards": items}

    if name == "memory_read":
        reader = VaultReader(vault)
        res = reader.read_card(
            str(args.get("card_id") or ""),
            project=str(args.get("project") or ""),
        )
        if res.get("id") and res["id"] != "handoff":
            data_dir = app_data_dir or store.app_data_dir()
            store.record_card_recalls(
                [str(res["id"])],
                data_dir=data_dir,
                timeout=0.05,
                best_effort=True,
            )
        return res

    if name == "memory_trace":
        reader = VaultReader(vault)
        return reader.trace_card(str(args.get("card_id") or ""))

    if name == "memory_propose":
        data_dir = app_data_dir or store.app_data_dir()
        with contextlib.closing(store.connect_db(data_dir)) as db, store.workspace_lock(data_dir):
            created = store.create_proposal(
                db,
                vault,
                scope=str(args.get("scope") or ""),
                title=str(args.get("title") or ""),
                body=str(args.get("body") or ""),
                effective_from=str(args.get("effective_from") or ""),
                supersedes=str(args.get("supersedes") or ""),
                quote=str(args.get("quote") or ""),
                use_when=args.get("use_when") or [],
                client=str(args.get("client") or "Agent MCP"),
                source_type=str(args.get("source_type") or ""),
                trust=str(args.get("trust") or ""),
            )
        return {
            "status": "queued",
            "proposal_id": created["id"],
            "state": created["state"],
            "scope": created["scope"],
            "title": created["title"],
            "effective_from": created["effective_from"],
            "source_type": created["source_type"],
            "trust": created["trust"],
            "message": "Queued in MemoryS review inbox (pending). Review and publish in MemoryS UI to commit to the vault.",
        }

    raise ValueError(f"Unknown tool: {name}")


def _read_message(stdin_buf) -> tuple[dict | None, str]:
    """Read one JSON-RPC message (supports newline-delimited JSON and Content-Length framing)."""
    while True:
        line = stdin_buf.readline()
        if not line:
            return None, "jsonl"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                header = stdin_buf.readline()
                if not header or header in (b"\r\n", b"\n"):
                    break
            body = stdin_buf.read(length)
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "jsonl"


def _write_message(stdout_buf, payload: dict, framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stdout_buf.write(header + encoded)
    else:
        stdout_buf.write(encoded + b"\n")
    stdout_buf.flush()


def serve_stdio() -> int:
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_message(stdin_buf)
        except Exception:
            break
        if msg is None:
            break

        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if req_id is None:
            continue

        if method == "initialize":
            client_proto = params.get("protocolVersion") or PROTOCOL_VERSION
            result = {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            }
            _write_message(stdout_buf, {"jsonrpc": "2.0", "id": req_id, "result": result}, framing)
        elif method == "ping":
            _write_message(stdout_buf, {"jsonrpc": "2.0", "id": req_id, "result": {}}, framing)
        elif method == "tools/list":
            _write_message(
                stdout_buf,
                {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}},
                framing,
            )
        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                out = handle_tool_call(tool_name, tool_args)
                result = {
                    "content": [
                        {"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}
                    ],
                    "isError": False,
                }
            except Exception as exc:
                result = {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                }
            _write_message(stdout_buf, {"jsonrpc": "2.0", "id": req_id, "result": result}, framing)
        else:
            _write_message(
                stdout_buf,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                },
                framing,
            )
    return 0


def main() -> int:
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
