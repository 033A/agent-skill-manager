"""Isolated test suite for agent-skill-manager (uses temp HOME/XDG; never touches real configs)."""

from __future__ import annotations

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
from core.launcher import find_windows_browser, open_browser
from core.presets import (
    apply_presets,
    compute_preset_union,
    create_preset,
    delete_preset,
    detect_active_presets,
    load_presets,
    update_preset,
)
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
            self.assertEqual(len(state["presets"]), 14)

            cat = get_json("/api/catalog?agent=claude")
            self.assertGreaterEqual(len(cat["items"]), 30)

            preview = post_json("/api/presets/preview", {"agent": "claude", "ids": ["ui-polish", "reels-marketing"]})
            self.assertEqual(preview["preset_ids"], ["ui-polish", "reels-marketing"])
            self.assertIn("design-taste-frontend", preview["skills"])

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


if __name__ == "__main__":
    unittest.main()
