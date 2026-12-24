"""Installed state belongs to the user. Checkout behavior must not change."""

from __future__ import annotations

import errno
import io
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from specular import jars, layout

ROOT = Path(__file__).resolve().parents[2]


def test_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert layout.data_root(ROOT) == layout.runtime_root(ROOT) == layout.prepare(ROOT) == ROOT
    bundle = tmp_path / "one/specular_cli/_runtime"
    other = tmp_path / "two/specular_cli/_runtime"
    assert layout.data_root(bundle) == layout.data_root(other) == tmp_path / ".specular"
    assert layout.runtime_root(bundle) != layout.runtime_root(other)
    assert not layout.data_root(bundle).exists()
    for name in ("scripts", "skills", "src"):
        (bundle / name).mkdir(parents=True)
    for tool in ("cfa", "context_control", "inv_checking_tool", "spec_analyzer", "tlc_tools", "trace_debugger"):
        (bundle / "tools" / tool).mkdir(parents=True)
    (bundle / "tools/cfa/pom.xml").touch()
    runtime = layout.prepare(bundle)
    assert layout.prepare(bundle) == runtime
    assert (runtime / "tools/cfa/pom.xml").resolve() == bundle / "tools/cfa/pom.xml"
    (runtime / "tools/cfa/target").mkdir()
    assert not (bundle / "tools/cfa/target").exists()
    (runtime / "skills").unlink()
    (runtime / "skills").write_text("unrelated")
    with pytest.raises(FileExistsError):
        layout.prepare(bundle)
    assert (runtime / "skills").read_text() == "unrelated"


def archive(name: str, payload: bytes = b"ok") -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as jar:
        for entry in jars.CONTENTS[name]:
            jar.writestr(entry, payload)
    return data.getvalue()


class Download(io.BytesIO):
    def geturl(self) -> str:
        return "https://github.com/tlaplus"


def test_read_only_jars_need_no_staging_directory(tmp_path: Path) -> None:
    files = {name: tmp_path / name for name in jars.RELEASES}
    for name, path in files.items():
        path.write_bytes(archive(name))
    with (
        patch("tempfile.TemporaryDirectory", side_effect=OSError(errno.EROFS, "read-only")) as stage,
        patch.object(jars, "smoke") as smoke,
    ):
        jars.install(tmp_path)
        stage.assert_not_called()
        smoke.assert_called_once_with(files)
        files[jars.TLC].write_bytes(b"corrupt")
        with pytest.raises(ValueError, match="write access") as error:
            jars.install(tmp_path)
        assert str(tmp_path) in str(error.value)


def test_verified_download(tmp_path: Path) -> None:
    tlc = tmp_path / jars.TLC
    tlc.write_bytes(archive(jars.TLC))
    with patch("urllib.request.urlopen", side_effect=[Download(b"bad"), Download(archive(jars.COMMUNITY))]) as fetch:
        with pytest.raises(ValueError, match="Invalid JAR"):
            jars.install(tmp_path)
        assert list(tmp_path.iterdir()) == [tlc]
        with patch.object(jars, "smoke") as smoke:
            jars.install(tmp_path)
            tlc.write_bytes(archive(jars.TLC, b"new upstream build"))
            jars.install(tmp_path)
            assert smoke.call_count == 2
        assert fetch.call_count == 2


def test_download_retries_a_network_failure(tmp_path: Path) -> None:
    (tmp_path / jars.TLC).write_bytes(archive(jars.TLC))
    timeout = urllib.error.URLError(TimeoutError("timed out"))
    with (
        patch("urllib.request.urlopen", side_effect=[timeout, timeout, Download(archive(jars.COMMUNITY))]),
        patch("time.sleep"),
        patch.object(jars, "smoke"),
    ):
        jars.install(tmp_path)
    assert jars.valid(tmp_path / jars.COMMUNITY)
    (tmp_path / jars.COMMUNITY).unlink()
    with (
        patch("urllib.request.urlopen", side_effect=timeout) as fetch,
        patch("time.sleep"),
        pytest.raises(ValueError, match="network connection"),
    ):
        jars.install(tmp_path)
    assert fetch.call_count == 3


def test_reject_incompatible_pair_without_replacing_original(tmp_path: Path) -> None:
    for name in jars.RELEASES:
        (tmp_path / name).write_bytes(archive(name))
    tlc = tmp_path / jars.TLC
    before = tlc.read_bytes()
    with (
        patch("urllib.request.urlopen", return_value=Download(archive(jars.TLC, b"bad build"))),
        patch.object(jars, "smoke", side_effect=ValueError("TLC failed")),
        pytest.raises(ValueError, match="TLC failed"),
    ):
        jars.install(tmp_path, refresh={jars.TLC})
    assert tlc.read_bytes() == before


def test_custom_home_and_stable_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "工具 storage"
    monkeypatch.setenv("SPECULAR_HOME", str(home))
    bundle = tmp_path / "specular_cli/_runtime"
    target = layout.runtime_root(bundle)
    assert target.parent == home / "runtime"
    assert len(target.name) == 16
    with patch("specular.cli.VERSION", "9.9.9"):
        assert layout.runtime_root(bundle) == target
    assert layout.runtime_root(ROOT) == layout.data_root(ROOT) == ROOT
    for bad in ("", "relative"):
        monkeypatch.setenv("SPECULAR_HOME", bad)
        with pytest.raises(SystemExit, match="absolute"):
            layout.runtime_root(bundle)
        assert layout.runtime_root(ROOT) == ROOT
