"""Which files of earlier checks are removed from a CI directory."""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from specular import ci_cleanup
from specular.ci_store import CIStore

LARGE = "x" * (ci_cleanup.LARGEST_KEPT + 1)
BINARY = "\0" * 1_000_000
MODEL = "runs/first/ci-published/1"
LEFTOVERS = "workflow/bugs-05/work/states/1.st"


def write(root: Path, **files: str) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def add_run(store: CIStore, name: str, previous: str | None, complete: bool) -> Path:
    run = store.root / "runs" / name
    inputs = {"target": "demo|owner/demo|Go", "source": f"runs/{name}/ci-source", "previous": previous}
    files = {
        "ci-input.json": json.dumps(inputs),
        "ci-result.json": json.dumps({"complete": complete}),
        "ci-source/lease.go": "package lease",
        "demo/source/lease.go": "package lease",
        "demo/baseline.git/HEAD": "ref",
        "demo/.specular-output/ci-report.md": "report",
        "case/old-source/lease.go": "package lease",
        "workflow/run.json": "{}",
        "workflow/05-bugs.log": LARGE,
        "workflow/bugs-05/report.md": "BUGS",
        "workflow/bugs-05/new-source/lease.go": "package lease",
        "workflow/bugs-05/spec/base.tla": LARGE,
        "workflow/bugs-05/work/lease_test.go": "package lease // finds the bug",
        LEFTOVERS: BINARY,
        "workflow/bugs-05/work/tlc.log": LARGE,
    }
    write(run, **files)
    return run


@pytest.fixture
def store(tmp_path: Path) -> Iterator[CIStore]:
    store = CIStore(tmp_path / "ci")
    store.acquire()
    add_run(store, "first", None, True)
    write(store.root / MODEL, **{"state.json": json.dumps({"source": "runs/first/ci-source"}), "model/base.tla": "M"})
    store.advance(MODEL)
    yield store
    store.close()


def files(run: Path) -> set[str]:
    return {path.relative_to(run).as_posix() for path in run.rglob("*") if not path.is_dir()}


KEPT = {
    "ci-input.json",
    "ci-result.json",
    "demo/.specular-output/ci-report.md",
    "workflow/run.json",
    "workflow/05-bugs.log",
    "workflow/bugs-05/report.md",
    "workflow/bugs-05/spec/base.tla",
    "workflow/bugs-05/work/lease_test.go",
    "workflow/bugs-05/work/tlc.log.gz",
}
SOURCES = {"ci-source/lease.go", "demo/source/lease.go", "demo/baseline.git/HEAD"}


def test_a_finished_check_keeps_its_results_and_source(store: CIStore) -> None:
    run = add_run(store, "pr", MODEL, True)
    assert ci_cleanup.clean(store)[0].startswith("Removed ")
    assert files(run) == KEPT | SOURCES
    assert not (run / "workflow/bugs-05/new-source").exists()
    assert ci_cleanup.clean(store) == []


def test_a_finished_step_of_a_running_check_keeps_its_source(tmp_path: Path) -> None:
    source, step = tmp_path / "inputs", tmp_path / "model"
    for root in (source / "new-source", step / "new-source"):
        write(root, **{"lease.go": "package lease", "data.bin": BINARY, "data.txt": LARGE})
    write(
        step,
        **{
            "report.md": LARGE,
            "work/notes.md": f"# {LARGE}",
            "work/target/lib.a": "\0" + LARGE,
            "work/tlc.log": f"TLC {LARGE}",
        },
    )
    write(step, **{"work/deps.tar.gz": "\0gz" + LARGE, "work/small.bin": "\0"})
    (step / "work/earlier.log.gz").write_bytes(b"\0" * (ci_cleanup.LARGEST_KEPT + 1))
    for freed in (True, False):
        assert (ci_cleanup.clean_step(step, source, keep_copies=True) > 0) is freed
        assert files(step) == {
            "new-source/lease.go",
            "new-source/data.bin",
            "new-source/data.txt",
            "report.md",
            "work/earlier.log.gz",
            "work/notes.md",
            "work/small.bin",
            "work/tlc.log.gz",
        }
    assert gzip.decompress((step / "work/tlc.log.gz").read_bytes()).decode() == f"TLC {LARGE}"


def test_a_check_that_can_be_resumed_is_not_touched(store: CIStore) -> None:
    run = add_run(store, "stopped", MODEL, False)
    before = files(run)
    ci_cleanup.clean(store)
    assert files(run) == before
    (run / "ci-result.json").unlink()
    ci_cleanup.clean(store)
    assert files(run) == before - {"ci-result.json"}


@pytest.mark.parametrize("complete", [True, False])
def test_only_results_stay_when_the_model_moved_on(store: CIStore, complete: bool) -> None:
    run = add_run(store, "old", "runs/earlier/ci-published/0", complete)
    ci_cleanup.clean(store)
    assert files(run) == KEPT


def test_the_sources_of_the_current_model_and_the_one_before_stay(store: CIStore) -> None:
    # After a merge, the model is a copy in inheritances/ whose source is still in the run of the PR check.
    first, pr = store.root / "runs/first", add_run(store, "pr", MODEL, True)
    merged = "inheritances/2/ci-published/3"
    write(store.root / merged, **{"state.json": json.dumps({"source": "runs/pr/ci-source", "previous": MODEL})})
    store.advance(merged)
    ci_cleanup.clean(store)
    assert files(first) >= SOURCES and files(pr) >= SOURCES
    push = add_run(store, "push", merged, True)
    latest = "runs/push/ci-published/4"
    write(store.root / latest, **{"state.json": json.dumps({"source": "runs/push/ci-source", "previous": merged})})
    store.advance(latest)
    ci_cleanup.clean(store)
    assert files(pr) >= SOURCES and files(push) >= SOURCES
    assert not files(first) & SOURCES
    assert (store.root / MODEL / "model/base.tla").exists()


def test_links_are_not_followed(store: CIStore, tmp_path: Path) -> None:
    write(tmp_path / "outside", **{"large": LARGE, "lease.go": "package lease"})
    run = add_run(store, "old", "runs/earlier/ci-published/0", True)
    for link in ("case/link", "workflow/link", "workflow/bugs-05/link", "workflow/bugs-05/work/link", "ci-source/link"):
        (run / link).symlink_to(tmp_path / "outside", target_is_directory=True)
    ci_cleanup.clean(store)
    assert files(tmp_path / "outside") == {"large", "lease.go"}
    assert not (run / "case").exists() and not (run / "ci-source").exists()


def test_read_only_directories_are_removed(store: CIStore) -> None:
    run = add_run(store, "pr", MODEL, True)
    write(run, **{"workflow/bugs-05/work/mod/cache/lib.a": BINARY})
    for folder in ("work/mod/cache", "work/mod"):
        (run / "workflow/bugs-05" / folder).chmod(0o500)
    ci_cleanup.clean(store)
    assert not (run / "workflow/bugs-05/work/mod").exists()


def test_a_run_that_cannot_be_cleaned_does_not_stop_the_others(store: CIStore) -> None:
    broken, good = add_run(store, "a", MODEL, True), add_run(store, "b", MODEL, True)
    (broken / "ci-input.json").write_text("{")
    messages = ci_cleanup.clean(store)
    assert messages[0].startswith("Could not remove old files of CI run a: ")
    assert (broken / LEFTOVERS).exists() and not (good / LEFTOVERS).exists()


def test_nothing_is_removed_before_there_is_a_model(tmp_path: Path) -> None:
    store = CIStore(tmp_path / "ci")
    store.acquire()
    run = add_run(store, "first", None, False)
    assert ci_cleanup.clean(store) == []
    assert (run / LEFTOVERS).exists()
    store.close()


def test_only_states_and_large_files_in_work_go_when_a_full_disk_stops_a_step(tmp_path: Path) -> None:
    binary = b"\0" * (ci_cleanup.LARGEST_KEPT + 1)
    step = tmp_path / "checking-03"
    kept = ("tools/tla2tools.jar", ".runs/001/events", "work/tests/lease_test.go")
    names = (*kept, "work/states/1.st", ".runs/001/states/1.st")
    for name in names:
        (step / name).parent.mkdir(parents=True, exist_ok=True)
        (step / name).write_bytes(b"package lease" if name.endswith(".go") else binary)
    (tmp_path / "inputs").mkdir()
    (tmp_path / "run.json").write_text(json.dumps({"step": {"workspace": step.name}}))
    ci_cleanup.clean_stopped_step(tmp_path)
    assert [name for name in names if (step / name).exists()] == list(kept)
    (tmp_path / "run.json").write_text("{}")
    ci_cleanup.clean_stopped_step(tmp_path)
