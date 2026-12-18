"""Cross-platform unit tests for Auto-Capture MVP engine, pre-LLM sanitizer, negative-feedback dedup, and backend/CLI."""
from __future__ import annotations

import contextlib
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import socket
import threading
import time
import tempfile
import unittest
from unittest.mock import patch

from runtime import auto_capture, memory_cli, memory_reader as mr, memory_store as ms, service_backend as b


@contextlib.contextmanager
def skip_if_bind_denied():
    bind = socket.socket.bind

    def bind_loopback(sock, address):
        try:
            return bind(sock, address)
        except PermissionError as exc:
            raise unittest.SkipTest(f"Loopback bind denied: {exc}") from exc

    with patch.object(socket.socket, "bind", bind_loopback):
        yield


class MockCaptureLLM(BaseHTTPRequestHandler):
    received_payloads: list[dict] = []
    next_response: dict = {"candidates": []}

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body = json.loads(raw.decode("utf-8"))
        MockCaptureLLM.received_payloads.append(body)
        reply = json.dumps(MockCaptureLLM.next_response, ensure_ascii=False)
        out = json.dumps({"choices": [{"message": {"content": reply}}]}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def _age_file(path: Path, minutes_ago: float = 15.0) -> None:
    ts = time.time() - minutes_ago * 60.0
    os.utime(path, (ts, ts))


class AutoCaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.vault = ms.init_vault(self.base / "vault", with_demo=False)
        self.data_dir = self.base / "data"
        self.data_dir.mkdir()
        self.db_path = self.data_dir / "workspace.sqlite3"
        self.roots = {
            "codex": self.base / "sessions" / "codex",
            "claude": self.base / "sessions" / "claude",
            "antigravity": self.base / "sessions" / "antigravity",
        }
        for p in self.roots.values():
            p.mkdir(parents=True)
        MockCaptureLLM.received_payloads = []
        MockCaptureLLM.next_response = {"candidates": []}

    def _start_mock_server(self):
        with skip_if_bind_denied():
            srv = HTTPServer(("127.0.0.1", 0), MockCaptureLLM)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}/v1"

    def test_parse_all_three_clients_and_strip_noise(self):
        # Codex
        codex_file = self.roots["codex"] / "2026" / "12" / "rollout-1.jsonl"
        codex_file.parent.mkdir(parents=True)
        codex_file.write_text(
            "\n".join(
                [
                    json.dumps({"type": "session_meta", "payload": {"id": "cx-1", "cwd": "/work/acme"}}),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "user",
                                "content": [
                                    {"type": "input_text", "text": "# AGENTS.md instructions boilerplate"},
                                    {"type": "input_text", "text": "From now on always use camelCase for JSON fields."},
                                ],
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "phase": "commentary",
                                "content": [{"type": "output_text", "text": "Thinking..."}],
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "Confirmed: use camelCase for JSON fields."}],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        _age_file(codex_file)

        # Claude Code
        claude_file = self.roots["claude"] / "proj-a" / "sess-1.jsonl"
        claude_file.parent.mkdir(parents=True)
        claude_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "user",
                            "sessionId": "cl-1",
                            "cwd": "/work/acme",
                            "message": {"content": [{"type": "text", "text": "<system-reminder>skip</system-reminder>Remember: never force-push main."}]},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {"content": [{"type": "tool_use", "name": "bash"}, {"type": "text", "text": "Intermediate tool call"}]},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {"content": [{"type": "text", "text": "Understood: never force-push main."}]},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        _age_file(claude_file)

        # Antigravity
        ag_file = self.roots["antigravity"] / "ag-conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
        ag_file.parent.mkdir(parents=True)
        ag_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "source": "USER_EXPLICIT",
                            "content": "<USER_REQUEST>以后默认使用 UTC 时间戳存储审计日志。</USER_REQUEST>",
                        }
                    ),
                    json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read"}], "content": "Reading..."}),
                    json.dumps({"type": "PLANNER_RESPONSE", "content": "好的，审计日志统一采用 UTC 时间戳。"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        _age_file(ag_file)

        res = auto_capture.run_capture(
            self.vault,
            self.db_path,
            dry_run=True,
            l1_only=True,
            source_roots=self.roots,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["scanned_sessions"], 3)
        self.assertEqual(res["l1_matched_sessions"], 3)
        self.assertEqual(res["by_client"], {"codex": 1, "claude": 1, "antigravity": 1})
        self.assertFalse(self.db_path.exists())

    def test_pre_llm_opt_out_and_secret_redaction_before_truncation(self):
        # Long turn (>2500 chars) with opt-out at tail must drop entire turn before LLM
        long_body = "Remember our internal policy: " + ("detail " * 400) + "Please do not remember this."
        turns = [auto_capture.Turn("user", long_body, 0)]
        kept, _redacted, dropped = auto_capture.sanitize_turns(turns)
        self.assertEqual(dropped, 1)
        self.assertEqual(kept, [])

        # CJK-adjacent secrets, JSON quoted secrets, special-char password, URL auth, unclosed encrypted PEM
        samples = [
            "请用密钥sk-proj1234567890abcdef123456测试",
            "我的令牌ghp_1234567890abcdefghij1234",
            "Authorization: bearer abcdef1234567890abcdef",
            '{"password": "SuperSecretPass999", "api_key": "abc1234567890xyz9876"}',
            "password=P@ss!#w0rd$2026 and https://alice:secret123@git.example.com/repo",
            "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,1234567890ABCDEF\n\nMIIEpAIBAAKCAQEA1234567890abcdef\nNormal prose after blank.",
        ]
        for raw in samples:
            cleaned, count = auto_capture.sanitize_text(raw)
            self.assertGreater(count, 0, msg=f"Failed to redact: {raw}")
            for leak in ("sk-proj1234567890", "ghp_1234567890", "abcdef1234567890", "SuperSecretPass999", "P@ss!#w0rd$2026", "alice:secret123", "MIIEpAIBAAKCAQEA"):
                self.assertNotIn(leak, cleaned)
        # Validate store gate catches CJK-adjacent secrets & EN opt-out too
        with self.assertRaises(ValueError):
            ms.validate_proposal_text("Test", "请用密钥sk-proj1234567890abcdef123456测试")
        with self.assertRaises(ValueError):
            ms.validate_proposal_text("Test", "Keep this private please")

    def test_l2_capture_cursor_idempotency_and_negative_feedback_dedup(self):
        url = self._start_mock_server()
        ag_file = self.roots["antigravity"] / "sess-l2" / ".system_generated" / "logs" / "transcript.jsonl"
        ag_file.parent.mkdir(parents=True)
        quote = "From now on, all public JSON API fields must use camelCase naming."
        ag_file.write_text(
            json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": f"<USER_REQUEST>{quote}</USER_REQUEST>"}) + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "content": "Confirmed: use camelCase for all public JSON fields."}) + "\n",
            encoding="utf-8",
        )
        _age_file(ag_file)

        MockCaptureLLM.next_response = {
            "candidates": [
                {
                    "scope": "shared/methods",
                    "title": "Public JSON camelCase convention",
                    "body": "All public JSON API fields must use camelCase naming instead of snake_case.",
                    "effective_from": date.today().isoformat(),
                    "supersedes": "",
                    "quote": quote,
                    "use_when": ["JSON", "camelCase"],
                    "confidence": 0.92,
                },
                {
                    "scope": "shared/methods",
                    "title": "Low confidence guess",
                    "body": "Should be dropped by threshold.",
                    "quote": quote,
                    "confidence": 0.40,
                },
            ]
        }

        cfg = {"provider": "Mock", "url": url, "model": "mock-llm", "api_key": ""}

        # 1. Dry run must not mutate DB
        dry = auto_capture.run_capture(self.vault, self.db_path, model_config=cfg, dry_run=True, source_roots=self.roots)
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["created_count"], 0)
        self.assertEqual(len(dry["candidates"]), 1)
        self.assertEqual(dry["candidates"][0]["status"], "dry_run")
        self.assertFalse(self.db_path.exists())

        # 2. Real capture creates 1 proposal and advances cursor
        real = auto_capture.run_capture(self.vault, self.db_path, model_config=cfg, dry_run=False, source_roots=self.roots)
        self.assertTrue(real["ok"])
        self.assertEqual(real["created_count"], 1)
        pid = real["candidates"][0]["proposal_id"]
        self.assertTrue(pid)

        # 3. Second run skips unchanged session
        again = auto_capture.run_capture(self.vault, self.db_path, model_config=cfg, dry_run=False, source_roots=self.roots)
        self.assertEqual(again["skipped_unchanged_sessions"], 1)
        self.assertEqual(again["llm_calls"], 0)

        # 4. Ignore the proposal, append new turn, and reword title -> negative-feedback dedup MUST block re-creation!
        with contextlib.closing(ms.connect_db_file(self.db_path)) as db:
            ms.ignore_proposal(db, pid, self.vault)

        with ag_file.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": f"<USER_REQUEST>Again: {quote}</USER_REQUEST>"}) + "\n"
            )
        _age_file(ag_file)

        MockCaptureLLM.next_response = {
            "candidates": [
                {
                    "scope": "shared/methods",
                    "title": "JSON API camelCase naming standard",
                    "body": "All public JSON API fields must use camelCase naming instead of snake_case.",
                    "quote": quote,
                    "confidence": 0.95,
                }
            ]
        }
        third = auto_capture.run_capture(self.vault, self.db_path, model_config=cfg, dry_run=False, source_roots=self.roots)
        self.assertEqual(third["created_count"], 0)
        self.assertEqual(third["deduped_count"], 1)

    def test_backend_capture_action_auto_capture_config_and_preserve_paths(self):
        with patch.multiple(b, BASE=self.data_dir, HOME=self.base), contextlib.closing(b.connect(self.data_dir)) as db:
            # autoCaptureOnOpen persists and survives partial saveConfig
            saved = b.dispatch(db, "saveConfig", {**b.DEFAULT, "autoCaptureOnOpen": True}, "", vault=self.vault)
            self.assertTrue(saved["autoCaptureOnOpen"])
            saved2 = b.dispatch(db, "saveConfig", {"provider": "Custom", "url": "https://api.example.com/v1", "model": "m1"}, "", vault=self.vault)
            self.assertTrue(saved2["autoCaptureOnOpen"])

            # saveProjectMeta omitting paths preserves existing paths
            p = b.dispatch(db, "createProposal", {"scope": "project/new:DemoApp", "title": "Rule 1", "body": "Body 1"}, "", vault=self.vault)["id"]
            b.dispatch(db, "publish", {"ids": [p]}, "", vault=self.vault)
            b.dispatch(db, "saveProjectMeta", {"project_id": "demoapp", "aliases": ["DemoApp"], "paths": ["/legacy/dir"]}, "", vault=self.vault)
            updated = b.dispatch(db, "saveProjectMeta", {"project_id": "demoapp", "aliases": ["DemoApp", "DA"]}, "", vault=self.vault)
            self.assertEqual(updated["aliases"], ["DemoApp", "DA"])
            self.assertEqual(updated["paths"], ["/legacy/dir"])

            # capture action via backend (l1_only) & snapshot includes captureStatus
            with patch.object(auto_capture, "_default_source_roots", return_value=self.roots):
                cap = b.dispatch(db, "capture", {"dry_run": True, "l1_only": True}, "", vault=self.vault)
            self.assertTrue(cap["ok"])
            snap = b.dispatch(db, "snapshot", {}, "", vault=self.vault)
            self.assertIn("captureStatus", snap)
            self.assertIn("antigravity", snap["integrations"])

            # Special-character path (#) must open read-only safely without creating stray files
            hash_dir = self.base / "dir #1"
            hash_dir.mkdir()
            hash_db = hash_dir / "workspace.sqlite3"
            with contextlib.closing(ms.connect_db_file(hash_db)):
                pass
            status = auto_capture.get_capture_status(hash_db, vault_path=self.vault)
            self.assertEqual(status["tracked_sessions"], 0)
            self.assertFalse((self.base / "dir ").exists())

    def test_cli_capture_dry_run_l1_only(self):
        with patch.object(auto_capture, "_default_source_roots", return_value=self.roots):
            with patch.dict(os.environ, {"MEMORYS_APP_DATA": str(self.data_dir), "MEMORYS_VAULT": str(self.vault)}):
                rc = memory_cli.main(["--vault", str(self.vault), "capture", "--since", "7d", "--dry-run", "--l1-only", "--json"])
                self.assertEqual(rc, 0)

    def test_l2_capture_tags_external_refs_and_ai_summaries(self):
        url = self._start_mock_server()
        ag_file = self.roots["antigravity"] / "sess-ext" / ".system_generated" / "logs" / "transcript.jsonl"
        ag_file.parent.mkdir(parents=True)
        user_msg = (
            "我看到一篇 Stripe 博客文章 https://stripe.com/blog/dunning 提到以后可以参考这个规则来设计重试节奏。"
        )
        assistant_msg = (
            "总结这篇外部文章的核心做法：在付款失败后第 1、3、5、7 天进行智能重试，并在第 7 天发送人工提醒。"
        )
        ag_file.write_text(
            json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": f"<USER_REQUEST>{user_msg}</USER_REQUEST>"})
            + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "content": assistant_msg})
            + "\n",
            encoding="utf-8",
        )
        _age_file(ag_file)

        # Even if LLM mistakenly marks the external article / AI summary as owner + verbatim,
        # deterministic post-processing must tag it external_ref + summary.
        MockCaptureLLM.next_response = {
            "candidates": [
                {
                    "scope": "shared/domain",
                    "title": "Stripe 博客智能重试策略",
                    "body": "在付款失败后第 1、3、5、7 天进行智能重试，并在第 7 天发送人工提醒。",
                    "effective_from": date.today().isoformat(),
                    "source_type": "owner",
                    "trust": "verbatim",
                    "quote": assistant_msg,
                    "use_when": ["重试", "dunning"],
                    "confidence": 0.91,
                }
            ]
        }

        cfg = {"provider": "Mock", "url": url, "model": "mock-llm", "api_key": ""}
        res = auto_capture.run_capture(
            self.vault,
            self.db_path,
            model_config=cfg,
            dry_run=False,
            source_roots=self.roots,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["created_count"], 1)
        self.assertEqual(res["candidates"][0]["source_type"], "external_ref")
        self.assertEqual(res["candidates"][0]["trust"], "summary")

        sys_prompt = MockCaptureLLM.received_payloads[-1]["messages"][0]["content"]
        self.assertIn("external_ref", sys_prompt)
        self.assertIn("summary", sys_prompt)

        with contextlib.closing(ms.connect_db_file(self.db_path)) as db:
            listed = ms.list_proposals(db, mr.VaultReader(self.vault))
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["source_type"], "external_ref")
            self.assertEqual(listed[0]["trust"], "summary")


if __name__ == "__main__":
    unittest.main()
