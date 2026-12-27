"""Isolated test suite for agent-skill-manager (uses temp HOME/XDG; never touches real configs)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.adapters import AntigravityAdapter, ClaudeAdapter, CodexAdapter, list_agent_summaries
from core.catalog import build_catalog_lookup, enrich_catalog_for_agent, load_catalog, lookup_catalog_entry
from core.config import AppPaths, atomic_write_json, default_paths, find_bin, rmtree_safe
from core.freefall import (
    install_freefall,
    parse_sha256sums,
    run_freefall_preflight,
    verify_file_sha256,
)
from core.launcher import find_windows_browser, open_browser
from core.presets import (
    annotate_presets_missing,
    apply_presets,
    compute_preset_union,
    create_preset,
    delete_preset,
    detect_active_presets,
    load_presets,
    update_preset,
)
from core.sync import apply_skill_sync, preview_skill_sync
from core.toml_editor import parse_codex_mcps, set_codex_mcp_enabled, upsert_codex_mcp_server
from server import create_server


def _write_skill(parent: Path, skill_id: str, description: str) -> Path:
    d = parent / skill_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {skill_id}\ndescription: {description}\n---\n\n# {skill_id}\nBody text.\n",
        encoding="utf-8",
    )
    return d


def _write_plugin(parent: Path, plugin_name: str, description: str, skill_names: list[str] | None = None) -> Path:
    d = parent / plugin_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.json").write_text(
        json.dumps({"name": plugin_name, "version": "1.2.3", "description": description}),
        encoding="utf-8",
    )
    for sn in skill_names or []:
        _write_skill(d / "skills", sn, f"Skill {sn} inside {plugin_name}")
    return d


class BaseIsolatedTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="asm-test-")
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.paths: AppPaths = default_paths(home=self.home, app_dir=ROOT)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestTomlEditor(BaseIsolatedTestCase):
    def test_surgical_toggle_preserves_comments_and_subtables(self) -> None:
        toml_path = self.paths.codex_config_file
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        original = (
            '# Top-level comment\n'
            'model = "gpt-5"\n'
            '\n'
            '[mcp_servers.alpha]\n'
            'command = "npx"\n'
            'args = ["-y", "alpha-mcp"] # inline arg comment\n'
            '\n'
            '[mcp_servers.alpha.env]\n'
            'ALPHA_TOKEN = "secret-value"\n'
            '\n'
            '[mcp_servers."my-beta"]\n'
            'enabled = true # keep this comment\n'
            'url = "https://example.com/mcp"\n'
            '\n'
            '[profiles.fast]\n'
            'model = "fast-model"\n'
        )
        toml_path.write_text(original, encoding="utf-8")

        mcps = parse_codex_mcps(toml_path)
        self.assertEqual([m["name"] for m in mcps], ["alpha", "my-beta"])
        # Env keys exposed, values NEVER exposed
        alpha = next(m for m in mcps if m["name"] == "alpha")
        self.assertEqual(alpha["env_keys"], ["ALPHA_TOKEN"])
        self.assertNotIn("secret-value", json.dumps(alpha))
        self.assertTrue(alpha["enabled"])

        # Disable alpha (inserts enabled = false)
        res1 = set_codex_mcp_enabled(toml_path, "alpha", False)
        self.assertTrue(res1["changed"])
        text1 = toml_path.read_text(encoding="utf-8")
        self.assertIn("# Top-level comment", text1)
        self.assertIn("# inline arg comment", text1)
        self.assertIn("[mcp_servers.alpha.env]", text1)
        self.assertIn('ALPHA_TOKEN = "secret-value"', text1)
        parsed1 = tomllib.loads(text1)
        self.assertFalse(parsed1["mcp_servers"]["alpha"]["enabled"])
        self.assertTrue(parsed1["mcp_servers"]["my-beta"]["enabled"])

        # Disable quoted server name (replaces in place preserving inline comment)
        res2 = set_codex_mcp_enabled(toml_path, "my-beta", False)
        self.assertTrue(res2["changed"])
        text2 = toml_path.read_text(encoding="utf-8")
        self.assertIn("enabled = false # keep this comment", text2)
        parsed2 = tomllib.loads(text2)
        self.assertFalse(parsed2["mcp_servers"]["my-beta"]["enabled"])

        # Re-enable alpha
        res3 = set_codex_mcp_enabled(toml_path, "alpha", True)
        self.assertTrue(res3["changed"])
        parsed3 = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        self.assertTrue(parsed3["mcp_servers"]["alpha"]["enabled"])

        # Append a new server disabled by default
        res4 = upsert_codex_mcp_server(
            toml_path,
            "gamma",
            {"command": "node", "args": ["server.js"], "env_vars": ["API_KEY"]},
            enabled=False,
        )
        self.assertTrue(res4["added"])
        parsed4 = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        self.assertFalse(parsed4["mcp_servers"]["gamma"]["enabled"])
        self.assertEqual(parsed4["mcp_servers"]["gamma"]["args"], ["server.js"])


class TestCodexAdapter(BaseIsolatedTestCase):
    def test_dual_roots_symlink_toggle_and_mcp(self) -> None:
        agents_skills = self.paths.agents_dir / "skills"
        codex_skills = self.paths.codex_dir / "skills"
        external = self.home / "ext-skill"
        _write_skill(self.home, "ext-skill", "External linked skill")
        agents_skills.mkdir(parents=True)
        codex_skills.mkdir(parents=True)

        # Real dir in ~/.agents/skills + symlink
        _write_skill(agents_skills, "hyperframes", "HyperFrames core")
        (agents_skills / "linked-skill").symlink_to(external)
        # Skill only in ~/.codex/skills
        _write_skill(codex_skills, "codex-only", "Codex local skill")

        self.paths.codex_config_file.write_text(
            '[mcp_servers.openmotion]\ncommand = "npx"\nargs = ["-y", "openmotion-mcp"]\n',
            encoding="utf-8",
        )

        adapter = CodexAdapter(self.paths)
        self.assertTrue(adapter.detect()["detected"])
        skills = {s["id"]: s for s in adapter.list_skills()}
        self.assertEqual(set(skills.keys()), {"codex-only", "hyperframes", "linked-skill"})
        self.assertTrue(skills["linked-skill"]["is_symlink"])
        self.assertEqual(skills["codex-only"]["scope"], "~/.codex")

        # Toggle symlink preserves symlink type
        adapter.toggle_skill("linked-skill", False)
        disabled_link = self.paths.agents_dir / "skills-disabled" / "linked-skill"
        self.assertTrue(disabled_link.is_symlink())
        self.assertEqual(os.readlink(disabled_link), str(external))

        # Toggle codex-only moves within ~/.codex
        adapter.toggle_skill("codex-only", False)
        self.assertTrue((self.paths.codex_dir / "skills-disabled" / "codex-only").is_dir())

        # Toggle MCP
        adapter.toggle_mcp("openmotion", False)
        mcps = {m["name"]: m for m in adapter.list_mcps()}
        self.assertFalse(mcps["openmotion"]["enabled"])


class TestClaudeAdapter(BaseIsolatedTestCase):
    def test_plugins_skills_and_crash_safe_mcp_sidecar(self) -> None:
        self.paths.claude_dir.mkdir(parents=True)
        _write_plugin(self.paths.claude_dir / "plugins", "superpowers", "Workflow plugin", ["tdd"])
        settings = {
            "env": {"DEMO_KEY": "do-not-clobber"},
            "hooks": {"PreToolUse": []},
            "enabledPlugins": {"superpowers": True, "plannotator@plannotator": False},
        }
        self.paths.claude_settings_file.write_text(json.dumps(settings), encoding="utf-8")
        os.chmod(self.paths.claude_settings_file, 0o600)

        _write_skill(self.paths.claude_dir / "skills", "design-taste-frontend", "Taste UI skill")

        claude_json = {
            "theme": "dark",
            "projects": {"/demo": {}},
            "mcpServers": {
                "apify": {
                    "command": "npx",
                    "args": ["-y", "@apify/actors-mcp-server"],
                    "env": {"APIFY_TOKEN": "super-secret"},
                }
            },
        }
        self.paths.claude_json_file.write_text(json.dumps(claude_json), encoding="utf-8")
        os.chmod(self.paths.claude_json_file, 0o600)

        adapter = ClaudeAdapter(self.paths)
        self.assertTrue(adapter.detect()["detected"])

        # Plugin toggle preserves env, hooks, and file mode 0600
        plugins = {p["name"]: p for p in adapter.list_plugins()}
        self.assertIn("plannotator@plannotator", plugins)
        self.assertEqual(plugins["plannotator@plannotator"]["short_name"], "plannotator")
        adapter.toggle_plugin("superpowers", False)
        adapter.toggle_plugin("plannotator@plannotator", True)
        new_settings = json.loads(self.paths.claude_settings_file.read_text(encoding="utf-8"))
        self.assertEqual(new_settings["env"], {"DEMO_KEY": "do-not-clobber"})
        self.assertEqual(new_settings["hooks"], {"PreToolUse": []})
        self.assertFalse(new_settings["enabledPlugins"]["superpowers"])
        self.assertTrue(new_settings["enabledPlugins"]["plannotator@plannotator"])
        self.assertEqual(stat.S_IMODE(self.paths.claude_settings_file.stat().st_mode), 0o600)

        # Skill toggle
        adapter.toggle_skill("design-taste-frontend", False)
        self.assertTrue((self.paths.claude_dir / "skills-disabled" / "design-taste-frontend").is_dir())

        # MCP disable moves to sidecar (0600) and keeps ~/.claude.json other keys
        mcps_before = adapter.list_mcps()
        self.assertNotIn("super-secret", json.dumps(mcps_before))
        adapter.toggle_mcp("apify", False)
        after_json = json.loads(self.paths.claude_json_file.read_text(encoding="utf-8"))
        self.assertEqual(after_json["theme"], "dark")
        self.assertEqual(after_json["projects"], {"/demo": {}})
        self.assertNotIn("apify", after_json["mcpServers"])
        sidecar = json.loads(self.paths.claude_mcp_sidecar.read_text(encoding="utf-8"))
        self.assertIn("apify", sidecar["mcpServers"])
        self.assertEqual(stat.S_IMODE(self.paths.claude_mcp_sidecar.stat().st_mode), 0o600)

        # MCP re-enable restores full definition including env
        adapter.toggle_mcp("apify", True)
        restored = json.loads(self.paths.claude_json_file.read_text(encoding="utf-8"))
        self.assertEqual(restored["mcpServers"]["apify"]["env"], {"APIFY_TOKEN": "super-secret"})
        sidecar_after = json.loads(self.paths.claude_mcp_sidecar.read_text(encoding="utf-8"))
        self.assertNotIn("apify", sidecar_after["mcpServers"])


class TestAntigravityAdapter(BaseIsolatedTestCase):
    def test_fs_skills_and_mcp_fallback(self) -> None:
        gdir = self.paths.gemini_config_dir
        _write_plugin(gdir / "plugins", "context-mode", "Context compression", ["ctx-doctor"])
        _write_skill(gdir / "skills", "roblox-luau", "Luau scripting")
        (gdir / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"Roblox_Studio": {"command": "studio-mcp", "disabled": False}}}),
            encoding="utf-8",
        )
        adapter = AntigravityAdapter(self.paths)
        self.assertTrue(adapter.detect()["detected"])
        adapter.toggle_skill("roblox-luau", False)
        self.assertTrue((gdir / "skills-disabled" / "roblox-luau").is_dir())
        adapter.toggle_mcp("Roblox_Studio", False)
        data = json.loads((gdir / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertTrue(data["mcpServers"]["Roblox_Studio"]["disabled"])


class TestPresetsAndCatalog(BaseIsolatedTestCase):
    def test_all_14_presets_and_catalog_resolution(self) -> None:
        presets = load_presets(self.paths)
        expected_ids = {
            "minimal",
            "coding",
            "ai-training",
            "plan-review",
            "ui-polish",
            "figma-to-code",
            "reels-marketing",
            "youtube-shorts",
            "motion-remotion",
            "roblox-maps",
            "blender-3d",
            "trend-research",
            "ecommerce-ads",
            "automation-meta",
            "desktop-control",
        }
        self.assertEqual({p["id"] for p in presets}, expected_ids)

        catalog = load_catalog(self.paths)
        tiers = {c["tier"] for c in catalog}
        self.assertEqual(tiers, {"extra-high", "high", "medium", "low"})

        lookup = build_catalog_lookup(catalog)
        for p in presets:
            for pname in p["plugins"]:
                self.assertIsNotNone(lookup_catalog_entry(lookup, "plugin", pname), f"Missing catalog plugin: {pname}")
            for sname in p["skills"]:
                self.assertIsNotNone(lookup_catalog_entry(lookup, "skill", sname), f"Missing catalog skill: {sname}")
            for mname in p["mcps"]:
                self.assertIsNotNone(lookup_catalog_entry(lookup, "mcp", mname), f"Missing catalog mcp: {mname}")
            for tname in p["tools"]:
                self.assertIsNotNone(lookup_catalog_entry(lookup, "tool", tname), f"Missing catalog tool: {tname}")

    def test_multi_select_union_apply_and_xdg_crud(self) -> None:
        self.paths.claude_dir.mkdir(parents=True)
        _write_plugin(self.paths.claude_dir / "plugins", "context-mode", "Context", ["ctx"])
        _write_plugin(self.paths.claude_dir / "plugins", "caveman", "Terse", ["caveman"])
        _write_plugin(self.paths.claude_dir / "plugins", "superpowers", "Workflow", ["tdd"])
        _write_skill(self.paths.claude_dir / "skills-disabled", "roblox-luau", "Luau")
        _write_skill(self.paths.claude_dir / "skills-disabled", "design-taste-frontend", "Taste")
        _write_skill(self.paths.claude_dir / "skills", "unrelated", "Should turn off")
        self.paths.claude_settings_file.write_text(
            json.dumps({"enabledPlugins": {"context-mode": True, "caveman": False, "superpowers": False}}),
            encoding="utf-8",
        )
        self.paths.claude_json_file.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

        adapter = ClaudeAdapter(self.paths)
        presets = load_presets(self.paths)
        catalog = load_catalog(self.paths)

        union = compute_preset_union(
            ["coding", "roblox-maps"],
            presets,
            adapter,
            adapter.list_plugins(),
            adapter.list_skills(),
            adapter.list_mcps(),
            catalog,
        )
        self.assertEqual(set(union["plugins"]), {"caveman", "context-mode", "superpowers"})
        self.assertEqual(union["skills"], ["roblox-luau"])
        missing_ids = {m["id"] for m in union["missing_items"]}
        self.assertIn("Roblox_Studio", missing_ids)
        self.assertIn("roblox-world-building", missing_ids)
        self.assertGreater(union["est_tokens"], 0)

        # Apply union without failing on missing items
        res = apply_presets(["coding", "roblox-maps"], adapter, self.paths, catalog)
        self.assertEqual(res["errors"], [])
        skills_after = {s["id"]: s["enabled"] for s in adapter.list_skills()}
        self.assertTrue(skills_after["roblox-luau"])
        self.assertFalse(skills_after["unrelated"])
        plugins_after = {p["name"]: p["enabled"] for p in adapter.list_plugins()}
        self.assertTrue(plugins_after["caveman"])
        self.assertTrue(plugins_after["superpowers"])

        # Exact match for coding when roblox-luau off
        adapter.toggle_skill("roblox-luau", False)
        self.assertEqual(
            detect_active_presets(presets, adapter.list_plugins(), adapter.list_skills(), adapter.list_mcps()),
            ["coding"],
        )

        # Test CRUD writes to XDG user file, leaving repo default presets.json intact
        repo_default_before = self.paths.default_presets_file.read_text(encoding="utf-8")
        created = create_preset(
            {"name": "My Combo", "description": "Custom", "plugins": ["context-mode"], "skills": ["roblox-luau"], "mcps": []},
            self.paths,
        )
        self.assertTrue(self.paths.user_presets_file.is_file())
        updated = update_preset(
            created["id"],
            {"name": "My Combo 2", "description": "Edited", "plugins": ["context-mode"], "skills": [], "mcps": []},
            self.paths,
        )
        self.assertEqual(updated["name"], "My Combo 2")
        delete_preset(created["id"], self.paths)
        self.assertEqual(self.paths.default_presets_file.read_text(encoding="utf-8"), repo_default_before)

        # Enrich catalog reflects installed vs missing
        enriched = enrich_catalog_for_agent(
            catalog, adapter, adapter.list_plugins(), adapter.list_skills(), adapter.list_mcps()
        )
        by_id = {e["id"]: e for e in enriched}
        self.assertTrue(by_id["context-mode"]["installed"])
        self.assertFalse(by_id["blender-skills"]["installed"])


class TestHttpServer(BaseIsolatedTestCase):
    def test_api_endpoints_end_to_end(self) -> None:
        self.paths.claude_dir.mkdir(parents=True)
        _write_plugin(self.paths.claude_dir / "plugins", "context-mode", "Ctx", ["ctx"])
        _write_skill(self.paths.claude_dir / "skills", "design-taste-frontend", "Taste")
        self.paths.claude_settings_file.write_text(
            json.dumps({"enabledPlugins": {"context-mode": True}}),
            encoding="utf-8",
        )
        self.paths.claude_json_file.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

        server = create_server(0, self.paths)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def get_json(path: str) -> dict:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            def post_json(path: str, payload: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            health = get_json("/api/health")
            self.assertTrue(health["ok"])
            agents_resp = get_json("/api/agents")
            agents = agents_resp["agents"]
            self.assertEqual([a["id"] for a in agents], ["antigravity", "codex", "claude"])
            for entry in agents:
                for key in ("id", "label", "detected", "summary"):
                    self.assertIn(key, entry)
            self.assertIn(agents_resp["default_agent"], [a["id"] for a in agents])

            # Ensure static/app.js consumes /api/agents and reads a.id
            app_js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
            self.assertIn('api("/api/agents")', app_js)
            self.assertIn("a?.id", app_js)

            # Explicit antigravity, missing, and empty ?agent= all return 200 OK with antigravity
            for url in ("/api/state?agent=antigravity", "/api/state", "/api/state?agent="):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{url}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["agent"], "antigravity")

            # Literal 'undefined' agent is still rejected with 400
            with self.assertRaises(urllib.error.HTTPError) as undef_ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state?agent=undefined", timeout=5)
            self.assertEqual(undef_ctx.exception.code, 400)
            undef_ctx.exception.close()

            state = get_json("/api/state?agent=claude")
            self.assertEqual(state["agent"], "claude")
            self.assertEqual(len(state["presets"]), 15)

            pf = get_json("/api/preflight/freefall")
            self.assertIn(pf["platform"], ("linux", "windows", "macos"))
            self.assertIn("checks", pf)
            self.assertIn("notes", pf)

            cat = get_json("/api/catalog?agent=claude")
            self.assertGreaterEqual(len(cat["items"]), 30)

            preview = post_json("/api/presets/preview", {"agent": "claude", "ids": ["ui-polish", "reels-marketing"]})
            self.assertEqual(preview["preset_ids"], ["ui-polish", "reels-marketing"])
            self.assertIn("design-taste-frontend", preview["skills"])

            # Sync preview & apply endpoints
            sync_prev = post_json(
                "/api/sync/preview",
                {
                    "source_agent": "claude",
                    "target_agents": ["codex"],
                    "include_plugin_skills": True,
                    "dest_state": "disabled",
                    "mode": "copy",
                },
            )
            self.assertEqual(sync_prev["source_agent"], "claude")
            self.assertGreaterEqual(sync_prev["totals"]["to_add"], 1)

            sync_apply = post_json(
                "/api/sync/apply",
                {
                    "agent": "claude",
                    "source_agent": "claude",
                    "target_agents": ["codex"],
                    "include_plugin_skills": True,
                    "dest_state": "disabled",
                    "mode": "copy",
                },
            )
            self.assertEqual(sync_apply["result"]["totals"]["errors"], 0)
            self.assertGreaterEqual(sync_apply["result"]["totals"]["added"], 1)

            # Origin block check
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/presets/preview",
                data=json.dumps({"ids": []}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class TestWindowsSupport(BaseIsolatedTestCase):
    def test_windows_appdata_paths_and_fallbacks(self) -> None:
        with mock.patch("sys.platform", "win32"):
            with mock.patch.dict(
                os.environ,
                {"APPDATA": r"C:\Users\demo\AppData\Roaming", "LOCALAPPDATA": r"C:\Users\demo\AppData\Local"},
                clear=False,
            ):
                paths = default_paths(app_dir=ROOT)
                self.assertEqual(
                    paths.user_config_dir,
                    Path(r"C:\Users\demo\AppData\Roaming") / "agent-skill-manager",
                )
                self.assertEqual(
                    paths.user_state_dir,
                    Path(r"C:\Users\demo\AppData\Local") / "agent-skill-manager",
                )

            # Fallback when env vars unset
            clean_env = {k: v for k, v in os.environ.items() if k not in ("APPDATA", "LOCALAPPDATA")}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                with mock.patch("pathlib.Path.home", return_value=self.home):
                    fallback_paths = default_paths(app_dir=ROOT)
                    self.assertEqual(
                        fallback_paths.user_config_dir,
                        self.home.resolve() / "AppData" / "Roaming" / "agent-skill-manager",
                    )
                    self.assertEqual(
                        fallback_paths.user_state_dir,
                        self.home.resolve() / "AppData" / "Local" / "agent-skill-manager",
                    )

            # Explicit home param uses AppData/Roaming and AppData/Local
            explicit = default_paths(home=self.home, app_dir=ROOT)
            self.assertEqual(
                explicit.user_config_dir,
                self.home.resolve() / "AppData" / "Roaming" / "agent-skill-manager",
            )
            self.assertEqual(
                explicit.user_state_dir,
                self.home.resolve() / "AppData" / "Local" / "agent-skill-manager",
            )

    def test_windows_skips_posix_chmod(self) -> None:
        self.paths.claude_dir.mkdir(parents=True)
        self.paths.claude_settings_file.write_text(json.dumps({"enabledPlugins": {}}), encoding="utf-8")
        target_json = self.home / "win-test.json"
        logs: list[tuple[str, str]] = []
        with (
            mock.patch("sys.platform", "win32"),
            mock.patch("core.config.os.chmod") as mock_os_chmod,
            mock.patch("pathlib.Path.chmod") as mock_path_chmod,
        ):
            atomic_write_json(target_json, {"ok": True}, mode=0o600)
            mock_os_chmod.assert_not_called()
            mock_path_chmod.assert_not_called()

        with (
            mock.patch("sys.platform", "win32"),
            mock.patch("pathlib.Path.chmod") as mock_path_chmod,
        ):
            adapter = ClaudeAdapter(self.paths)
            adapter.backup_config(lambda lvl, msg: logs.append((lvl, msg)))
            mock_path_chmod.assert_not_called()
        self.assertTrue(json.loads(target_json.read_text(encoding="utf-8"))["ok"])

    def test_readonly_git_toggle_and_rmtree_safe(self) -> None:
        skills_dir = self.paths.gemini_config_dir / "skills"
        disabled_dir = self.paths.gemini_config_dir / "skills-disabled"
        skill_dir = _write_skill(skills_dir, "ro-skill", "Skill with read-only git object")
        git_obj_dir = skill_dir / ".git" / "objects" / "ab"
        git_obj_dir.mkdir(parents=True)
        ro_file = git_obj_dir / "cdef1234"
        ro_file.write_text("readonly object", encoding="utf-8")
        os.chmod(ro_file, stat.S_IREAD)

        adapter = AntigravityAdapter(self.paths)
        # Simulate os.replace raising OSError once to force fallback path
        real_replace = os.replace
        calls = {"count": 0}

        def flaky_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError("Simulated Windows rename failure")
            real_replace(src, dst)

        with (
            mock.patch("sys.platform", "win32"),
            mock.patch("core.config.os.replace", side_effect=flaky_replace),
        ):
            adapter.toggle_skill("ro-skill", False)

        moved = disabled_dir / "ro-skill"
        self.assertTrue(moved.is_dir())
        self.assertTrue((moved / ".git" / "objects" / "ab" / "cdef1234").is_file())
        self.assertFalse(skill_dir.exists())

        # rmtree_safe clears read-only .git object cleanly
        with mock.patch("sys.platform", "win32"):
            rmtree_safe(moved)
        self.assertFalse(moved.exists())

    def test_windows_find_bin_resolves_cmd_shim(self) -> None:
        shim = r"C:\Users\demo\AppData\Roaming\npm\codex.cmd"
        with (
            mock.patch("sys.platform", "win32"),
            mock.patch("core.config.shutil.which", return_value=shim) as mock_which,
        ):
            resolved = find_bin("codex", self.home)
        self.assertEqual(resolved, shim)
        mock_which.assert_called_once_with("codex")

    def test_windows_browser_detection_and_fallback(self) -> None:
        edge_path = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
        chrome_path = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        url = "http://127.0.0.1:8742"
        win_env = {
            "ProgramFiles(x86)": r"C:\Program Files (x86)",
            "ProgramFiles": r"C:\Program Files",
            "LOCALAPPDATA": r"C:\Users\demo\AppData\Local",
        }

        with mock.patch("sys.platform", "win32"):
            # Edge preferred via filesystem path
            with (
                mock.patch("core.launcher.shutil.which", return_value=None),
                mock.patch("core.launcher.os.path.isfile", side_effect=lambda p: p == edge_path),
                mock.patch("core.launcher.subprocess.Popen") as mock_popen,
                mock.patch("core.launcher.webbrowser.open") as mock_wb,
            ):
                self.assertEqual(find_windows_browser(env=win_env), ("edge", edge_path))
                mode = open_browser(url, paths=self.paths, env=win_env)
                self.assertEqual(mode, "app-mode")
                cmd = mock_popen.call_args[0][0]
                self.assertEqual(cmd[0], edge_path)
                self.assertIn(f"--app={url}", cmd)
                self.assertTrue(any(arg.startswith("--user-data-dir=") for arg in cmd))
                mock_wb.assert_not_called()

            # Chrome fallback when Edge missing
            with (
                mock.patch("core.launcher.shutil.which", return_value=None),
                mock.patch("core.launcher.os.path.isfile", side_effect=lambda p: p == chrome_path),
                mock.patch("core.launcher.subprocess.Popen") as mock_popen,
                mock.patch("core.launcher.webbrowser.open") as mock_wb,
            ):
                self.assertEqual(find_windows_browser(env=win_env), ("chrome", chrome_path))
                mode = open_browser(url, paths=self.paths, env=win_env)
                self.assertEqual(mode, "app-mode")
                self.assertEqual(mock_popen.call_args[0][0], [chrome_path, f"--app={url}"])
                mock_wb.assert_not_called()

            # webbrowser.open fallback when neither Edge nor Chrome found
            with (
                mock.patch("core.launcher.shutil.which", return_value=None),
                mock.patch("core.launcher.os.path.isfile", return_value=False),
                mock.patch("core.launcher.subprocess.Popen") as mock_popen,
                mock.patch("core.launcher.webbrowser.open") as mock_wb,
            ):
                self.assertIsNone(find_windows_browser(env=win_env))
                mode = open_browser(url, paths=self.paths, env=win_env)
                self.assertEqual(mode, "webbrowser")
                mock_popen.assert_not_called()
                mock_wb.assert_called_once_with(url)


class TestFreefallDesktopControl(BaseIsolatedTestCase):
    def test_catalog_and_presets_exclude_cua_driver_and_isolate_freefall(self) -> None:
        catalog = json.loads((ROOT / "data" / "catalog.json").read_text(encoding="utf-8"))
        presets = json.loads((ROOT / "data" / "presets.json").read_text(encoding="utf-8"))
        sources = json.loads((ROOT / "data" / "sources.json").read_text(encoding="utf-8"))

        # Ensure cua-driver is strictly excluded
        for blob in (catalog, presets, sources):
            self.assertNotIn("cua-driver", json.dumps(blob).lower())

        ff = next(c for c in catalog if c["id"] == "freefall")
        self.assertEqual(ff["tier"], "medium")
        self.assertEqual(ff["category"], "Desktop Control")
        self.assertEqual(ff["kind"], "mcp")
        self.assertEqual(ff["repo"], "https://github.com/walidboulanouar/freefall")
        self.assertEqual(ff["mcp_config"]["args"], ["mcp"])
        self.assertEqual(set(ff["agents"]), {"antigravity", "codex", "claude"})

        dc = next(p for p in presets if p["id"] == "desktop-control")
        self.assertEqual(dc["name"], "Desktop Control")
        self.assertEqual(sorted(dc["plugins"]), ["caveman", "context-mode"])
        self.assertEqual(dc["skills"], [])
        self.assertEqual(dc["mcps"], ["freefall"])

        for p in presets:
            if p["id"] != "desktop-control":
                self.assertNotIn("freefall", p.get("mcps", []), f"{p['id']} must leave freefall disabled")

    def test_desktop_control_preset_toggle_disables_freefall_on_switch(self) -> None:
        self.paths.claude_dir.mkdir(parents=True)
        _write_plugin(self.paths.claude_dir / "plugins", "context-mode", "Ctx", ["ctx"])
        _write_plugin(self.paths.claude_dir / "plugins", "caveman", "Terse", ["caveman"])
        _write_plugin(self.paths.claude_dir / "plugins", "superpowers", "Workflow", ["tdd"])
        self.paths.claude_settings_file.write_text(
            json.dumps({"enabledPlugins": {"context-mode": True, "caveman": False, "superpowers": False}}),
            encoding="utf-8",
        )
        self.paths.claude_json_file.write_text(
            json.dumps({"mcpServers": {}}),
            encoding="utf-8",
        )
        adapter = ClaudeAdapter(self.paths)
        adapter.add_mcp_disabled("freefall", {"command": "freefall", "args": ["mcp"]})

        # Apply Desktop Control -> freefall enabled
        res_dc = apply_presets(["desktop-control"], adapter, self.paths)
        self.assertEqual(res_dc["errors"], [])
        mcps = {m["name"]: m["enabled"] for m in adapter.list_mcps()}
        self.assertTrue(mcps["freefall"])
        plugins = {p["name"]: p["enabled"] for p in adapter.list_plugins()}
        self.assertTrue(plugins["context-mode"])
        self.assertTrue(plugins["caveman"])

        # Switch to Coding -> freefall disabled
        apply_presets(["coding"], adapter, self.paths)
        mcps = {m["name"]: m["enabled"] for m in adapter.list_mcps()}
        self.assertFalse(mcps["freefall"])

        # Re-enable Desktop Control, then switch to Minimal -> freefall disabled
        apply_presets(["desktop-control"], adapter, self.paths)
        self.assertTrue({m["name"]: m["enabled"] for m in adapter.list_mcps()}["freefall"])
        apply_presets(["minimal"], adapter, self.paths)
        self.assertFalse({m["name"]: m["enabled"] for m in adapter.list_mcps()}["freefall"])

    def test_preflight_linux_wayland_fedora_kde(self) -> None:
        os_rel = 'ID=fedora\nPRETTY_NAME="Fedora Linux 45 (KDE Plasma Desktop Edition)"\n'
        env = {
            "XDG_SESSION_TYPE": "wayland",
            "XDG_CURRENT_DESKTOP": "KDE",
            "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1",
        }
        present = {
            "/usr/libexec/xdg-desktop-portal",
            "/usr/libexec/xdg-desktop-portal-kde",
            "/usr/bin/pipewire",
            "/usr/libexec/at-spi-bus-launcher",
            "/usr/bin/fusermount3",
        }
        with (
            mock.patch("core.freefall._path_exists", side_effect=lambda p: p in present),
            mock.patch("core.freefall._which", return_value=None),
            mock.patch("core.freefall._check_ldconfig_lib", return_value=True),
            mock.patch("core.freefall.find_freefall_binary", return_value="/usr/local/bin/freefall"),
        ):
            pf = run_freefall_preflight(
                home=self.home,
                platform_name="linux",
                machine="x86_64",
                env=env,
                os_release_text=os_rel,
            )
        self.assertEqual(pf["status"], "ready")
        self.assertTrue(pf["ready"])
        self.assertEqual(pf["session_type"], "wayland")
        joined_notes = " ".join(pf["notes"])
        self.assertIn("ScreenCast picker", joined_notes)
        self.assertIn("password-manager", joined_notes.lower())
        self.assertIn("freefall stop", joined_notes)
        self.assertIn("SIGUSR1", joined_notes)
        self.assertIn("double-Esc", joined_notes)

        # Missing portal-kde, pipewire, at-spi, and libfuse.so.2
        with (
            mock.patch("core.freefall._path_exists", return_value=False),
            mock.patch("core.freefall._which", return_value=None),
            mock.patch("core.freefall._check_ldconfig_lib", return_value=False),
            mock.patch("core.freefall.find_freefall_binary", return_value=None),
        ):
            pf_miss = run_freefall_preflight(
                home=self.home,
                platform_name="linux",
                machine="x86_64",
                env={"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "KDE"},
                os_release_text=os_rel,
            )
        self.assertEqual(pf_miss["status"], "missing_deps")
        self.assertFalse(pf_miss["ready"])
        by_id = {c["id"]: c for c in pf_miss["checks"]}
        self.assertIn("sudo dnf install -y", by_id["portal"]["install_cmd"])
        self.assertIn("xdg-desktop-portal-kde", by_id["portal"]["install_cmd"])
        self.assertEqual(by_id["pipewire"]["install_cmd"], "sudo dnf install -y pipewire")
        self.assertEqual(by_id["at-spi"]["install_cmd"], "sudo dnf install -y at-spi2-core")
        self.assertIn("fuse-libs", by_id["fuse"]["install_cmd"])
        self.assertIn("--appimage-extract", by_id["fuse"]["detail"])

    def test_preflight_linux_x11_ubuntu_and_arch(self) -> None:
        ubuntu_rel = 'ID=ubuntu\nID_LIKE=debian\nPRETTY_NAME="Ubuntu 24.04"\n'
        arch_rel = 'ID=arch\nPRETTY_NAME="Arch Linux"\n'
        with (
            mock.patch("core.freefall._path_exists", return_value=False),
            mock.patch("core.freefall._which", return_value=None),
            mock.patch("core.freefall._check_ldconfig_lib", return_value=False),
            mock.patch("core.freefall.find_freefall_binary", return_value=None),
        ):
            pf_ub = run_freefall_preflight(
                home=self.home,
                platform_name="linux",
                machine="x86_64",
                env={"XDG_SESSION_TYPE": "x11", "XDG_CURRENT_DESKTOP": "GNOME"},
                os_release_text=ubuntu_rel,
            )
            pf_arch = run_freefall_preflight(
                home=self.home,
                platform_name="linux",
                machine="x86_64",
                env={"XDG_SESSION_TYPE": "x11", "XDG_CURRENT_DESKTOP": "KDE"},
                os_release_text=arch_rel,
            )
        self.assertEqual(pf_ub["session_type"], "x11")
        self.assertIn("X11", " ".join(pf_ub["notes"]))
        ub_by_id = {c["id"]: c for c in pf_ub["checks"]}
        self.assertIn("sudo apt install -y", ub_by_id["portal"]["install_cmd"])
        self.assertIn("xdg-desktop-portal-gnome", ub_by_id["portal"]["install_cmd"])
        self.assertEqual(ub_by_id["fuse"]["install_cmd"], "sudo apt install -y libfuse2t64")

        arch_by_id = {c["id"]: c for c in pf_arch["checks"]}
        self.assertIn("sudo pacman -S --needed", arch_by_id["portal"]["install_cmd"])
        self.assertEqual(arch_by_id["fuse"]["install_cmd"], "sudo pacman -S --needed fuse2")

    def test_preflight_windows_and_macos(self) -> None:
        win_exe = r"C:\Users\demo\AppData\Local\Programs\Freefall\freefall.exe"
        win_env = {"LOCALAPPDATA": r"C:\Users\demo\AppData\Local", "ProgramFiles": r"C:\Program Files"}
        with (
            mock.patch("core.freefall._which", return_value=None),
            mock.patch("core.freefall._is_file", side_effect=lambda p: p == win_exe),
            mock.patch("core.freefall._windows_build_number", return_value=22631),
        ):
            pf_win = run_freefall_preflight(home=self.home, platform_name="win32", machine="AMD64", env=win_env)
        self.assertEqual(pf_win["status"], "ready")
        self.assertEqual(pf_win["binary"], win_exe)
        self.assertIn("SmartScreen", " ".join(pf_win["notes"]))
        self.assertIn("UI Automation", " ".join(pf_win["notes"]))

        with (
            mock.patch("core.freefall._which", return_value=None),
            mock.patch("core.freefall._is_file", return_value=False),
            mock.patch("core.freefall._windows_build_number", return_value=17763),
        ):
            pf_old = run_freefall_preflight(home=self.home, platform_name="win32", machine="AMD64", env=win_env)
        self.assertEqual(pf_old["status"], "missing_deps")
        self.assertEqual({c["id"]: c for c in pf_old["checks"]}["wgc"]["status"], "missing")

        with (
            mock.patch("core.freefall._which", return_value=None),
            mock.patch("core.freefall._is_file", return_value=False),
        ):
            pf_mac = run_freefall_preflight(home=self.home, platform_name="darwin", machine="arm64", env={})
            pf_intel = run_freefall_preflight(home=self.home, platform_name="darwin", machine="x86_64", env={})
        self.assertTrue(pf_mac["ready"])
        mac_notes = " ".join(pf_mac["notes"])
        for perm in ("Screen Recording", "Accessibility", "Microphone"):
            self.assertIn(perm, mac_notes)
        self.assertFalse(pf_intel["ready"])
        self.assertEqual({c["id"]: c for c in pf_intel["checks"]}["arch"]["status"], "missing")

    def test_sha256sums_verification_and_install_configures_disabled_mcp(self) -> None:
        payload = b"fake-freefall-appimage-binary"
        good_sha = hashlib.sha256(payload).hexdigest()
        sums = parse_sha256sums(f"{good_sha}  Freefall-linux-x86_64.AppImage\n# comment\n")
        self.assertEqual(sums["Freefall-linux-x86_64.AppImage"], good_sha)

        sample = self.home / "Freefall-linux-x86_64.AppImage"
        sample.write_bytes(payload)
        self.assertEqual(verify_file_sha256(sample, good_sha), good_sha)
        with self.assertRaises(RuntimeError):
            verify_file_sha256(sample, "0" * 64)

        self.paths.claude_dir.mkdir(parents=True)
        self.paths.claude_json_file.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        adapter = ClaudeAdapter(self.paths)
        logs: list[tuple[str, str]] = []

        def fake_download(url: str, dest: Path, timeout: int = 180) -> None:
            if dest.name == "SHA256SUMS":
                dest.write_text(f"{good_sha}  Freefall-linux-x86_64.AppImage\n", encoding="utf-8")
            else:
                dest.write_bytes(payload)

        fake_release = {
            "tag": "v0.9.0",
            "assets": {
                "SHA256SUMS": "https://github.com/walidboulanouar/freefall/releases/download/v0.9.0/SHA256SUMS",
                "Freefall-linux-x86_64.AppImage": "https://github.com/walidboulanouar/freefall/releases/download/v0.9.0/Freefall-linux-x86_64.AppImage",
            },
        }
        fake_preflight = {
            "platform": "linux",
            "arch": "x86_64",
            "session_type": "wayland",
            "desktop": "KDE",
            "distro": {"id": "fedora", "name": "Fedora", "pkg_manager": "dnf"},
            "binary": None,
            "status": "warning",
            "ready": True,
            "stop_hint": "freefall stop",
            "checks": [{"id": "fuse", "label": "FUSE", "status": "ok", "detail": "ok", "install_cmd": ""}],
            "notes": ["note"],
        }

        with (
            mock.patch("core.freefall.run_freefall_preflight", return_value=fake_preflight),
            mock.patch("core.freefall.find_freefall_binary", return_value=None),
            mock.patch("core.freefall.fetch_latest_freefall_release", return_value=fake_release),
            mock.patch("core.freefall._download_to_file", side_effect=fake_download),
        ):
            res = install_freefall(adapter, lambda lvl, msg: logs.append((lvl, msg)), enable=False)

        self.assertEqual(res["status"], "installed")
        self.assertEqual(res["tag"], "v0.9.0")
        expected_bin = str(self.home / ".local" / "bin" / "freefall")
        self.assertEqual(res["binary"], expected_bin)
        self.assertTrue(Path(expected_bin).is_file())
        mcps = {m["name"]: m for m in adapter.list_mcps()}
        self.assertIn("freefall", mcps)
        self.assertFalse(mcps["freefall"]["enabled"])
        self.assertEqual(mcps["freefall"]["target"], expected_bin)
        self.assertEqual(mcps["freefall"]["args"], ["mcp"])
        self.assertFalse(any("sudo dnf" in m and "Running" in m for _, m in logs))


class TestCodexPresetResolution(BaseIsolatedTestCase):
    def test_minimal_coding_and_reels_map_plugins_to_codex_skills_and_mcps(self) -> None:
        agents_skills = self.paths.agents_dir / "skills"
        agents_skills.mkdir(parents=True)
        # Equivalent skills for caveman, superpowers, and instagram-agent
        _write_skill(agents_skills, "caveman", "Terse replies")
        _write_skill(agents_skills, "caveman-review", "Compressed code review")
        _write_skill(agents_skills, "brainstorming", "Superpowers brainstorming")
        _write_skill(agents_skills, "test-driven-development", "Superpowers TDD")
        _write_skill(agents_skills, "ig-reel", "Instagram reel hook")
        _write_skill(agents_skills, "ig-caption", "Instagram caption")
        # Standalone skills for Reels & Marketing
        for s in (
            "ffmpeg-skill",
            "hyperframes",
            "hyperframes-cli",
            "hyperframes-registry",
            "media-use",
            "openmotion",
            "reverse-any-video",
            "style-sampling",
        ):
            _write_skill(agents_skills, s, f"{s} skill")

        self.paths.codex_dir.mkdir(parents=True)
        self.paths.codex_config_file.write_text(
            '[mcp_servers.context-mode]\nenabled = true\ncommand = "npx"\nargs = ["-y", "context-mode"]\n\n'
            '[mcp_servers.openmotion]\nenabled = false\ncommand = "npx"\nargs = ["-y", "openmotion-mcp"]\n',
            encoding="utf-8",
        )

        adapter = CodexAdapter(self.paths)
        presets = load_presets(self.paths)
        catalog = load_catalog(self.paths)
        plugins = adapter.list_plugins()
        skills = adapter.list_skills()
        mcps = adapter.list_mcps()

        annotated = {
            p["id"]: p
            for p in annotate_presets_missing(presets, adapter, plugins, skills, mcps, catalog)
        }
        # Minimal / Clean resolves context-mode MCP with 0 missing and 0p·0s·1m
        self.assertEqual(annotated["minimal"]["missing_items"], [])
        self.assertEqual(annotated["minimal"]["display_counts"], {"plugins": 0, "skills": 0, "mcps": 1})

        # Coding resolves context-mode MCP + 4 mapped skills with 0 missing and 0p·4s·1m
        self.assertEqual(annotated["coding"]["missing_items"], [])
        self.assertEqual(annotated["coding"]["display_counts"], {"plugins": 0, "skills": 4, "mcps": 1})

        # Reels & Marketing maps instagram-agent to ig-reel + ig-caption (not flagged missing)
        reels_missing = {m["id"] for m in annotated["reels-marketing"]["missing_items"]}
        self.assertNotIn("instagram-agent", reels_missing)
        self.assertEqual(annotated["reels-marketing"]["display_counts"]["plugins"], 0)
        self.assertEqual(annotated["reels-marketing"]["display_counts"]["skills"], 10)
        self.assertEqual(annotated["reels-marketing"]["display_counts"]["mcps"], 1)

        # Catalog enrichment marks context-mode, caveman, superpowers, instagram-agent installed on Codex
        enriched = {
            e["id"]: e
            for e in enrich_catalog_for_agent(catalog, adapter, plugins, skills, mcps)
        }
        for cid in ("context-mode", "caveman", "superpowers", "instagram-agent"):
            self.assertTrue(enriched[cid]["installed"], f"Expected {cid} installed on Codex")

        # Apply Coding -> mapped skills enabled, context-mode enabled, ig-* disabled
        res_coding = apply_presets(["coding"], adapter, self.paths, catalog)
        self.assertEqual(res_coding["errors"], [])
        sk_after = {s["id"]: s["enabled"] for s in adapter.list_skills()}
        mcp_after = {m["name"]: m["enabled"] for m in adapter.list_mcps()}
        self.assertTrue(sk_after["caveman"])
        self.assertTrue(sk_after["caveman-review"])
        self.assertTrue(sk_after["brainstorming"])
        self.assertTrue(sk_after["test-driven-development"])
        self.assertFalse(sk_after["ig-reel"])
        self.assertTrue(mcp_after["context-mode"])
        self.assertEqual(
            detect_active_presets(presets, adapter.list_plugins(), adapter.list_skills(), adapter.list_mcps(), adapter=adapter, catalog=catalog),
            ["coding"],
        )

        # Apply Minimal -> mapped coding skills disabled, context-mode stays enabled
        res_min = apply_presets(["minimal"], adapter, self.paths, catalog)
        self.assertEqual(res_min["errors"], [])
        sk_min = {s["id"]: s["enabled"] for s in adapter.list_skills()}
        mcp_min = {m["name"]: m["enabled"] for m in adapter.list_mcps()}
        self.assertFalse(sk_min["caveman"])
        self.assertFalse(sk_min["brainstorming"])
        self.assertTrue(mcp_min["context-mode"])
        self.assertEqual(
            detect_active_presets(presets, adapter.list_plugins(), adapter.list_skills(), adapter.list_mcps(), adapter=adapter, catalog=catalog),
            ["minimal"],
        )


class TestSkillSync(BaseIsolatedTestCase):
    def test_sync_preview_and_apply_antigravity_to_codex_and_claude(self) -> None:
        g_skills = self.paths.gemini_config_dir / "skills"
        g_plugins = self.paths.gemini_config_dir / "plugins"
        g_skills.mkdir(parents=True)
        g_plugins.mkdir(parents=True)

        # Standalone skill with companion dirs (scripts/, references/, templates/)
        rich_skill = _write_skill(g_skills, "rich-skill", "Skill with companion files")
        (rich_skill / "scripts").mkdir()
        (rich_skill / "scripts" / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (rich_skill / "references").mkdir()
        (rich_skill / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")
        (rich_skill / "templates").mkdir()
        (rich_skill / "templates" / "tpl.txt").write_text("template\n", encoding="utf-8")

        # Symlinked standalone skill (like hyperframes)
        ext_hf = _write_skill(self.home / "ext-store", "hyperframes", "HyperFrames external skill")
        (g_skills / "hyperframes").symlink_to(ext_hf)

        # Plugin with both a pure SKILL.md skill and native runtime hooks/rules/mcp_config
        caveman_plugin = _write_plugin(g_plugins, "caveman", "Terse", ["caveman"])
        (caveman_plugin / "rules").mkdir()
        (caveman_plugin / "rules" / "AGENTS.md").write_text("Be terse.\n", encoding="utf-8")

        # Existing skill in Codex (should be skipped unless overwrite=True)
        codex_skills = self.paths.agents_dir / "skills"
        existing_codex = _write_skill(codex_skills, "rich-skill", "Old Codex copy")
        (existing_codex / "marker.txt").write_text("keep-me", encoding="utf-8")

        # Dry-run preview (disabled by default, no overwrite)
        prev = preview_skill_sync(
            source_agent="antigravity",
            target_agents=["codex", "claude"],
            paths=self.paths,
            include_plugin_skills=True,
            dest_state="disabled",
            mode="copy",
            overwrite=False,
        )
        by_target = {t["agent"]: t for t in prev["targets"]}
        codex_add_ids = {r["id"] for r in by_target["codex"]["to_add"]}
        codex_skip_ids = {r["id"] for r in by_target["codex"]["skipped"]}
        self.assertEqual(codex_add_ids, {"caveman", "hyperframes"})
        self.assertEqual(codex_skip_ids, {"rich-skill"})
        self.assertEqual(by_target["codex"]["est_added_tokens"], 0)
        self.assertEqual(len(by_target["codex"]["incompatible"]), 1)
        self.assertEqual(by_target["codex"]["incompatible"][0]["reason"], "Skipped: requires native plugin")

        # Apply sync as disabled
        res = apply_skill_sync(
            source_agent="antigravity",
            target_agents=["codex", "claude"],
            paths=self.paths,
            include_plugin_skills=True,
            dest_state="disabled",
            mode="copy",
            overwrite=False,
        )
        self.assertEqual(res["totals"]["errors"], 0)
        # Backups created in XDG backups_dir
        res_by_target = {t["agent"]: t for t in res["targets"]}
        self.assertTrue(Path(res_by_target["codex"]["backup_path"]).is_dir())
        self.assertTrue(Path(res_by_target["claude"]["backup_path"]).is_dir())

        # Disabled destination respected; existing codex rich-skill untouched; source symlink untouched
        self.assertTrue((self.paths.agents_dir / "skills-disabled" / "hyperframes" / "SKILL.md").is_file())
        self.assertTrue((self.paths.agents_dir / "skills-disabled" / "caveman" / "SKILL.md").is_file())
        self.assertTrue((existing_codex / "marker.txt").is_file())
        self.assertTrue((g_skills / "hyperframes").is_symlink())

        # Claude got rich-skill with companion files in skills-disabled/
        claude_rich = self.paths.claude_dir / "skills-disabled" / "rich-skill"
        self.assertTrue((claude_rich / "scripts" / "run.sh").is_file())
        self.assertTrue((claude_rich / "references" / "guide.md").is_file())
        self.assertTrue((claude_rich / "templates" / "tpl.txt").is_file())

        # Overwrite=True replaces existing rich-skill cleanly
        res_ow = apply_skill_sync(
            source_agent="antigravity",
            target_agents=["codex"],
            paths=self.paths,
            include_plugin_skills=False,
            dest_state="match",
            mode="copy",
            overwrite=True,
        )
        self.assertEqual(res_ow["totals"]["errors"], 0)
        self.assertIn("rich-skill", res_ow["targets"][0]["overwritten"])
        self.assertTrue((self.paths.agents_dir / "skills" / "rich-skill" / "scripts" / "run.sh").is_file())
        self.assertFalse((self.paths.agents_dir / "skills" / "rich-skill" / "marker.txt").exists())

        # Windows forces Copy even when Symlink requested
        with mock.patch("sys.platform", "win32"):
            win_prev = preview_skill_sync(
                source_agent="antigravity",
                target_agents=["codex"],
                paths=self.paths,
                mode="symlink",
            )
        self.assertFalse(win_prev["symlink_supported"])
        self.assertEqual(win_prev["effective_mode"], "copy")


if __name__ == "__main__":
    unittest.main()
