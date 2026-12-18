"""Cross-platform unit tests for zero-config universal recall, Antigravity PreInvocation hook, and MCP fast-path."""
from __future__ import annotations

import contextlib
from datetime import date
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
from runtime import mcp_server, memory_cli, memory_reader as mr, memory_store as ms, service_library as lib
from runtime.recall_hook import recall


def _write_project(vault: Path, pid: str, title: str, aliases: list[str] | None = None, paths: list[str] | None = None) -> None:
    pdir = vault / "projects" / pid
    pdir.mkdir(parents=True, exist_ok=True)
    meta = {
        "project_id": pid,
        "title": title,
        "aliases": aliases if aliases is not None else [title],
        "paths": paths if paths is not None else [],
    }
    (pdir / "START.md").write_text(mr.dump_frontmatter(meta, f"# {title}\n"), encoding="utf-8")


def _write_card(vault: Path, relpath: str, meta: dict, body: str) -> None:
    target = vault / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(mr.dump_frontmatter(meta, body), encoding="utf-8")


class ZeroConfigRecallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.data_dir = self.base / "app-data"
        self.data_dir.mkdir()
        self.env = patch.dict(os.environ, {"MEMORYS_APP_DATA": str(self.data_dir)})
        self.env.start()
        self.vault = ms.init_vault(self.base / "vault", with_demo=False)
        self.other_dir = self.base / "unrelated-dir"
        self.other_dir.mkdir()
        self.today = date.today().isoformat()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_zero_config_project_card_recalled_from_unrelated_dir(self):
        _write_project(self.vault, "acme-billing", "Acme Billing", aliases=["Billing"], paths=[])
        _write_card(
            self.vault,
            "projects/acme-billing/d-grace.md",
            {
                "id": "d-acme-grace",
                "kind": "decision",
                "scope": "project/acme-billing",
                "status": "active",
                "summary": "Enterprise grace period extension policy",
                "use_when": ["grace period", "invoice suspension"],
                "effective_from": self.today,
            },
            "Enterprise accounts receive a 14-day grace period before suspension.",
        )

        out = recall({"prompt": "What is our grace period before invoice suspension?", "cwd": str(self.other_dir)}, self.vault)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("d-acme-grace", ctx)
        self.assertIn("14-day grace period", ctx)

    def test_no_blind_dump_on_generic_prompt_even_with_legacy_paths(self):
        work_dir = self.base / "work-repos"
        nested = work_dir / "random-tool"
        nested.mkdir(parents=True)
        _write_project(self.vault, "acme-crm", "AcmeCRM", aliases=["CRM", "leads"], paths=[str(work_dir)])
        _write_card(
            self.vault,
            "projects/acme-crm/d-routing.md",
            {
                "id": "d-acme-routing",
                "kind": "decision",
                "scope": "project/acme-crm",
                "status": "active",
                "summary": "Enterprise lead routing approval workflow",
                "use_when": ["lead routing", "territory approval"],
                "effective_from": "2026-11-24",
            },
            "Regional directors approve cross-territory routing within 72 hours.",
        )

        # Generic coding prompt inside mapped legacy directory -> 0 cards
        self.assertEqual(recall({"prompt": "How do I run git rebase -i HEAD~3?", "cwd": str(nested)}, self.vault), {})
        # Bare 2-digit number + generic time words must not hit 2026-11-24 / 72 hours
        self.assertEqual(
            recall({"prompt": "近 24 小时是周末，扫描一下最近一周的对话看看效果", "cwd": str(nested)}, self.vault),
            {},
        )

    def test_ascii_word_boundaries_prevent_false_leads_recall(self):
        _write_project(self.vault, "acme-crm", "AcmeCRM", aliases=["Acme-CRM", "leads", "CRM"], paths=[])
        _write_card(
            self.vault,
            "projects/acme-crm/d-lead-score.md",
            {
                "id": "d-acme-lead-score",
                "kind": "decision",
                "scope": "project/acme-crm",
                "status": "active",
                "summary": "Lead scoring threshold rules",
                "use_when": ["lead scoring", "MQL"],
                "effective_from": self.today,
            },
            "MQL threshold is 80 points.",
        )

        reader = mr.VaultReader(self.vault)
        self.assertEqual(reader.match_projects_in_text("this misleads the parser"), [])
        self.assertEqual(reader.match_projects_in_text("team leaders met today"), [])
        self.assertEqual(reader.match_projects_in_text("scrm integration"), [])
        self.assertEqual([p.project_id for p in reader.match_projects_in_text("Acme CRM rules")], ["acme-crm"])

        # "this leads to a bug" must NOT dump project cards even when `leads` is an alias
        self.assertEqual(recall({"prompt": "this leads to a bug", "cwd": str(self.other_dir)}, self.vault), {})

    def test_auto_cwd_repo_name_inference_and_ranking_boost(self):
        _write_project(self.vault, "alpha", "AlphaSvc")
        _write_project(self.vault, "beta", "BetaSvc")

        for pid, title, marker in (("alpha", "AlphaSvc", "ALPHA_CANARY"), ("beta", "BetaSvc", "BETA_CANARY")):
            _write_card(
                self.vault,
                f"projects/{pid}/d-deploy.md",
                {
                    "id": f"d-{pid}-deploy",
                    "kind": "decision",
                    "scope": f"project/{pid}",
                    "status": "active",
                    "summary": "Canary deployment rollout standard",
                    "use_when": ["canary deployment", "rollout standard"],
                    "effective_from": self.today,
                },
                f"{title} canary rollout requires {marker}.",
            )

        beta_repo = self.base / "BetaSvc"
        beta_sub = beta_repo / "services" / "api"
        beta_sub.mkdir(parents=True)
        (beta_repo / ".git").mkdir()

        alpha_repo = self.base / "AlphaSvc"
        alpha_sub = alpha_repo / "pkg"
        alpha_sub.mkdir(parents=True)
        (alpha_repo / ".git").write_text("gitdir: /fake\n", encoding="utf-8")

        reader = mr.VaultReader(self.vault)
        self.assertEqual([p.project_id for p in reader.infer_projects_from_cwd(str(beta_sub))], ["beta"])
        self.assertEqual([p.project_id for p in reader.infer_projects_from_cwd(str(alpha_sub))], ["alpha"])
        self.assertEqual(reader.infer_projects_from_cwd(str(self.other_dir)), [])

        out_beta = recall({"prompt": "What is our canary deployment rollout standard?", "cwd": str(beta_sub)}, self.vault)
        ctx_beta = out_beta["hookSpecificOutput"]["additionalContext"]
        self.assertLess(ctx_beta.index("d-beta-deploy"), ctx_beta.index("d-alpha-deploy"))

        out_alpha = recall({"prompt": "What is our canary deployment rollout standard?", "cwd": str(alpha_sub)}, self.vault)
        ctx_alpha = out_alpha["hookSpecificOutput"]["additionalContext"]
        self.assertLess(ctx_alpha.index("d-alpha-deploy"), ctx_alpha.index("d-beta-deploy"))

        self.assertEqual(recall({"prompt": "What should I eat for lunch?", "cwd": str(beta_sub)}, self.vault), {})

    def test_antigravity_pre_invocation_and_summary_to_full_body_dedup(self):
        _write_project(self.vault, "acme-ops", "AcmeOps", aliases=["Ops"])
        for i in range(4):
            _write_card(
                self.vault,
                f"projects/acme-ops/d-rule-{i}.md",
                {
                    "id": f"d-ops-{i}",
                    "kind": "decision",
                    "scope": "project/acme-ops",
                    "status": "active",
                    "summary": f"Role naming standard part {i}" if i == 0 else f"Ops rule {i}",
                    "use_when": ["role naming", "RBAC prefix"] if i == 0 else [f"topic{i}"],
                    "effective_from": self.today,
                },
                f"UNIQUE_BODY_MARKER_{i}: Use Role.Admin prefix for RBAC roles.",
            )

        artifact_dir = self.base / "ag-artifacts"
        artifact_dir.mkdir()

        # invocationNum > 0 returns {} immediately
        self.assertEqual(
            recall(
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 1,
                    "conversationId": "conv-1",
                    "artifactDirectoryPath": str(artifact_dir),
                    "lastUserInput": "What are the AcmeOps rules?",
                    "cwd": str(self.other_dir),
                },
                self.vault,
            ),
            {},
        )

        # Turn 1: explicit project overview -> summary-only (4 cards > 3)
        t1 = recall(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-1",
                "artifactDirectoryPath": str(artifact_dir),
                "lastUserInput": "What are the AcmeOps rules?",
                "cwd": str(self.other_dir),
            },
            self.vault,
        )
        msg1 = t1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Project Memory Overview: AcmeOps", msg1)
        self.assertIn("d-ops-0", msg1)
        self.assertNotIn("UNIQUE_BODY_MARKER_0", msg1)

        # Turn 1 repeat -> overview deduped
        t1_repeat = recall(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-1",
                "artifactDirectoryPath": str(artifact_dir),
                "lastUserInput": "List AcmeOps rules",
                "cwd": str(self.other_dir),
            },
            self.vault,
        )
        self.assertEqual(t1_repeat, {})

        # Turn 2: follow-up drill-down on role naming MUST deliver full body (not suppressed by summary-only!)
        t2 = recall(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-1",
                "artifactDirectoryPath": str(artifact_dir),
                "lastUserInput": "What is the RBAC prefix role naming standard?",
                "cwd": str(self.other_dir),
            },
            self.vault,
        )
        msg2 = t2["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("UNIQUE_BODY_MARKER_0", msg2)

        # Turn 3: repeating the same full-body query is deduped cleanly
        t3 = recall(
            {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "conv-1",
                "artifactDirectoryPath": str(artifact_dir),
                "lastUserInput": "What is the RBAC prefix role naming standard?",
                "cwd": str(self.other_dir),
            },
            self.vault,
        )
        self.assertEqual(t3, {})

    def test_connect_antigravity_and_disabled_hook_detection(self):
        fake_home = self.base / "home"
        fake_home.mkdir()
        hooks_path = fake_home / ".gemini" / "config" / "hooks.json"
        hooks_path.parent.mkdir(parents=True)
        hooks_path.write_text(
            json.dumps({"hooks": {"existing-guard": {"enabled": True, "PreInvocation": [{"command": "echo ok"}]}}}),
            encoding="utf-8",
        )

        memory_cli._connect_client("antigravity", self.vault, apply=True, home=fake_home)
        status = lib.client_integration_status(fake_home)
        self.assertTrue(status["antigravity"]["mcp"])
        self.assertTrue(status["antigravity"]["hook"])
        # Existing hook preserved
        saved_hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("existing-guard", saved_hooks["hooks"])

        # Disabled Antigravity hook must report False
        saved_hooks["hooks"]["memorys-recall"]["enabled"] = False
        hooks_path.write_text(json.dumps(saved_hooks), encoding="utf-8")
        self.assertFalse(lib.client_integration_status(fake_home)["antigravity"]["hook"])

        # Malformed JSON must fail closed (False), not crash
        hooks_path.write_text("{broken", encoding="utf-8")
        self.assertFalse(lib.client_integration_status(fake_home)["antigravity"]["hook"])

    def test_mcp_fast_path_instructions_are_restrained(self):
        self.assertIn("ONLY when the user explicitly", mcp_server.INSTRUCTIONS)
        propose_tool = next(t for t in mcp_server.TOOLS if t["name"] == "memory_propose")
        self.assertIn("one-off Q&A", propose_tool["description"])
        self.assertIn("secrets", propose_tool["description"])

    def test_recall_hook_provenance_annotation_and_owner_tie_break(self):
        _write_card(
            self.vault,
            "notes/domain/k-ext-retry.md",
            {
                "id": "k-z-ext-retry",
                "kind": "domain",
                "scope": "shared/domain",
                "status": "active",
                "source_type": "external_ref",
                "trust": "summary",
                "summary": "Invoice retry policy",
                "use_when": ["invoice retry policy"],
                "effective_from": self.today,
            },
            "External blog summary: retry invoices three times.",
        )
        _write_card(
            self.vault,
            "notes/domain/k-own-retry.md",
            {
                "id": "k-a-own-retry",
                "kind": "domain",
                "scope": "shared/domain",
                "status": "active",
                "source_type": "owner",
                "trust": "verbatim",
                "summary": "Invoice retry policy",
                "use_when": ["invoice retry policy"],
                "effective_from": self.today,
            },
            "Company confirmed rule: retry invoices at 24h and 72h.",
        )

        out = recall(
            {"prompt": "What is our invoice retry policy?", "cwd": str(self.other_dir)},
            self.vault,
            app_data_dir=self.data_dir,
        )
        ctx = out["hookSpecificOutput"]["additionalContext"]
        # Owner card wins tie-break even though card_id "k-a-..." sorts below "k-z-..."
        self.assertLess(ctx.index("k-a-own-retry"), ctx.index("k-z-ext-retry"))
        self.assertIn("external_ref", ctx)
        self.assertIn("reference only, not a binding owner rule", ctx)
        self.assertIn("do NOT treat them as binding owner-confirmed rules", ctx)
        self.assertIn("- [k-a-own-retry] Invoice retry policy", ctx)

    def test_recall_hook_telemetry_privacy_guard_and_locked_db_resilience(self):
        # Substantive zero-hit query logs gap; trivial chatter & secrets are dropped
        self.assertEqual(
            recall({"prompt": "hi", "cwd": str(self.other_dir)}, self.vault, app_data_dir=self.data_dir),
            {},
        )
        self.assertEqual(
            recall(
                {"prompt": "Check token sk-proj1234567890abcdef123456 billing policy", "cwd": str(self.other_dir)},
                self.vault,
                app_data_dir=self.data_dir,
            ),
            {},
        )
        self.assertEqual(
            recall(
                {"prompt": "企业退款口径是什么，请不要记录这个问题", "cwd": str(self.other_dir)},
                self.vault,
                app_data_dir=self.data_dir,
            ),
            {},
        )
        self.assertEqual(
            recall(
                {"prompt": "What is our enterprise SLA credit escalation policy?", "cwd": str(self.other_dir)},
                self.vault,
                app_data_dir=self.data_dir,
            ),
            {},
        )
        with contextlib.closing(ms.connect_db(self.data_dir)) as db:
            gaps = db.execute("SELECT query_text, source, miss_count FROM retrieval_gaps").fetchall()
            self.assertEqual(len(gaps), 1)
            self.assertEqual(gaps[0]["source"], "recall_hook")
            self.assertIn("SLA credit escalation", gaps[0]["query_text"])

        # Locked workspace.sqlite3 must NEVER fail or stall recall_hook
        _write_card(
            self.vault,
            "notes/preferences/p-style.md",
            {
                "id": "p-style",
                "kind": "preference",
                "scope": "shared/preferences",
                "status": "active",
                "summary": "Short replies",
                "effective_from": self.today,
            },
            "Keep replies concise.",
        )
        with contextlib.closing(
            sqlite3.connect(self.data_dir / "workspace.sqlite3", isolation_level=None)
        ) as blocker:
            blocker.execute("BEGIN EXCLUSIVE")
            try:
                t0 = time.monotonic()
                out = recall(
                    {"prompt": "What is our billing dunning workflow?", "cwd": str(self.other_dir)},
                    self.vault,
                    app_data_dir=self.data_dir,
                )
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                self.assertIn("Keep replies concise", out["hookSpecificOutput"]["additionalContext"])
                self.assertLess(elapsed_ms, 500.0)
            finally:
                blocker.execute("ROLLBACK")


if __name__ == "__main__":
    unittest.main()
