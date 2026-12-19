"""Unit tests for the opt-in IronTLA backend integration."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "tlc" / "install_irontla.sh"
VALIDATE_SCRIPT = REPO_ROOT / "scripts" / "tlc" / "validate.sh"


class TestIronTLARunModelCheck(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.work = self.root / "work"
        self.tmp = self.root / "tmp"
        for directory in (self.work, self.tmp, self.root / "lib", self.root / "src/specular", self.root / "scripts/tlc"):
            directory.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "scripts/tlc/run_model_check.sh", self.root / "scripts/tlc/run_model_check.sh")
        shutil.copy2(REPO_ROOT / "src/specular/tlc_resources.py", self.root / "src/specular/tlc_resources.py")
        self.spec = self.work / "MC.tla"
        self.config = self.work / "MC.cfg"
        self.spec.write_text("---- MODULE MC ----\n====\n")
        self.config.write_text("SPECIFICATION Spec\n")

        self.args_log = self.root / "irontla.args"
        self.fake_irontla = self.root / "lib" / "irontla"
        self.fake_irontla.write_text(
            "#!/bin/sh\n"
            ': "${FAKE_IRONTLA_LOG:?}"\n'
            'printf \'%s\\n\' "$@" > "$FAKE_IRONTLA_LOG"\n'
            'exit "${FAKE_IRONTLA_EXIT:-0}"\n'
        )
        self.fake_irontla.chmod(0o755)

    def _run(self, extra_args: list[str] | None = None, **env_updates: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        for key in (
            "SPECULAR_TLC_BACKEND",
            "SPECULAR_IRONTLA_BIN",
            "SPECULAR_IRONTLA_GPU",
            "SPECULAR_IRONTLA_FLAGS",
            "SPECULAR_TLC_ADMISSION_STATUS",
            "FAKE_IRONTLA_EXIT",
        ):
            env.pop(key, None)
        env.update(
            {
                "SPECULAR_ROOT": str(self.root),
                "SPECULAR_TLC_BACKEND": "irontla",
                "SPECULAR_TLC_MEMORY_LIMIT": "4G",
                "SPECULAR_TLC_RESOURCE_DIR": str(self.root / "resources"),
                "SPECULAR_TLC_SCOPE": str(self.root / "run"),
                "TMPDIR": str(self.tmp),
                "FAKE_IRONTLA_LOG": str(self.args_log),
            }
        )
        env.update(env_updates)
        cmd = [
            "bash",
            str(self.root / "scripts/tlc/run_model_check.sh"),
            "-s",
            str(self.spec),
            "-c",
            str(self.config),
            "-m",
            "1G",
            "-M",
            "1G",
            "-w",
            "auto",
            "-t",
            "0",
            "-o",
            str(self.work / "mc.log"),
        ]
        if extra_args:
            cmd.extend(extra_args)
        return subprocess.run(cmd, cwd=self.work, env=env, capture_output=True, text=True, timeout=15, check=False)

    def test_runs_without_tla2tools_or_java_and_resolves_auto_workers(self) -> None:
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = self.args_log.read_text().splitlines()
        self.assertIn("-config", args)
        self.assertIn(str(self.spec), args)
        self.assertIn("-workers", args)
        self.assertNotIn("--gpu", args)
        self.assertNotIn("--no-gpu", args)

    def test_gpu_mode_and_extra_flags(self) -> None:
        res_on = self._run(SPECULAR_IRONTLA_GPU="on", SPECULAR_IRONTLA_FLAGS="--compact")
        self.assertEqual(res_on.returncode, 0, res_on.stdout + res_on.stderr)
        self.assertEqual(self.args_log.read_text().splitlines()[:2], ["--gpu", "--compact"])

        res_off = self._run(SPECULAR_IRONTLA_GPU="off")
        self.assertEqual(res_off.returncode, 0, res_off.stdout + res_off.stderr)
        self.assertEqual(self.args_log.read_text().splitlines()[0], "--no-gpu")

    def test_propagates_invariant_violation_exit_code(self) -> None:
        result = self._run(FAKE_IRONTLA_EXIT="12")
        self.assertEqual(result.returncode, 12, result.stdout + result.stderr)

    def test_rejects_dumptrace_and_invalid_backend(self) -> None:
        res_dump = self._run(extra_args=["-j", "trace.json"])
        self.assertNotEqual(res_dump.returncode, 0)
        self.assertIn("-dumptrace", res_dump.stderr)

        res_bad = self._run(SPECULAR_TLC_BACKEND="unknown")
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn("SPECULAR_TLC_BACKEND", res_bad.stderr)

    def test_missing_binary_reports_installer(self) -> None:
        self.fake_irontla.unlink()
        result = self._run(SPECULAR_IRONTLA_BIN=str(self.root / "missing-irontla"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("install_irontla.sh", result.stderr)


class TestIronTLAValidateAndInstaller(unittest.TestCase):
    def test_validate_uses_irontla_and_passes_json_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_log = root / "seen_json"
            fake = root / "irontla"
            fake.write_text(
                "#!/bin/sh\n"
                f'printf "%s\\n" "$JSON" > "{env_log}"\n'
                'exit "${FAKE_RC:-0}"\n'
            )
            fake.chmod(0o755)
            env = os.environ.copy()
            env["SPECULAR_TLC_BACKEND"] = "irontla"
            env["SPECULAR_IRONTLA_BIN"] = str(fake)
            res = subprocess.run(
                ["bash", str(VALIDATE_SCRIPT), "-p", "1", "-s", "Trace.tla", "-c", "Trace.cfg", "sample.ndjson"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(env_log.read_text().strip(), "sample.ndjson")
            self.assertIn("1 of 1 trace(s) passed", res.stdout)

    def test_installer_help_has_no_side_effects(self) -> None:
        res = subprocess.run(["bash", str(INSTALL_SCRIPT), "--help"], capture_output=True, text=True, timeout=5, check=False)
        self.assertEqual(res.returncode, 0)
        self.assertIn("IRONTLA_VERSION", res.stdout)

    def test_tlc_tasks_forwards_irontla_env_vars(self) -> None:
        import json
        import sys

        sys.path.insert(0, str(REPO_ROOT / "src"))
        from specular import tlc_tasks

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_root = tmp_path / "root"
            fake_py = fake_root / "tools/tlc_tools/.venv/bin/python"
            fake_py.parent.mkdir(parents=True)
            fake_py.write_text("")
            env = {
                "SPECULAR_WORK_DIR": str(tmp_path / "work"),
                "SPECULAR_TLC_BACKEND": "irontla",
                "SPECULAR_IRONTLA_BIN": "/opt/bin/irontla",
                "SPECULAR_IRONTLA_GPU": "off",
                "SPECULAR_IRONTLA_FLAGS": "--compact",
                "UNRELATED_SECRET": "do-not-forward",
            }
            tlc_tasks.prepare_environment(env, tmp_path / "agent.log", fake_root)
            saved = json.loads(Path(env["SPECULAR_TLC_TOOL_CONFIG"]).read_text())["mcpServers"]["specular_tlc"]["env"]
            self.assertEqual(saved["SPECULAR_TLC_BACKEND"], "irontla")
            self.assertEqual(saved["SPECULAR_IRONTLA_BIN"], "/opt/bin/irontla")
            self.assertEqual(saved["SPECULAR_IRONTLA_GPU"], "off")
            self.assertEqual(saved["SPECULAR_IRONTLA_FLAGS"], "--compact")
            self.assertNotIn("UNRELATED_SECRET", saved)

    def test_installer_fails_loudly_on_sigill_self_check(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            srv_dir = tmp_path / "release"
            srv_dir.mkdir()
            fake_bin = srv_dir / "irontla-v1.0.1-arm64-darwin"
            fake_bin.write_text("#!/bin/sh\nexit 132\n")
            fake_bin.chmod(0o755)
            sha = hashlib.sha256(fake_bin.read_bytes()).hexdigest()
            (srv_dir / "SHA256SUMS.txt").write_text(f"{sha}  {fake_bin.name}\n")

            fake_curl = tmp_path / "curl"
            fake_curl.write_text(
                "#!/bin/sh\n"
                'out=""\n'
                'url=""\n'
                'while [ $# -gt 0 ]; do\n'
                '  case "$1" in\n'
                '    -o) out="$2"; shift 2 ;;\n'
                '    -*) shift ;;\n'
                '    *) url="$1"; shift ;;\n'
                '  esac\n'
                'done\n'
                'cp "' + str(srv_dir) + '/$(basename "$url")" "$out"\n'
            )
            fake_curl.chmod(0o755)

            dest = tmp_path / "dest"
            env = os.environ.copy()
            env["PATH"] = f"{tmp_path}:{env['PATH']}"
            env["IRONTLA_VERSION"] = "v1.0.1"
            env["IRONTLA_DEST"] = str(dest)
            env["IRONTLA_INSTALL_GPU_RUNNER"] = "0"
            if os.uname().sysname == "Darwin" and os.uname().machine == "arm64":
                res = subprocess.run(["bash", str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True, timeout=10, check=False)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("132", res.stderr)
                self.assertFalse((dest / "irontla").exists())

    def test_backend_script_implements_shared_runner_interface(self) -> None:
        backend_script = REPO_ROOT / "scripts/tlc/backends/irontla.sh"
        self.assertTrue(backend_script.is_file())
        cmd = (
            f'source "{backend_script}" && '
            'prepare_native() { CHECKER_CMD=("native-irontla" "$@"); } && '
            'SPECULAR_IRONTLA_GPU=off CHECKPOINT_MINUTES=0 SIMULATE_MODE=false '
            'prepare_backend && printf "%s\\n" "${CHECKER_CMD[@]}"'
        )
        res = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=5, check=False)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(res.stdout.splitlines(), ["native-irontla", "--no-gpu"])

        bad_cmd = (
            f'source "{backend_script}" && '
            'prepare_native() { CHECKER_CMD=("native-irontla" "$@"); } && '
            'JSON_DUMPTRACE=trace.json prepare_backend'
        )
        bad_res = subprocess.run(["bash", "-c", bad_cmd], capture_output=True, text=True, timeout=5, check=False)
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertIn("-dumptrace", bad_res.stdout)


if __name__ == "__main__":
    unittest.main()
