#!/usr/bin/env python3
"""Tests for engine/hub_export.py and `agent-env hub export`."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parent.parent / "engine"
sys.path.insert(0, str(ENGINE))

import agent_env  # noqa: E402
import habits  # noqa: E402
import hub_export  # noqa: E402


def sample_manifest() -> dict:
    return {
        "schema": 1,
        "sources": {
            "rules": "~/.agents/rules/AGENTS.md",
            "rules_src": "~/demo-env/rules-src",
            "skills": "~/.agents/skills",
            "hooks": "~/.agents/hooks",
        },
        "environments": {
            "mac": {"platform": "darwin"},
            "wsl": {"platform": "linux", "wsl": True},
        },
        "targets": [
            {
                "id": "mac/claude-code",
                "host": "claude-code",
                "env": "mac",
                "rules_output": "~/.agents/rules/AGENTS.md",
                "mcp_config": "~/.claude.json",
                "mcp": ["docs-mcp"],
                "hub": {"rules_paths": ["~/.claude/AGENTS.md"], "skills_roots": ["~/.claude/skills"]},
                "expect": [
                    {"kind": "contains", "habit": "hooks", "path": "~/.claude/settings.json", "text": "delete-guard"},
                ],
            },
            {
                "id": "mac/agy",
                "host": "agy",
                "env": "mac",
                "mcp_config": "~/.gemini/config/mcp_config.json",
                "mcp": ["docs-mcp", "local-api"],
                "hub": {
                    "skills_config": "~/.gemini/config/skills.json",
                    "skills_roots": ["~/.gemini/config/skills"],
                },
                "expect": [
                    {"kind": "link", "habit": "rules", "path": "~/.gemini/AGENTS.md", "to": "~/.agents/rules/AGENTS.md"},
                    {"kind": "contains", "habit": "hooks", "path": "~/.gemini/config/hooks.json", "text": "delete-guard"},
                ],
            },
            {
                "id": "mac/codex",
                "host": "codex",
                "env": "mac",
                "rule_limit_bytes": 32768,
                "mcp_config": "~/.codex/config.toml",
                "mcp": ["demo-tool"],
                "hub": {"skills_config": "~/.codex/config.toml", "hooks_path": "~/.codex/hooks.json"},
                "expect": [
                    {"kind": "link", "habit": "rules", "path": "~/.codex/AGENTS.md", "to": "~/.agents/rules/AGENTS.md"},
                ],
            },
            {
                "id": "mac/hermes",
                "host": "hermes",
                "env": "mac",
                "rule_limit_bytes": 20000,
                "rule_limit_unit": "chars",
                "output": "~/.hermes.md",
                "also_output": ["~/.hermes/AGENTS.md"],
                "skills_config": "~/.hermes/config.yaml",
                "company_skills_dir": "~/.hermes/skills",
                "mcp_config": "~/.hermes/config.yaml",
                "mcp": ["demo-tool"],
                "hub": {"hooks_path": "~/.hermes/hooks"},
            },
            {
                "id": "wsl/codex",
                "host": "codex",
                "env": "wsl",
                "mcp_config": "~/.codex/config.toml",
                "mcp": ["demo-tool"],
            },
        ],
        "mcp": {
            "docs-mcp": {
                "transport": "http",
                "url": "https://mcp.example.com/mcp",
                "env": [],
                "visibility": "public",
            },
            "demo-tool": {
                "transport": "stdio",
                "command": "demo-tool",
                "args": ["mcp", "-s", "user"],
                "env": ["DEMO_OPT"],
                "envs": ["mac", "wsl"],
                "visibility": "private",
            },
            "local-api": {
                "transport": "http",
                "url": "http://127.0.0.1:4100/api/mcp",
                "env": [],
                "auth_env": "LOCAL_API_TOKEN",
                "envs": ["mac"],
                "visibility": "private",
            },
        },
    }


class HubExportTests(unittest.TestCase):
    def test_build_hosts_registry_normalizes_aliases_and_fields(self):
        reg = hub_export.build_hosts_registry(sample_manifest(), "mac")
        self.assertEqual(reg["schemaVersion"], 1)
        self.assertEqual(reg["environment"], "mac")
        self.assertEqual(reg["sharedRulesPath"], "~/.agents/rules/AGENTS.md")
        self.assertEqual(reg["renderedFrom"], "~/demo-env/rules-src")
        self.assertEqual(
            reg["hub"],
            {
                "root": "~/.agents",
                "skillsDir": "~/.agents/skills",
                "mcpCatalogPath": "~/.agents/mcp/servers.json",
                "rulesPath": "~/.agents/rules/AGENTS.md",
                "rulesSource": "~/demo-env/rules-src",
                "hooksSource": "~/.agents/hooks",
            },
        )
        self.assertEqual(sorted(reg["hosts"].keys()), ["antigravity", "claude", "codex", "hermes"])
        self.assertEqual(reg["hosts"]["antigravity"]["skills"]["configPath"], "~/.gemini/config/skills.json")
        self.assertEqual(reg["hosts"]["antigravity"]["mcp"], {"path": "~/.gemini/config/mcp_config.json", "format": "json"})
        self.assertEqual(reg["hosts"]["codex"]["rules"]["limit"], {"value": 32768, "unit": "bytes"})
        self.assertEqual(reg["hosts"]["hermes"]["rules"]["limit"], {"value": 20000, "unit": "chars"})
        self.assertEqual(reg["hosts"]["hermes"]["rules"]["paths"], ["~/.hermes.md", "~/.hermes/AGENTS.md"])
        self.assertEqual(reg["hosts"]["hermes"]["mcp"], {"path": "~/.hermes/config.yaml", "format": "yaml"})
        self.assertEqual(reg["hosts"]["claude"]["rules"]["paths"], ["~/.claude/AGENTS.md"])
        self.assertEqual(reg["hosts"]["claude"]["hooks"], {"path": "~/.claude/settings.json"})

    def test_build_mcp_catalog_respects_envs_and_omits_secrets(self):
        mac_cat = hub_export.build_mcp_catalog(sample_manifest(), "mac")
        self.assertEqual(sorted(mac_cat["servers"].keys()), ["demo-tool", "docs-mcp", "local-api"])
        self.assertEqual(mac_cat["servers"]["docs-mcp"]["targets"], ["antigravity", "claude"])
        self.assertEqual(mac_cat["servers"]["local-api"]["authEnv"], "LOCAL_API_TOKEN")

        wsl_cat = hub_export.build_mcp_catalog(sample_manifest(), "wsl")
        self.assertEqual(sorted(wsl_cat["servers"].keys()), ["demo-tool", "docs-mcp"])
        self.assertNotIn("local-api", wsl_cat["servers"])

    def test_r1_01_rejects_inline_secrets_and_malformed_envs_without_leaking_values(self):
        secret = "SYNTHETIC_SECRET_VALUE_999"
        cases = [
            ("url userinfo", {"transport": "http", "url": f"https://user:{secret}@example.com/mcp", "env": []}),
            ("url query token", {"transport": "http", "url": f"https://example.com/mcp?token={secret}", "env": []}),
            ("url query code", {"transport": "http", "url": f"https://example.com/mcp?code={secret}", "env": []}),
            ("env assignment", {"transport": "stdio", "command": "demo", "env": [f"API_KEY={secret}"]}),
            ("auth_env literal", {"transport": "http", "url": "https://example.com/mcp", "auth_env": f"TOKEN={secret}"}),
            ("stdio auth_env", {"transport": "stdio", "command": "demo", "auth_env": "MY_TOKEN"}),
            ("args flag literal", {"transport": "stdio", "command": "demo", "args": ["--token", secret], "env": []}),
            ("args header literal", {"transport": "stdio", "command": "demo", "args": ["--header", f"Authorization: Bearer {secret}"], "env": []}),
            ("args header equals", {"transport": "stdio", "command": "demo", "args": [f"--header=Authorization: Bearer {secret}"], "env": []}),
            ("args embedded url userinfo", {"transport": "stdio", "command": "demo", "args": [f"https://user:{secret}@example.com/mcp"], "env": []}),
            ("args embedded url query", {"transport": "stdio", "command": "demo", "args": [f"--endpoint=https://example.com/mcp?token={secret}"], "env": []}),
            ("stdio missing command", {"transport": "stdio", "args": ["mcp"], "env": []}),
            ("http missing url", {"transport": "http", "env": []}),
            ("bad ipv6 url", {"transport": "http", "url": "http://[invalid-ipv6/mcp", "env": []}),
            ("bad port url", {"transport": "http", "url": "http://example.com:notaport/mcp", "env": []}),
            ("non-list envs", {"transport": "stdio", "command": "demo", "envs": "mac", "env": []}),
        ]
        for label, bad_spec in cases:
            m = sample_manifest()
            m["mcp"]["bad"] = bad_spec
            with self.subTest(label=label):
                with self.assertRaises(hub_export.HubExportError) as ctx:
                    hub_export.build_mcp_catalog(m, "wsl")
                self.assertIn("修复：", str(ctx.exception))
                self.assertNotIn(secret, str(ctx.exception))

    def test_r1_02_snapshots_before_overwrite_and_rolls_back_on_partial_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            out = Path(tmp) / "hub"
            (out / "mcp").mkdir(parents=True)
            hosts_file = out / "hosts.json"
            mcp_file = out / "mcp" / "servers.json"
            hosts_file.write_text('{"old":"hosts"}\n', encoding="utf-8")
            mcp_file.write_text('{"old":"mcp"}\n', encoding="utf-8")

            real_replace = os.replace
            calls = []

            def flaky_replace(src, dst):
                calls.append(Path(dst))
                if len(calls) == 2:
                    raise PermissionError("simulated second replace failure")
                return real_replace(src, dst)

            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}):
                with mock.patch.object(os, "replace", side_effect=flaky_replace):
                    with self.assertRaises(hub_export.HubExportError) as ctx:
                        hub_export.export_hub(sample_manifest(), "mac", out, write=True)
                self.assertIn("修复：", str(ctx.exception))
                self.assertIn("已恢复原有文件", str(ctx.exception))
                self.assertEqual(hosts_file.read_text(encoding="utf-8"), '{"old":"hosts"}\n')
                self.assertEqual(mcp_file.read_text(encoding="utf-8"), '{"old":"mcp"}\n')

                # When rollback also fails, error must NOT falsely claim recovery succeeded.
                fail_calls = []

                def double_fail_replace(src, dst):
                    fail_calls.append(Path(dst))
                    if len(fail_calls) >= 2:
                        raise PermissionError("simulated replace + rollback failure")
                    return real_replace(src, dst)

                with mock.patch.object(os, "replace", side_effect=double_fail_replace):
                    with self.assertRaises(hub_export.HubExportError) as ctx2:
                        hub_export.export_hub(sample_manifest(), "mac", out, write=True)
                self.assertIn("自动回滚", str(ctx2.exception))
                self.assertNotIn("已恢复原有文件", str(ctx2.exception))
                self.assertIn("rollback", str(ctx2.exception))

                # Restore old content and verify relative --out stores absolute paths in snapshot.json.
                hosts_file.write_text('{"old":"hosts"}\n', encoding="utf-8")
                mcp_file.write_text('{"old":"mcp"}\n', encoding="utf-8")
                prev_cwd = os.getcwd()
                try:
                    os.chdir(tmp)
                    res = hub_export.export_hub(sample_manifest(), "mac", Path("hub"), write=True)
                finally:
                    os.chdir(prev_cwd)
                self.assertTrue(res.get("snapshots"))
                metas = list((state / "agent-env" / "snapshots").rglob("snapshot.json"))
                self.assertTrue(metas)
                meta = json.loads(metas[-1].read_text(encoding="utf-8"))
                self.assertTrue(Path(meta["path"]).is_absolute())
                for recorded in meta["files"].values():
                    self.assertTrue(Path(recorded).is_absolute())

    def test_r1_03_symlink_parent_rules_src_keeps_read_rules_and_rendered_from(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_base = root / "real"
            (real_base / "sub").mkdir(parents=True)
            (real_base / "rules-src").mkdir()
            (real_base / "rules-src" / "public.md").write_text("# Global\n\n## A\nhello\n", encoding="utf-8")
            (root / "manifest_dir").mkdir()
            link_sub = root / "manifest_dir" / "link"
            link_sub.symlink_to(real_base / "sub")
            manifest_file = root / "manifest_dir" / "habits.toml"
            manifest_file.write_text(
                'schema = 1\n'
                '[sources]\n'
                'rules_src = "link/../rules-src"\n'
                '[rule_sections."__preamble__"]\nroles = ["cli"]\nvisibility = "public"\n'
                '[rule_sections."A"]\nroles = ["cli"]\nvisibility = "public"\n',
                encoding="utf-8",
            )
            loaded = habits.load_manifest(manifest_file)
            text = habits.read_rules(loaded)
            self.assertIsNotNone(text)
            self.assertIn("hello", text)
            reg = hub_export.build_hosts_registry(loaded, "mac")
            self.assertEqual(Path(os.path.expanduser(reg["renderedFrom"])).resolve(), (real_base / "rules-src").resolve())

    def test_r1_04_extensionless_codex_mcp_config_uses_host_reader_format(self):
        m = sample_manifest()
        for t in m["targets"]:
            if t["id"] == "mac/codex":
                t["mcp_config"] = "~/.codex/custom_config_without_ext"
        reg = hub_export.build_hosts_registry(m, "mac")
        self.assertEqual(reg["hosts"]["codex"]["mcp"], {"path": "~/.codex/custom_config_without_ext", "format": "toml"})

    def test_r1_05_host_alias_collision_fails_explicitly_regardless_of_order(self):
        t1 = {"id": "mac/claude-code", "host": "claude-code", "env": "mac", "mcp_config": "~/.claude.json"}
        t2 = {"id": "mac/claude", "host": "claude", "env": "mac", "rules_output": "~/.agents/rules/AGENTS.md"}
        for pair in ([t1, t2], [t2, t1]):
            m = sample_manifest()
            m["targets"] = pair
            with self.assertRaises(hub_export.HubExportError) as ctx:
                hub_export.build_hosts_registry(m, "mac")
            self.assertIn("mac/claude-code", str(ctx.exception))
            self.assertIn("mac/claude", str(ctx.exception))

    def test_export_hub_dry_run_write_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            out = Path(tmp) / "hub"
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}):
                dry = hub_export.export_hub(sample_manifest(), "mac", out, write=False)
                self.assertEqual([f["status"] for f in dry["files"]], ["would_write", "would_write"])
                self.assertFalse((out / "hosts.json").exists())

                written = hub_export.export_hub(sample_manifest(), "mac", out, write=True)
                self.assertEqual([f["status"] for f in written["files"]], ["written", "written"])
                hosts_raw = (out / "hosts.json").read_text(encoding="utf-8")
                mcp_raw = (out / "mcp" / "servers.json").read_text(encoding="utf-8")
                self.assertEqual(json.loads(hosts_raw)["hosts"]["codex"]["mcp"]["format"], "toml")
                self.assertIn("docs-mcp", json.loads(mcp_raw)["servers"])

                again = hub_export.export_hub(sample_manifest(), "mac", out, write=True)
                self.assertEqual([f["status"] for f in again["files"]], ["unchanged", "unchanged"])

    def test_cli_hub_export_reports_actionable_error_on_validation_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_file = Path(tmp) / "habits.toml"
            manifest_file.write_text(
                'schema = 1\n'
                '[environments.mac]\nplatform = "darwin"\n'
                '[mcp.bad]\ntransport = "http"\nurl = "https://example.com/mcp?token=LEAK_ME_123"\nenv = []\n',
                encoding="utf-8",
            )
            out_buf, err_buf = io.StringIO(), io.StringIO()
            rc = agent_env.main(["hub", "export", "--manifest", str(manifest_file), "--env", "mac", "--out", tmp], out=out_buf, err=err_buf)
            self.assertEqual(rc, 1)
            self.assertIn("修复：", err_buf.getvalue())
            self.assertNotIn("LEAK_ME_123", err_buf.getvalue())

    def test_r1_03_04_07_symlinks_rejected_out_scoped_snapshots_and_raw_bytes_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            out_a = Path(tmp) / "hub-a"
            out_b = Path(tmp) / "hub-b"
            out_a.mkdir()
            (out_a / "hosts.json").symlink_to(Path(tmp) / "does-not-exist")
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}):
                with self.assertRaises(hub_export.HubExportError) as ctx:
                    hub_export.export_hub(sample_manifest(), "mac", out_a, write=True)
                self.assertIn("符号链接", str(ctx.exception))
                self.assertTrue((out_a / "hosts.json").is_symlink())
                self.assertFalse((out_a / "mcp" / "servers.json").exists())

                # CRLF differs from LF at byte level; non-UTF-8 bytes restore cleanly on rollback.
                (out_a / "hosts.json").unlink()
                (out_a / "mcp").mkdir(parents=True)
                good_res = hub_export.export_hub(sample_manifest(), "mac", out_a, write=True)
                self.assertEqual([f["status"] for f in good_res["files"]], ["written", "written"])
                lf_bytes = (out_a / "hosts.json").read_bytes()
                (out_a / "hosts.json").write_bytes(lf_bytes.replace(b"\n", b"\r\n"))
                dry_crlf = hub_export.export_hub(sample_manifest(), "mac", out_a, write=False)
                self.assertEqual(dry_crlf["files"][0]["status"], "would_write")

                bad_utf8 = b"\xff\xfe{not-utf8}\n"
                (out_a / "hosts.json").write_bytes(bad_utf8)
                (out_a / "mcp" / "servers.json").write_text('{"stale":1}\n', encoding="utf-8")
                real_replace = os.replace
                calls = []

                def fail_second(src, dst):
                    calls.append(dst)
                    if len(calls) == 2:
                        raise PermissionError("boom")
                    return real_replace(src, dst)

                with mock.patch.object(os, "replace", side_effect=fail_second):
                    with self.assertRaises(hub_export.HubExportError):
                        hub_export.export_hub(sample_manifest(), "mac", out_a, write=True)
                self.assertEqual((out_a / "hosts.json").read_bytes(), bad_utf8)

                # Distinct --out dirs get distinct snapshot targets so rollback for A never touches B.
                (out_a / "hosts.json").write_text('{"a":1}\n', encoding="utf-8")
                (out_b / "mcp").mkdir(parents=True)
                (out_b / "hosts.json").write_text('{"b":1}\n', encoding="utf-8")
                res_a = hub_export.export_hub(sample_manifest(), "mac", out_a, write=True)
                res_b = hub_export.export_hub(sample_manifest(), "mac", out_b, write=True)
                self.assertNotEqual(Path(res_a["snapshots"][0]).parent.name, Path(res_b["snapshots"][0]).parent.name)
                # Lockfile stays in state_dir, keeping out_dir free of stray lock files.
                self.assertFalse((out_a / ".hub-export.lock").exists())
                self.assertTrue(list((state / "agent-env" / "locks").glob("hub-export-*.lock")))


if __name__ == "__main__":
    unittest.main()
