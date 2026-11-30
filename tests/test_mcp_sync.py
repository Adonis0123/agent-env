import json
import os
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "engine"
sys.path.insert(0, str(ENGINE))

import agent_env  # noqa: E402
import habits_check  # noqa: E402
import hub_export  # noqa: E402
import mcp as mcp_mod  # noqa: E402
import mcp_sync  # noqa: E402


class McpSyncTests(unittest.TestCase):
    def _base_manifest(self, tmp: Path) -> dict:
        return {
            "schema": 1,
            "roles": ["cli", "bot"],
            "visibility": ["public", "private"],
            "environments": {
                "mac": {"platform": "darwin"},
                "ecs": {"platform": "linux", "deny_visibility": ["private"]},
            },
            "mcp": {
                "deepwiki": {
                    "transport": "http",
                    "url": "https://mcp.deepwiki.com/mcp",
                    "env": [],
                    "visibility": "public",
                    "auth_class": "unauthenticated",
                },
                "figma": {
                    "transport": "http",
                    "url": "https://mcp.figma.com/mcp",
                    "env": [],
                    "visibility": "public",
                    "auth_class": "host-native-oauth",
                },
                "kimi-cu": {
                    "transport": "stdio",
                    "command": "kimi-cu",
                    "args": ["mcp", "-s", "user"],
                    "env": [],
                    "visibility": "private",
                    "auth_class": "unauthenticated",
                },
                "figma-rest": {
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "figma-developer-mcp@0.13.2", "--stdio"],
                    "env": ["FIGMA_API_KEY"],
                    "visibility": "private",
                    "auth_class": "static-secret",
                },
                "local_api": {
                    "transport": "http",
                    "url": "http://127.0.0.1:3300/api/mcp",
                    "env": [],
                    "auth_env": "LOCAL_API_MCP_TOKEN",
                    "visibility": "private",
                    "auth_class": "static-secret",
                },
                "cloud_oauth": {
                    "transport": "http",
                    "url": "https://mcp.example.com/mcp",
                    "env": [],
                    "visibility": "private",
                    "auth_class": "delegated-oauth",
                    "delivery": "shared-facade",
                    "facade_link": "cloud-oauth-mcp",
                },
            },
            "targets": [],
        }

    def test_hub_export_emits_additive_v1_fields_and_enforces_deny_visibility(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            m = self._base_manifest(tmp)
            m["targets"] = [
                {
                    "id": "mac/codex",
                    "host": "codex",
                    "env": "mac",
                    "mcp_config": str(tmp / "codex.toml"),
                    "mcp": ["deepwiki", "cloud_oauth"],
                    "mcp_delivery": {"cloud_oauth": "native"},
                },
                {
                    "id": "ecs/hermes",
                    "host": "hermes",
                    "env": "ecs",
                    "mcp_config": str(tmp / "hermes.yaml"),
                    "mcp": ["deepwiki"],
                },
            ]
            mac_cat = hub_export.build_mcp_catalog(m, "mac")
            self.assertEqual(mac_cat["schemaVersion"], 1)
            self.assertEqual(mac_cat["servers"]["cloud_oauth"]["authClass"], "delegated-oauth")
            self.assertEqual(mac_cat["servers"]["cloud_oauth"]["delivery"], "shared-facade")
            self.assertEqual(mac_cat["servers"]["cloud_oauth"]["facadeLink"], "cloud-oauth-mcp")
            self.assertEqual(mac_cat["servers"]["cloud_oauth"]["targetDelivery"], {"codex": "native"})

            ecs_cat = hub_export.build_mcp_catalog(m, "ecs")
            self.assertIn("deepwiki", ecs_cat["servers"])
            self.assertNotIn("cloud_oauth", ecs_cat["servers"])
            self.assertNotIn("kimi-cu", ecs_cat["servers"])

    def test_json_hosts_preserve_extensions_unmanaged_and_local_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            pi_cfg = tmp / "pi.json"
            pi_cfg.write_text(
                json.dumps(
                    {
                        "autoEnableCodemode": False,
                        "mcpServers": {
                            "kimi-cu": {
                                "command": "/Applications/KimiCU.app/Contents/MacOS/kimi-cu",
                                "args": ["mcp", "-s", "user"],
                                "exposure": "direct",
                            },
                            "figma": {
                                "url": "https://mcp.figma.com/mcp",
                                "enabled": False,
                            },
                            "custom-local": {
                                "command": "my-custom-mcp",
                                "args": [],
                            },
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            agy_cfg = tmp / "agy.json"
            agy_cfg.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")

            m = self._base_manifest(tmp)
            pi_target = {
                "id": "mac/pi",
                "host": "pi",
                "env": "mac",
                "mcp_config": str(pi_cfg),
                "mcp": ["kimi-cu", "deepwiki", "figma", "figma-rest", "local_api", "cloud_oauth"],
            }
            agy_target = {
                "id": "mac/agy",
                "host": "agy",
                "env": "mac",
                "mcp_config": str(agy_cfg),
                "mcp": ["deepwiki", "kimi-cu"],
            }
            m["targets"] = [pi_target, agy_target]

            # Dry run does not mutate disk
            dry = mcp_sync.sync_target(m, pi_target, write=False, state_root=state_root)
            self.assertEqual(dry["status"], "would_write")
            self.assertNotIn("deepwiki", json.loads(pi_cfg.read_text())["mcpServers"])

            # Real write
            res = mcp_sync.sync_target(m, pi_target, write=True, state_root=state_root)
            self.assertEqual(res["status"], "written")
            data = json.loads(pi_cfg.read_text())
            self.assertFalse(data["autoEnableCodemode"])
            # Preserved .app executable path and host extension field
            self.assertEqual(data["mcpServers"]["kimi-cu"]["command"], "/Applications/KimiCU.app/Contents/MacOS/kimi-cu")
            self.assertEqual(data["mcpServers"]["kimi-cu"]["exposure"], "direct")
            # Added deepwiki and figma-rest with env placeholder (no plaintext)
            self.assertEqual(data["mcpServers"]["deepwiki"]["url"], "https://mcp.deepwiki.com/mcp")
            self.assertEqual(data["mcpServers"]["figma-rest"]["env"]["FIGMA_API_KEY"], "${FIGMA_API_KEY}")
            # Preserved local disabled figma and recorded conflict
            self.assertFalse(data["mcpServers"]["figma"]["enabled"])
            self.assertTrue(any(c["kind"] == "local_disabled" and c["server"] == "figma" for c in res["conflicts"]))
            # Preserved unmanaged custom-local
            self.assertIn("custom-local", data["mcpServers"])
            # Skipped local_api (unsupported_auth_env) and cloud_oauth (shared-facade)
            self.assertNotIn("local_api", data["mcpServers"])
            self.assertNotIn("cloud_oauth", data["mcpServers"])
            self.assertTrue(any(a["server"] == "local_api" and a["action"] == "skipped" for a in res["actions"]))
            self.assertTrue(any(a["server"] == "cloud_oauth" and a["action"] == "shared_facade" for a in res["actions"]))

            # Second write is idempotent unchanged
            res2 = mcp_sync.sync_target(m, pi_target, write=True, state_root=state_root)
            self.assertEqual(res2["status"], "unchanged")

            # Antigravity uses serverUrl + disabled: false
            agy_res = mcp_sync.sync_target(m, agy_target, write=True, state_root=state_root)
            self.assertEqual(agy_res["status"], "written")
            agy_data = json.loads(agy_cfg.read_text())
            self.assertEqual(agy_data["mcpServers"]["deepwiki"]["serverUrl"], "https://mcp.deepwiki.com/mcp")
            self.assertFalse(agy_data["mcpServers"]["deepwiki"]["disabled"])
            self.assertNotIn("url", agy_data["mcpServers"]["deepwiki"])

    def test_codex_surgical_toml_preserves_comments_gate_and_extensions(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            codex_cfg = tmp / "config.toml"
            codex_cfg.write_text(
                '# top comment\nmodel = "gpt-5.4"\n\n'
                "# BEGIN skills-manager gate\n[[skills.config]]\npath = \"/tmp/a\"\nenabled = false\n# END skills-manager gate\n\n"
                "[mcp_servers.node_repl]\ncommand = \"node_repl\"\nstartup_timeout_sec = 120\n\n"
                "[mcp_servers.figma]\nurl = \"https://mcp.figma.com/mcp\"\nenabled = false\n\n"
                "[mcp_servers.kimi-cu]\ncommand = \"/Applications/KimiCU.app/Contents/MacOS/kimi-cu\"\nargs = [\"mcp\", \"-s\", \"user\"]\nstartup_timeout_sec = 30\n",
                encoding="utf-8",
            )
            m = self._base_manifest(tmp)
            target = {
                "id": "mac/codex",
                "host": "codex",
                "env": "mac",
                "mcp_config": str(codex_cfg),
                "mcp": ["kimi-cu", "local_api", "cloud_oauth"],
                "mcp_delivery": {"cloud_oauth": "native"},
            }
            res = mcp_sync.sync_target(m, target, write=True, state_root=state_root)
            self.assertEqual(res["status"], "written")
            text = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("# top comment", text)
            self.assertIn("# BEGIN skills-manager gate", text)
            self.assertIn("# END skills-manager gate", text)
            parsed = tomllib.loads(text)
            self.assertEqual(parsed["mcp_servers"]["node_repl"]["startup_timeout_sec"], 120)
            self.assertFalse(parsed["mcp_servers"]["figma"]["enabled"])
            self.assertEqual(parsed["mcp_servers"]["kimi-cu"]["command"], "/Applications/KimiCU.app/Contents/MacOS/kimi-cu")
            self.assertEqual(parsed["mcp_servers"]["kimi-cu"]["startup_timeout_sec"], 30)
            self.assertEqual(parsed["mcp_servers"]["local_api"]["bearer_token_env_var"], "LOCAL_API_MCP_TOKEN")
            self.assertEqual(parsed["mcp_servers"]["cloud_oauth"]["url"], "https://mcp.example.com/mcp")
            # Idempotent second run
            res2 = mcp_sync.sync_target(m, target, write=True, state_root=state_root)
            self.assertEqual(res2["status"], "unchanged")

    def test_grok_plugin_overlap_and_atomic_compat_disable(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            proj_dir = tmp / "repo"
            proj_dir.mkdir()
            (proj_dir / ".mcp.json").write_text("{}", encoding="utf-8")

            grok_cfg = tmp / "grok.toml"
            grok_cfg.write_text(
                'disabled_mcp_servers = ["chrome-devtools"]\n\n'
                "[plugins]\nenabled = [\n    \"figma\",\n]\n\n"
                "[mcp_servers.kimi-cu]\ncommand = \"/Applications/KimiCU.app/Contents/MacOS/kimi-cu\"\nargs = [\"mcp\", \"-s\", \"user\"]\nenabled = true\n\n"
                "[compat.claude]\nhooks = false\n",
                encoding="utf-8",
            )
            m = self._base_manifest(tmp)
            target = {
                "id": "mac/grok",
                "host": "grok",
                "env": "mac",
                "mcp_config": str(grok_cfg),
                "mcp": ["kimi-cu", "deepwiki", "figma"],
                "mcp_grok_disable_compat": True,
            }
            res = mcp_sync.sync_target(m, target, write=True, state_root=state_root, project_dir=proj_dir)
            self.assertEqual(res["status"], "written")
            parsed = tomllib.loads(grok_cfg.read_text(encoding="utf-8"))
            # deepwiki projected directly; figma skipped because plugin is enabled
            self.assertEqual(parsed["mcp_servers"]["deepwiki"]["url"], "https://mcp.deepwiki.com/mcp")
            self.assertNotIn("figma", parsed["mcp_servers"])
            self.assertTrue(any(c["kind"] == "grok_plugin_overlap" and c["server"] == "figma" for c in res["conflicts"]))
            self.assertTrue(any(c["kind"] == "grok_project_config" for c in res["conflicts"]))
            # Both compat mcps atomically set false, preserving hooks = false
            self.assertFalse(parsed["compat"]["claude"]["hooks"])
            self.assertFalse(parsed["compat"]["claude"]["mcps"])
            self.assertFalse(parsed["compat"]["cursor"]["mcps"])

            # mcp.compare recognizes plugin-provided figma as SYNCED without compat
            cells = mcp_mod.compare(m, target)
            by_name = {c["name"]: c for c in cells}
            self.assertEqual(by_name["figma"]["state"], mcp_mod.SYNCED)
            self.assertEqual(by_name["deepwiki"]["state"], mcp_mod.SYNCED)

            # Duplicating figma in [mcp_servers.figma] while plugin is enabled reports DRIFT
            with grok_cfg.open("a", encoding="utf-8") as fh:
                fh.write('\n[mcp_servers.figma]\nurl = "https://mcp.figma.com/mcp"\nenabled = true\n')
            cells_dup = mcp_mod.compare(m, target)
            by_name_dup = {c["name"]: c for c in cells_dup}
            self.assertEqual(by_name_dup["figma"]["state"], mcp_mod.DRIFT)

    def test_hermes_yaml_surgical_merge_preserves_other_sections_and_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            h_cfg = tmp / "config.yaml"
            h_cfg.write_text(
                "model: claude\n"
                "mcp_servers:\n"
                "  chrome-devtools:\n"
                "    command: /usr/local/bin/chrome-devtools\n"
                "    args: []\n"
                "    enabled: false\n"
                "    connect_timeout: 90\n"
                "  kimi-cu:\n"
                "    command: /Applications/KimiCU.app/Contents/MacOS/kimi-cu\n"
                "    args:\n"
                "      - mcp\n"
                "      - -s\n"
                "      - user\n"
                "    enabled: true\n"
                "other_section:\n"
                "  keep: yes\n",
                encoding="utf-8",
            )
            m = self._base_manifest(tmp)
            target = {
                "id": "mac/hermes",
                "host": "hermes",
                "env": "mac",
                "mcp_config": str(h_cfg),
                "mcp": ["kimi-cu", "deepwiki"],
            }
            res = mcp_sync.sync_target(m, target, write=True, state_root=state_root)
            self.assertEqual(res["status"], "written")
            text = h_cfg.read_text(encoding="utf-8")
            self.assertIn("other_section:\n  keep: yes", text)
            self.assertIn("connect_timeout: 90", text)
            entries, _ = mcp_mod.read_hermes(h_cfg)
            by_name = {e["name"]: e for e in entries}
            self.assertFalse(by_name["chrome-devtools"]["enabled"])
            self.assertTrue(by_name["kimi-cu"]["enabled"])
            self.assertTrue(by_name["deepwiki"]["enabled"])

    def test_refuses_symlink_target_and_explicit_prune_retired(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            real = tmp / "real.json"
            real.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            link = tmp / "link.json"
            os.symlink(real, link)
            m = self._base_manifest(tmp)
            sym_target = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(link), "mcp": ["deepwiki"]}
            with self.assertRaises(mcp_sync.McpSyncError):
                mcp_sync.sync_target(m, sym_target, write=True, state_root=state_root)

            # Now test retired entry retention vs --prune-retired
            real_target = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(real), "mcp": ["deepwiki"]}
            mcp_sync.sync_target(m, real_target, write=True, state_root=state_root)
            self.assertIn("deepwiki", json.loads(real.read_text())["mcpServers"])

            real_target["mcp"] = []
            keep = mcp_sync.sync_target(m, real_target, write=True, prune_retired=False, state_root=state_root)
            self.assertIn("deepwiki", json.loads(real.read_text())["mcpServers"])
            self.assertTrue(any(c["kind"] == "retired_managed" for c in keep["conflicts"]))

            pruned = mcp_sync.sync_target(m, real_target, write=True, prune_retired=True, state_root=state_root)
            self.assertNotIn("deepwiki", json.loads(real.read_text())["mcpServers"])
            self.assertTrue(any(a["action"] == "pruned" for a in pruned["actions"]))

    def test_habits_check_validates_new_mcp_fields(self):
        errs = habits_check._mcp_entry_errors(
            "bad",
            {"transport": "http", "url": "https://example.com/mcp", "env": [], "visibility": "public", "auth_class": "bogus"},
            ["public", "private"],
        )
        self.assertTrue(any("auth_class" in msg for msg, _ in errs))

        errs2 = habits_check._mcp_entry_errors(
            "ok",
            {
                "transport": "http",
                "url": "https://example.com/mcp",
                "env": [],
                "visibility": "public",
                "auth_class": "delegated-oauth",
                "delivery": "shared-facade",
                "facade_link": "cloud-oauth-mcp",
            },
            ["public", "private"],
        )
        self.assertEqual(errs2, [])

    def test_mcp01_clears_stale_auth_and_type_on_endpoint_or_transport_change(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            codex_cfg = tmp / "codex.toml"
            codex_cfg.write_text(
                '[mcp_servers.svc]\nurl = "https://old.example/mcp"\nbearer_token_env_var = "OLD_TOKEN"\n',
                encoding="utf-8",
            )
            grok_cfg = tmp / "grok.toml"
            grok_cfg.write_text(
                '[mcp_servers.svc]\ntype = "http"\nurl = "https://old.example/mcp"\nenabled = true\n',
                encoding="utf-8",
            )
            m = self._base_manifest(tmp)
            m["mcp"]["svc"] = {
                "transport": "http",
                "url": "https://new.example/mcp",
                "env": [],
                "visibility": "public",
                "auth_class": "unauthenticated",
            }
            codex_t = {"id": "mac/codex", "host": "codex", "env": "mac", "mcp_config": str(codex_cfg), "mcp": ["svc"]}
            mcp_sync.sync_target(m, codex_t, write=True, state_root=state_root)
            parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed["mcp_servers"]["svc"]["url"], "https://new.example/mcp")
            self.assertNotIn("bearer_token_env_var", parsed["mcp_servers"]["svc"])

            # Now switch svc to stdio on Grok: stale type = "http" must be removed so read_grok sees stdio
            m["mcp"]["svc"] = {
                "transport": "stdio",
                "command": "my-svc",
                "args": ["serve"],
                "env": [],
                "visibility": "public",
                "auth_class": "unauthenticated",
            }
            grok_t = {"id": "mac/grok", "host": "grok", "env": "mac", "mcp_config": str(grok_cfg), "mcp": ["svc"]}
            mcp_sync.sync_target(m, grok_t, write=True, state_root=state_root)
            entries, _ = mcp_mod.read_grok(grok_cfg)
            self.assertEqual(entries[0]["transport"], "stdio")

    def test_mcp02_grok_blocks_compat_disable_on_dropped_server_and_avoids_compat_case_dup(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            cursor_cfg = tmp / "cursor.json"
            cursor_cfg.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "local_api": {"url": "http://127.0.0.1:3300/api/mcp"},
                            "Demo": {"url": "https://demo.example/mcp"},
                        }
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            grok_cfg = tmp / "grok.toml"
            grok_cfg.write_text("[compat.claude]\nhooks = false\n", encoding="utf-8")
            m = self._base_manifest(tmp)
            m["mcp"]["demo"] = {
                "transport": "http",
                "url": "https://demo.example/mcp",
                "env": [],
                "visibility": "public",
                "auth_class": "unauthenticated",
            }
            cursor_t = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cursor_cfg), "mcp": []}
            grok_t = {
                "id": "mac/grok",
                "host": "grok",
                "env": "mac",
                "mcp_config": str(grok_cfg),
                "mcp": ["local_api", "demo"],
                "mcp_compat_from": ["cursor"],
                "mcp_grok_disable_compat": True,
            }
            m["targets"] = [cursor_t, grok_t]
            # local_api is skipped on Grok (unsupported_auth_env), so cursor compat MUST stay open!
            res = mcp_sync.sync_target(m, grok_t, write=True, state_root=state_root)
            self.assertTrue(any(c["kind"] == "compat_disable_blocked" for c in res["conflicts"]))
            parsed = tomllib.loads(grok_cfg.read_text(encoding="utf-8"))
            self.assertNotEqual(parsed.get("compat", {}).get("cursor", {}).get("mcps"), False)

            # When not disabling compat, case-variant `Demo` from Cursor blocks adding duplicate `demo`
            grok_cfg2 = tmp / "grok2.toml"
            grok_cfg2.write_text("", encoding="utf-8")
            grok_t2 = {
                "id": "mac/grok2",
                "host": "grok",
                "env": "mac",
                "mcp_config": str(grok_cfg2),
                "mcp": ["demo"],
                "mcp_compat_from": ["cursor"],
            }
            res2 = mcp_sync.sync_target(m, grok_t2, write=True, state_root=state_root)
            self.assertTrue(any(c["kind"] == "case_collision" and c["server"] == "demo" for c in res2["conflicts"]))

    def test_mcp04_toml_multiline_fake_header_and_nested_subtable_prune(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            codex_cfg = tmp / "codex.toml"
            codex_cfg.write_text(
                'developer_instructions = """\n'
                'Example:\n'
                '[mcp_servers.doc]\n'
                'url = "https://example.invalid/doc"\n'
                '"""\n\n'
                '[mcp_servers.doc]\n'
                'url = "https://old.example/doc"\n\n'
                '[mcp_servers.doc.http_headers]\n'
                'X-Test = "1"\n',
                encoding="utf-8",
            )
            m = self._base_manifest(tmp)
            m["mcp"]["doc"] = {
                "transport": "http",
                "url": "https://new.example/doc",
                "env": [],
                "visibility": "public",
                "auth_class": "unauthenticated",
            }
            t = {"id": "mac/codex", "host": "codex", "env": "mac", "mcp_config": str(codex_cfg), "mcp": ["doc"]}
            mcp_sync.sync_target(m, t, write=True, state_root=state_root)
            parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertIn("https://example.invalid/doc", parsed["developer_instructions"])
            self.assertEqual(parsed["mcp_servers"]["doc"]["url"], "https://new.example/doc")

            # Prune doc -> both [mcp_servers.doc] and [mcp_servers.doc.http_headers] disappear
            t["mcp"] = []
            mcp_sync.sync_target(m, t, write=True, prune_retired=True, state_root=state_root)
            parsed2 = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("doc", parsed2.get("mcp_servers", {}))
            entries, _ = mcp_mod.read_codex(codex_cfg)
            self.assertEqual(entries, [])

    def test_mcp05_06_hermes_same_host_path_args_extensions_types_and_quoted_top_key(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            h_cfg = tmp / "hermes.yaml"
            h_cfg.write_text(
                'model: claude\n'
                '"mcp_servers": {} # empty initially\n',
                encoding="utf-8",
            )
            m = self._base_manifest(tmp)
            m["mcp"]["typed"] = {
                "transport": "stdio",
                "command": "my-cli",
                "args": ["true", "12", "null"],
                "env": ["MY_VAR"],
                "visibility": "public",
                "auth_class": "static-secret",
            }
            m["mcp"]["api"] = {
                "transport": "http",
                "url": "https://same.example/old",
                "env": [],
                "visibility": "public",
                "auth_class": "unauthenticated",
            }
            t = {"id": "mac/hermes", "host": "hermes", "env": "mac", "mcp_config": str(h_cfg), "mcp": ["typed", "api"]}
            mcp_sync.sync_target(m, t, write=True, state_root=state_root)
            text = h_cfg.read_text(encoding="utf-8")
            self.assertEqual(text.count("mcp_servers"), 1)
            self.assertIn('- "true"', text)
            self.assertIn('- "12"', text)
            self.assertIn('- "null"', text)

            # Inject host extension `headers` (non-auth) and change same-host URL /old -> /new
            text_with_ext = text.replace(
                "    url: \"https://same.example/old\"",
                "    url: \"https://same.example/old\"\n    headers:\n      X-Custom: keepme",
            )
            h_cfg.write_text(text_with_ext, encoding="utf-8")
            m["mcp"]["api"]["url"] = "https://same.example/new"
            res = mcp_sync.sync_target(m, t, write=True, state_root=state_root)
            self.assertEqual(res["status"], "written")
            updated = h_cfg.read_text(encoding="utf-8")
            self.assertIn("https://same.example/new", updated)
            self.assertIn("X-Custom: keepme", updated)
            # Idempotent second run
            res2 = mcp_sync.sync_target(m, t, write=True, state_root=state_root)
            self.assertEqual(res2["status"], "unchanged")

    def test_mcp07_unmanaged_and_path_binding_protect_from_prune(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            cfg1 = tmp / "a.json"
            cfg1.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            cfg2 = tmp / "b.json"
            cfg2.write_text('{"mcpServers": {"deepwiki": {"url": "https://local.example"}}}\n', encoding="utf-8")
            m = self._base_manifest(tmp)
            t1 = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cfg1), "mcp": ["deepwiki"]}
            mcp_sync.sync_target(m, t1, write=True, state_root=state_root)

            # Move deepwiki to mcp_unmanaged -> --prune-retired must keep it
            t1_unmanaged = {**t1, "mcp": [], "mcp_unmanaged": ["deepwiki"]}
            mcp_sync.sync_target(m, t1_unmanaged, write=True, prune_retired=True, state_root=state_root)
            self.assertIn("deepwiki", json.loads(cfg1.read_text())["mcpServers"])

            # Same target id pointing to a different config file -> must NOT prune cfg2's local entry
            t2 = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cfg2), "mcp": []}
            mcp_sync.sync_target(m, t2, write=True, prune_retired=True, state_root=state_root)
            self.assertIn("deepwiki", json.loads(cfg2.read_text())["mcpServers"])

    def test_mcp08_09_10_scope_shared_facade_validation_and_grok_reenable(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            m = self._base_manifest(tmp)
            # MCP-09: host-native-oauth + shared-facade without facade_link MUST fail in check, export, and sync
            m["mcp"]["bad_facade"] = {
                "transport": "http",
                "url": "https://mcp.figma.com/mcp",
                "env": [],
                "visibility": "public",
                "auth_class": "host-native-oauth",
                "delivery": "shared-facade",
            }
            errs = habits_check._mcp_entry_errors("bad_facade", m["mcp"]["bad_facade"], ["public", "private"])
            self.assertTrue(any("delegated-oauth" in msg for msg, _ in errs))
            self.assertTrue(any("facade_link" in msg for msg, _ in errs))
            with self.assertRaises(hub_export.HubExportError):
                hub_export.build_mcp_catalog(m, "mac")
            cfg = tmp / "c.json"
            cfg.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            bad_t = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cfg), "mcp": ["bad_facade"]}
            with self.assertRaises(mcp_sync.McpSyncError):
                mcp_sync.sync_target(m, bad_t, write=False, state_root=state_root)

            # MCP-08: cross-env target rejected; plan ignores shared-facade
            m["mcp"].pop("bad_facade")
            other_t = {"id": "ecs/hermes", "host": "hermes", "env": "ecs", "mcp_config": str(tmp / "h.yaml"), "mcp": ["deepwiki"]}
            m["targets"] = [
                {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cfg), "mcp": ["cloud_oauth"]},
                other_t,
            ]
            with self.assertRaises(mcp_sync.McpSyncError):
                mcp_sync.resolve_mcp_targets(m, "mac", target_id="ecs/hermes")
            p_script = mcp_mod.plan(m, ["mac/cursor"])
            self.assertNotIn("cloud_oauth", p_script)
            self.assertEqual(mcp_mod.plan(m, []).count("npx"), 0)

            # MCP-10: Grok --enable-disabled removes only the re-enabled server from disabled_mcp_servers
            grok_cfg = tmp / "grok.toml"
            grok_cfg.write_text(
                'disabled_mcp_servers = ["deepwiki", "keep-off"]\n\n'
                '[mcp_servers.deepwiki]\nurl = "https://mcp.deepwiki.com/mcp"\nenabled = true\n\n'
                '[mcp_servers.keep-off]\nurl = "https://keep.example/mcp"\nenabled = true\n',
                encoding="utf-8",
            )
            grok_t = {"id": "mac/grok", "host": "grok", "env": "mac", "mcp_config": str(grok_cfg), "mcp": ["deepwiki"]}
            mcp_sync.sync_target(m, grok_t, write=True, enable_disabled=True, state_root=state_root)
            entries, off = mcp_mod.read_grok(grok_cfg)
            by_name = {e["name"]: e for e in entries}
            self.assertTrue(by_name["deepwiki"]["enabled"])
            self.assertFalse(by_name["keep-off"]["enabled"])
            self.assertEqual(off, {"keep-off"})

    def test_mcp03_lock_serializes_concurrent_writes_and_shared_state(self):
        import threading

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            cfg_a = tmp / "a.json"
            cfg_a.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            cfg_b = tmp / "b.json"
            cfg_b.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            m = self._base_manifest(tmp)
            t_a = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cfg_a), "mcp": ["deepwiki"]}
            t_b = {"id": "mac/pi", "host": "pi", "env": "mac", "mcp_config": str(cfg_b), "mcp": ["kimi-cu"]}

            barrier = threading.Barrier(2)
            errors: list[Exception] = []

            def worker(t):
                try:
                    barrier.wait(timeout=5)
                    mcp_sync.sync_target(m, t, write=True, state_root=state_root)
                except Exception as exc:
                    errors.append(exc)

            th1 = threading.Thread(target=worker, args=(t_a,))
            th2 = threading.Thread(target=worker, args=(t_b,))
            th1.start()
            th2.start()
            th1.join(timeout=10)
            th2.join(timeout=10)
            self.assertEqual(errors, [])

            st = mcp_sync.load_managed_state(state_root)
            self.assertEqual(len(st["bindings"]), 2)
            vals = [v["servers"] for v in st["bindings"].values()]
            self.assertIn(["deepwiki"], vals)
            self.assertIn(["kimi-cu"], vals)

    def test_round2_regressions_mcp01_02_05_06_08_09_10_11(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            m = self._base_manifest(tmp)

            # MCP-01a: escaped TOML key `"bearer_token_env_\u0076ar"` must be removed when unauthenticated
            codex_cfg = tmp / "codex_esc.toml"
            codex_cfg.write_text(
                '[mcp_servers.deepwiki]\n'
                'url = "https://old.example/mcp"\n'
                '"bearer_token_env_\\u0076ar" = "OLD_TOK"\n',
                encoding="utf-8",
            )
            t_codex = {"id": "mac/codex", "host": "codex", "env": "mac", "mcp_config": str(codex_cfg), "mcp": ["deepwiki"]}
            mcp_sync.sync_target(m, t_codex, write=True, state_root=state_root)
            parsed_codex = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertEqual(parsed_codex["mcp_servers"]["deepwiki"]["url"], "https://mcp.deepwiki.com/mcp")
            self.assertNotIn("bearer_token_env_var", parsed_codex["mcp_servers"]["deepwiki"])

            # MCP-01b: Cursor `transport: "stdio"` switching to HTTP must be read as http
            cursor_cfg = tmp / "cursor_sw.json"
            cursor_cfg.write_text(
                json.dumps({"mcpServers": {"deepwiki": {"transport": "stdio", "command": "old-bin"}}}),
                encoding="utf-8",
            )
            t_cursor = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cursor_cfg), "mcp": ["deepwiki"]}
            mcp_sync.sync_target(m, t_cursor, write=True, state_root=state_root)
            c_entries, _ = mcp_mod.read_json_servers(cursor_cfg)
            self.assertEqual(c_entries[0]["transport"], "http")

            # MCP-02: combined compat-blocked (`remote` with auth_env) + case-variant (`Doc` vs `doc`)
            cursor_compat = tmp / "cursor_compat.json"
            cursor_compat.write_text(
                json.dumps({
                    "mcpServers": {
                        "remote": {"url": "https://remote.example/mcp"},
                        "Doc": {"url": "https://doc.example/mcp"},
                    }
                }),
                encoding="utf-8",
            )
            grok_cfg = tmp / "grok_combo.toml"
            grok_cfg.write_text('model = "grok"\n', encoding="utf-8")
            m["mcp"]["remote"] = {
                "transport": "http",
                "url": "https://remote.example/mcp",
                "auth_env": "REMOTE_TOKEN",
                "auth_class": "static-secret",
                "visibility": "public",
            }
            m["mcp"]["doc"] = {
                "transport": "http",
                "url": "https://doc.example/mcp",
                "auth_class": "unauthenticated",
                "visibility": "public",
            }
            t_cur_src = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cursor_compat), "mcp": ["remote", "doc"]}
            t_grok = {
                "id": "mac/grok",
                "host": "grok",
                "env": "mac",
                "mcp_config": str(grok_cfg),
                "mcp": ["remote", "doc"],
                "mcp_grok_disable_compat": True,
            }
            m["targets"] = [t_cur_src, t_grok]
            res_g = mcp_sync.sync_target(m, t_grok, write=True, state_root=state_root)
            kinds = {c["kind"] for c in res_g["conflicts"]}
            self.assertIn("compat_disable_blocked", kinds)
            self.assertIn("case_collision", kinds)
            eff_entries, _ = mcp_mod.effective(m, t_grok)
            doc_names = [e["name"] for e in eff_entries if e["name"].lower() == "doc"]
            self.assertEqual(doc_names, ["Doc"])

            # MCP-05 + MCP-06 + MCP-11: Hermes flow args `["--old"]` -> `[]`, YAML 1.1 scalars `1_000`/`.inf` + env `NO`/`NULL`,
            # and preserving untouched `LOCAL_CONFIG: "safe text" # comment` verbatim when only args changes
            hermes_cfg = tmp / "hermes_r2.yaml"
            hermes_cfg.write_text(
                'mcp_servers:\n'
                '  tool:\n'
                '    command: tool-bin\n'
                '    args: ["--old"]\n'
                '    env:\n'
                '      API_KEY: "${API_KEY}"\n'
                '      LOCAL_CONFIG: "safe text" # keep comment\n'
                '    enabled: true\n',
                encoding="utf-8",
            )
            m["mcp"]["tool"] = {
                "transport": "stdio",
                "command": "tool-bin",
                "args": [],
                "env": ["API_KEY"],
                "auth_class": "static-secret",
                "visibility": "public",
            }
            t_hermes = {"id": "mac/hermes", "host": "hermes", "env": "mac", "mcp_config": str(hermes_cfg), "mcp": ["tool"]}
            res_h1 = mcp_sync.sync_target(m, t_hermes, write=True, state_root=state_root)
            self.assertEqual(res_h1["status"], "written")
            h_text = hermes_cfg.read_text(encoding="utf-8")
            self.assertIn("    args: []", h_text)
            self.assertIn('LOCAL_CONFIG: "safe text" # keep comment', h_text)
            self.assertNotIn('\\"safe text\\"', h_text)
            # Idempotent second run
            self.assertEqual(mcp_sync.sync_target(m, t_hermes, write=True, state_root=state_root)["status"], "unchanged")

            # YAML 1.1 scalars (`1_000`, `.inf`) and env keys (`NO`, `NULL`) stay quoted strings
            m["mcp"]["yaml_edge"] = {
                "transport": "stdio",
                "command": "edge-bin",
                "args": ["1_000", ".inf", "true", "null"],
                "env": ["NO", "NULL"],
                "auth_class": "static-secret",
                "visibility": "public",
            }
            t_hermes2 = {"id": "mac/hermes", "host": "hermes", "env": "mac", "mcp_config": str(hermes_cfg), "mcp": ["tool", "yaml_edge"]}
            mcp_sync.sync_target(m, t_hermes2, write=True, state_root=state_root)
            h_text2 = hermes_cfg.read_text(encoding="utf-8")
            self.assertIn('- "1_000"', h_text2)
            self.assertIn('- ".inf"', h_text2)
            self.assertIn('"NO": "${NO}"', h_text2)
            self.assertIn('"NULL": "${NULL}"', h_text2)

            # MCP-08: deny_visibility = ["private"] must NOT generate native install command in plan
            priv_cfg = tmp / "priv.json"
            priv_cfg.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            m["environments"]["demo"] = {"deny_visibility": ["private"]}
            m["mcp"]["secret_svc"] = {
                "transport": "http",
                "url": "https://secret.example/mcp",
                "auth_class": "unauthenticated",
                "visibility": "private",
            }
            t_demo = {"id": "demo/cursor", "host": "cursor", "env": "demo", "mcp_config": str(priv_cfg), "mcp": ["secret_svc"]}
            m["targets"].append(t_demo)
            self.assertNotIn("secret_svc", mcp_mod.plan(m, ["demo/cursor"]))
            sync_demo = mcp_sync.sync_target(m, t_demo, write=False, state_root=state_root)
            self.assertEqual(sync_demo["actions"][0]["reason"], "visibility_denied")

            # MCP-09: trailing newline in facade_link and typo in mcp_delivery must fail closed
            bad_nl = {
                "transport": "http",
                "url": "https://mcp.example.com/mcp",
                "auth_class": "delegated-oauth",
                "delivery": "shared-facade",
                "facade_link": "cloud-oauth-mcp\n",
                "visibility": "public",
            }
            self.assertTrue(habits_check._mcp_entry_errors("nl", bad_nl, ["public"]))
            with self.assertRaises(hub_export.HubExportError):
                hub_export._validate_mcp_spec("nl", bad_nl)
            typo_t = {
                "id": "mac/cursor",
                "host": "cursor",
                "env": "mac",
                "mcp_config": str(cursor_cfg),
                "mcp": ["cloud_oauth"],
                "mcp_delivery": {"cloud_oauth": "typo"},
            }
            with self.assertRaises(mcp_sync.McpSyncError):
                mcp_sync.sync_target(m, typo_t, write=False, state_root=state_root)

            # MCP-10: name only in top-level disabled_mcp_servers + --enable-disabled adds entry AND removes from list
            grok_top_only = tmp / "grok_top_only.toml"
            grok_top_only.write_text('disabled_mcp_servers = ["deepwiki", "keep-off"]\n', encoding="utf-8")
            t_gtop = {"id": "mac/grok", "host": "grok", "env": "mac", "mcp_config": str(grok_top_only), "mcp": ["deepwiki"]}
            mcp_sync.sync_target(m, t_gtop, write=True, enable_disabled=True, state_root=state_root)
            g_entries, g_off = mcp_mod.read_grok(grok_top_only)
            self.assertEqual([e for e in g_entries if e["name"] == "deepwiki"][0]["enabled"], True)
            self.assertEqual(g_off, {"keep-off"})

    def test_round3_edge_fixes_f01_to_f10(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_root = tmp / "state"
            m = self._base_manifest(tmp)

            # F01: remote-exec env must not read/write local ~/ config
            m["environments"]["ecs"] = {"access": "remote-exec", "exec": ["ssh", "ecs"]}
            local_cfg = tmp / "shared.json"
            local_cfg.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            t_ecs = {"id": "ecs/cursor", "host": "cursor", "env": "ecs", "mcp_config": str(local_cfg), "mcp": ["deepwiki"]}
            m["targets"] = [t_ecs]
            with self.assertRaises(mcp_sync.McpSyncError):
                mcp_sync.resolve_mcp_targets(m, "ecs")
            with self.assertRaises(mcp_sync.McpSyncError):
                mcp_sync.sync_target(m, t_ecs, write=True, state_root=state_root)
            self.assertEqual(local_cfg.read_text(encoding="utf-8"), '{"mcpServers": {}}\n')

            # F02: Codex endpoint change with env_http_headers must report auth_migration_required
            codex_hdr = tmp / "codex_hdr.toml"
            codex_hdr.write_text(
                '[mcp_servers.deepwiki]\nurl = "https://old.example/mcp"\n'
                'env_http_headers = { Authorization = "OLD_ENV" }\n',
                encoding="utf-8",
            )
            t_cx = {"id": "mac/codex", "host": "codex", "env": "mac", "mcp_config": str(codex_hdr), "mcp": ["deepwiki"]}
            res_f2 = mcp_sync.sync_target(m, t_cx, write=True, state_root=state_root)
            self.assertEqual(res_f2["conflicts"][0]["kind"], "auth_migration_required")
            self.assertIn("https://old.example/mcp", codex_hdr.read_text(encoding="utf-8"))

            # F03: Hermes 8-space indented env appends new env var at matching 8-space indent
            h_ind = tmp / "hermes_indent.yaml"
            h_ind.write_text(
                "mcp_servers:\n"
                "  tool:\n"
                "    command: tool-bin\n"
                "    args: []\n"
                "    env:\n"
                '        OLD_VAR: "${OLD_VAR}"\n'
                "    enabled: true\n",
                encoding="utf-8",
            )
            m["mcp"]["tool"] = {
                "transport": "stdio",
                "command": "tool-bin",
                "args": [],
                "env": ["OLD_VAR", "NEW_VAR"],
                "auth_class": "static-secret",
                "visibility": "public",
            }
            t_h = {"id": "mac/hermes", "host": "hermes", "env": "mac", "mcp_config": str(h_ind), "mcp": ["tool"]}
            mcp_sync.sync_target(m, t_h, write=True, state_root=state_root)
            ht = h_ind.read_text(encoding="utf-8")
            self.assertIn('        NEW_VAR: "${NEW_VAR}"', ht)
            self.assertEqual(mcp_sync.sync_target(m, t_h, write=True, state_root=state_root)["status"], "unchanged")

            # F04: Codex `# BEGIN skm-managed-skill-gates` block stays intact byte-for-byte outside inserted fields
            gate_block = "# BEGIN skm-managed-skill-gates\n# END skm-managed-skill-gates"
            codex_gate = tmp / "codex_gate.toml"
            codex_gate.write_text(
                f'[mcp_servers.acme]\nurl = "https://acme.example/mcp"\n\n{gate_block}\n',
                encoding="utf-8",
            )
            m["mcp"]["acme"] = {
                "transport": "http",
                "url": "https://acme.example/mcp",
                "auth_env": "ACME_TOK",
                "auth_class": "static-secret",
                "visibility": "public",
            }
            t_cg = {"id": "mac/codex", "host": "codex", "env": "mac", "mcp_config": str(codex_gate), "mcp": ["acme"]}
            mcp_sync.sync_target(m, t_cg, write=True, state_root=state_root)
            cg_text = codex_gate.read_text(encoding="utf-8")
            self.assertIn(gate_block, cg_text)
            self.assertLess(cg_text.index('bearer_token_env_var = "ACME_TOK"'), cg_text.index("# BEGIN skm-managed-skill-gates"))

            # F05: non-bool mcp_grok_disable_compat = "false" fails closed
            grok_f5 = tmp / "grok_f5.toml"
            grok_f5.write_text('model = "grok"\n', encoding="utf-8")
            t_f5 = {
                "id": "mac/grok",
                "host": "grok",
                "env": "mac",
                "mcp_config": str(grok_f5),
                "mcp": ["deepwiki"],
                "mcp_grok_disable_compat": "false",
            }
            with self.assertRaises(mcp_sync.McpSyncError):
                mcp_sync.sync_target(m, t_f5, write=False, state_root=state_root)

            # F06 & F07: Grok preserves compat-only mcp_unmanaged server & never un-disables skipped server
            claude_f6 = tmp / "claude_f6.json"
            claude_f6.write_text(
                json.dumps({"mcpServers": {"local-only": {"url": "https://local.example/mcp"}, "acme": {"url": "https://acme.example/mcp"}}}),
                encoding="utf-8",
            )
            grok_f6 = tmp / "grok_f6.toml"
            grok_f6.write_text('disabled_mcp_servers = ["acme"]\nmodel = "grok"\n', encoding="utf-8")
            t_cl6 = {"id": "mac/claude-code", "host": "claude-code", "env": "mac", "mcp_config": str(claude_f6), "mcp": []}
            t_gr6 = {
                "id": "mac/grok",
                "host": "grok",
                "env": "mac",
                "mcp_config": str(grok_f6),
                "mcp": ["acme"],
                "mcp_unmanaged": ["local-only"],
                "mcp_grok_disable_compat": True,
            }
            m["targets"] = [t_cl6, t_gr6]
            res_f6 = mcp_sync.sync_target(m, t_gr6, write=True, enable_disabled=True, state_root=state_root)
            self.assertIn("compat_disable_blocked", {c["kind"] for c in res_f6["conflicts"]})
            _, g6_off = mcp_mod.read_grok(grok_f6)
            self.assertIn("acme", g6_off)

            # F08: Codex structured env_vars `[{ name = "OLD", source = "remote" }]` merges cleanly
            codex_ev = tmp / "codex_ev.toml"
            codex_ev.write_text(
                '[mcp_servers.tool]\ncommand = "tool-bin"\nargs = []\n'
                'env_vars = [{ name = "OLD", source = "remote" }]\n',
                encoding="utf-8",
            )
            t_ev = {"id": "mac/codex", "host": "codex", "env": "mac", "mcp_config": str(codex_ev), "mcp": ["tool"]}
            mcp_sync.sync_target(m, t_ev, write=True, state_root=state_root)
            ev_after = tomllib.loads(codex_ev.read_text(encoding="utf-8"))["mcp_servers"]["tool"]["env_vars"]
            self.assertIn({"name": "OLD", "source": "remote"}, ev_after)
            self.assertIn("NEW_VAR", ev_after)
            self.assertEqual(mcp_sync.sync_target(m, t_ev, write=True, state_root=state_root)["status"], "unchanged")

            # F09: skipped server retains prev_managed so later --prune-retired removes it
            cur_f9 = tmp / "cur_f9.json"
            cur_f9.write_text('{"mcpServers": {}}\n', encoding="utf-8")
            m["mcp"]["ephemeral"] = {
                "transport": "http",
                "url": "https://eph.example/mcp",
                "auth_class": "unauthenticated",
                "visibility": "public",
            }
            t_f9 = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cur_f9), "mcp": ["ephemeral"]}
            mcp_sync.sync_target(m, t_f9, write=True, state_root=state_root)
            m["mcp"]["ephemeral"]["auth_env"] = "EPH_TOK"
            m["mcp"]["ephemeral"]["auth_class"] = "static-secret"
            mcp_sync.sync_target(m, t_f9, write=True, state_root=state_root)
            t_f9_empty = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cur_f9), "mcp": []}
            mcp_sync.sync_target(m, t_f9_empty, write=True, prune_retired=True, state_root=state_root)
            self.assertNotIn("ephemeral", json.loads(cur_f9.read_text(encoding="utf-8"))["mcpServers"])

            # F10: compare rejects invalid shared-facade (host-native-oauth) instead of returning synced
            m["mcp"]["bad_sf"] = {
                "transport": "http",
                "url": "https://bad.example/mcp",
                "auth_class": "host-native-oauth",
                "delivery": "shared-facade",
                "visibility": "public",
            }
            t_f10 = {"id": "mac/cursor", "host": "cursor", "env": "mac", "mcp_config": str(cur_f9), "mcp": ["bad_sf"]}
            cells_f10 = mcp_mod.compare(m, t_f10)
            self.assertEqual(cells_f10[0]["state"], mcp_mod.DRIFT)

            # Corrupt mcp-managed.json must fail closed instead of silently wiping other bindings
            corrupt_root = tmp / "corrupt_state"
            corrupt_root.mkdir()
            (corrupt_root / "mcp-managed.json").write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(mcp_sync.McpSyncError):
                mcp_sync.load_managed_state(corrupt_root)


if __name__ == "__main__":
    unittest.main()
