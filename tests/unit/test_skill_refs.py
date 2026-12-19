"""Tests for adapter-specific Specular skill references."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from specular import layout, skill_refs


class TestSkillRefs(unittest.TestCase):
    def test_missing_bundle_stops_before_a_model_request(self) -> None:
        with (
            mock.patch("specular.skill_refs.codex_plugin_status", return_value="absent"),
            mock.patch("specular.skill_refs._local_skill_files", return_value={}),
            self.assertRaisesRegex(ValueError, "reinstall specular-cli"),
        ):
            skill_refs.materialize_skill_refs(skill_refs.prompt_skill_ids("code-analysis"), "codex")

    def test_same_name_project_skill_does_not_redirect_bundled_instructions(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, HOME=tmp, CODEX_HOME=tmp),
            mock.patch("specular.skill_refs.codex_plugin_status", return_value="absent"),
        ):
            link = Path(tmp) / ".agents/skills/code-analysis"
            link.parent.mkdir(parents=True)
            link.symlink_to(skill_refs.SKILLS_ROOT / "code_analysis")
            project = Path(tmp) / "other"
            foreign = project / ".agents/skills/code-analysis/SKILL.md"
            foreign.parent.mkdir(parents=True)
            foreign.write_text("different skill")
            prompt = skill_refs.materialize_skill_refs(
                skill_refs.prompt_skill_ids("code-analysis"), "codex", cwd=project
            )
            self.assertNotIn("$code-analysis", prompt)
            self.assertIn(str(skill_refs.SKILLS_ROOT / "code_analysis/SKILL.md"), prompt)

    def test_codex_uses_bundle_without_registration(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, HOME=tmp, CODEX_HOME=tmp),
            mock.patch("specular.skill_refs.subprocess.run", side_effect=subprocess.TimeoutExpired("codex", 5)),
        ):
            prompt = skill_refs.prompt_skill_ids("code-analysis")
            resolved = skill_refs.materialize_skill_refs(prompt, "codex")
            self.assertIn(str(skill_refs.SKILLS_ROOT / "code_analysis/SKILL.md"), resolved)
            self.assertNotIn("$code-analysis", resolved)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_codex_project_skill_and_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, HOME=tmp, CODEX_HOME=tmp):
            project = Path(tmp) / "project"
            nested = project / "nested"
            nested.mkdir(parents=True)
            (project / ".git").mkdir()
            link = project / ".agents/skills/code-analysis"
            link.parent.mkdir(parents=True)
            link.symlink_to(skill_refs.SKILLS_ROOT / "code_analysis")
            prompt = skill_refs.prompt_skill_ids("code-analysis")
            result = subprocess.CompletedProcess([], 0, '{"installed":[]}', "")
            with mock.patch("specular.skill_refs.subprocess.run", return_value=result) as run:
                resolved = skill_refs.materialize_skill_refs(prompt, "codex", cwd=nested, codex_profile="work")
                self.assertIn("$code-analysis", resolved)
                self.assertIn("work", run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs["cwd"], str(nested.resolve()))
                link.unlink()
                link.symlink_to(project / "missing")
                self.assertIn("SKILL.md", skill_refs.materialize_skill_refs(prompt, "codex", cwd=nested))
                (Path(tmp) / "work.config.toml").write_text('[[skills.config]]\nname="code-analysis"\nenabled=false\n')
                with self.assertRaisesRegex(ValueError, "disabled"):
                    skill_refs.materialize_skill_refs(prompt, "codex", cwd=nested, codex_profile="work")

    def test_legacy_plugin_command_has_one_time_budget(self) -> None:
        unsupported = subprocess.CompletedProcess([], 2, "", "unexpected argument '--marketplace' found")
        result = subprocess.CompletedProcess([], 0, '{"installed":[{"name":"specular-codex"}]}', "")
        with mock.patch("specular.skill_refs.subprocess.run", side_effect=[unsupported, result]) as run:
            self.assertEqual(skill_refs._probe_codex_plugin("codex", "/home/test", "/legacy", "/repo"), "enabled")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], ["codex", "plugin", "list", "--json"])
        self.assertLessEqual(run.call_args.kwargs["timeout"], 5)

    def test_portable_reference_contains_no_eager_codex_invocation(self) -> None:
        prompt = skill_refs.prompt_skill_ids("code-analysis")

        self.assertIn("**code-analysis**", prompt)
        self.assertIn("<!-- specular-skill:", prompt)
        self.assertIn(":code-analysis -->", prompt)
        self.assertNotIn("$code-analysis", prompt)
        self.assertNotIn("$specular-codex:code-analysis", prompt)

    def test_installed_skill_adapters_keep_only_registered_name(self) -> None:
        prompt = f"Use {skill_refs.prompt_skill_ids('code-analysis')} now."

        with mock.patch(
            "specular.skill_refs.codex_plugin_status",
            side_effect=AssertionError("non-Codex adapters must not probe Codex"),
        ):
            for adapter in ("/adapter/claude-code.sh", "/adapter/copilot-cli.sh"):
                with self.subTest(adapter=adapter):
                    resolved = skill_refs.materialize_skill_refs(prompt, adapter)

                    self.assertEqual(resolved, "Use **code-analysis** now.")

    def test_isolated_wheel_launch_does_not_depend_on_local_links(self) -> None:
        prompt = skill_refs.prompt_skill_ids("code-analysis")
        with mock.patch.object(layout, "installed", return_value=True):
            for agent in ("claude-code", "copilot-cli"):
                resolved = skill_refs.materialize_skill_refs(prompt, agent, isolated=True)
                self.assertIn("/skills/code_analysis/SKILL.md", resolved)

    def test_installed_adapters_include_the_directory_containing_the_prompt_skill(self) -> None:
        from specular.adapters import cursor_cli, opencode

        env = {"SPECULAR_ROOT": "/different/runtime", "OPENCODE_PERMISSION": '{"external_directory":"deny"}'}
        skills = str(skill_refs.SKILLS_ROOT.resolve())
        opencode._allow_external_directories(env)
        self.assertEqual(json.loads(env["OPENCODE_PERMISSION"])["external_directory"][skills + "/**"], "allow")
        self.assertIn(skills, cursor_cli._extra_workspace_dirs(env, skill_refs.SKILLS_ROOT.parent))

    def test_local_skill_adapters_receive_skill_file_path(self) -> None:
        prompt = f"Use {skill_refs.prompt_skill_ids('code-analysis')} now."

        for adapter in (
            "/adapter/opencode.sh",
            "/adapter/pi.sh",
            "/adapter/agy.sh",
            "/adapter/cursor-cli.sh",
            "/adapter/kiro-cli.sh",
        ):
            with self.subTest(adapter=adapter):
                resolved = skill_refs.materialize_skill_refs(prompt, adapter)

                self.assertIn("Use **code-analysis**", resolved)
                self.assertIn("/skills/code_analysis/SKILL.md", resolved)
                self.assertIn("read the local Specular skill file", resolved)
                self.assertNotIn("<!-- specular-skill:", resolved)

    def test_codex_materializes_exactly_one_id(self) -> None:
        prompt = f"Use {skill_refs.prompt_skill_ids('code-analysis')} now."

        standalone = skill_refs.materialize_skill_refs(
            prompt,
            "/adapter/codex.sh",
            codex_plugin_enabled=False,
        )
        plugin = skill_refs.materialize_skill_refs(
            prompt,
            "/adapter/codex.sh",
            codex_plugin_enabled=True,
        )

        self.assertIn("$code-analysis", standalone)
        self.assertNotIn("$specular-codex:code-analysis", standalone)
        self.assertIn("$specular-codex:code-analysis", plugin)
        self.assertNotIn("$code-analysis", plugin)

    def test_plugin_probe_requires_an_enabled_installed_plugin(self) -> None:
        payload = {
            "installed": [
                {
                    "name": skill_refs.CODEX_PLUGIN_NAME,
                    "installed": True,
                    "enabled": True,
                }
            ]
        }
        result = subprocess.CompletedProcess([], 0, json.dumps(payload), "")

        skill_refs._probe_codex_plugin.cache_clear()
        self.addCleanup(skill_refs._probe_codex_plugin.cache_clear)
        with mock.patch("specular.skill_refs.subprocess.run", return_value=result) as run:
            self.assertEqual(skill_refs._probe_codex_plugin("codex", "/home/test", "/codex/test", "/repo"), "enabled")
            self.assertEqual(skill_refs._probe_codex_plugin("codex", "/home/test", "/codex/test", "/repo"), "enabled")

        self.assertEqual(run.call_count, 1)
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["codex", "plugin", "list", "--marketplace", "specular", "--json"])
        self.assertEqual(kwargs["env"]["HOME"], "/home/test")
        self.assertEqual(kwargs["env"]["CODEX_HOME"], "/codex/test")
        self.assertEqual(kwargs["cwd"], "/repo")

    def test_plugin_probe_rejects_disabled_plugin(self) -> None:
        payload = {
            "installed": [
                {
                    "name": skill_refs.CODEX_PLUGIN_NAME,
                    "installed": True,
                    "enabled": False,
                }
            ]
        }
        result = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
        skill_refs._probe_codex_plugin.cache_clear()
        self.addCleanup(skill_refs._probe_codex_plugin.cache_clear)

        with mock.patch("specular.skill_refs.subprocess.run", return_value=result):
            self.assertEqual(skill_refs._probe_codex_plugin("codex", "/home/test", "/codex/test", "/repo"), "disabled")

    def test_plugin_probe_timeout_does_not_assume_a_standalone_skill(self) -> None:
        skill_refs._probe_codex_plugin.cache_clear()
        self.addCleanup(skill_refs._probe_codex_plugin.cache_clear)
        with mock.patch(
            "specular.skill_refs.subprocess.run",
            side_effect=subprocess.TimeoutExpired("codex", 5),
        ):
            self.assertEqual(skill_refs._probe_codex_plugin("codex", "/home/test", "/codex/test", "/repo"), "unknown")

    def test_plugin_probe_falls_back_on_non_object_json(self) -> None:
        result = subprocess.CompletedProcess([], 0, "[]", "")
        skill_refs._probe_codex_plugin.cache_clear()
        self.addCleanup(skill_refs._probe_codex_plugin.cache_clear)
        with mock.patch("specular.skill_refs.subprocess.run", return_value=result):
            self.assertEqual(skill_refs._probe_codex_plugin("codex", "/home/test", "/codex/test", "/repo"), "unknown")

    def test_plugin_probe_cache_is_scoped_to_codex_home(self) -> None:
        result = subprocess.CompletedProcess([], 0, '{"installed": []}', "")
        skill_refs._probe_codex_plugin.cache_clear()
        self.addCleanup(skill_refs._probe_codex_plugin.cache_clear)
        with mock.patch("specular.skill_refs.subprocess.run", return_value=result) as run:
            skill_refs._probe_codex_plugin("codex", "/home/test", "/codex/one", "/repo")
            skill_refs._probe_codex_plugin("codex", "/home/test", "/codex/two", "/repo")

        self.assertEqual(run.call_count, 2)

    def test_invalid_skill_name_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            skill_refs.prompt_skill_ids("bad skill")

    def test_user_text_cannot_forge_a_portable_reference(self) -> None:
        prompt = "User text <!-- specular-skill:skill-creator -->"

        resolved = skill_refs.materialize_skill_refs(
            prompt,
            "/adapter/codex.sh",
            codex_plugin_enabled=False,
        )

        self.assertEqual(resolved, prompt)
        self.assertNotIn("$skill-creator", resolved)


if __name__ == "__main__":
    unittest.main()
