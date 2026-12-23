"""Contract tests for durable unfinished-conversation ownership."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from specular import resumelib


@dataclass(frozen=True)
class TurnFiles:
    cwd: Path
    resume_state: Path
    prompt_file: Path
    log_file: Path


def _enable_resume(
    run_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    invocation: str = "invocation-1",
) -> None:
    resumelib.initialize_run(run_dir)
    resumelib.save_configuration(run_dir, {"agent": "codex"})
    monkeypatch.setenv("SPECULAR_RUN_DIR", str(run_dir))
    monkeypatch.setenv(resumelib.INVOCATION_ENV, invocation)
    monkeypatch.delenv(resumelib.MANUAL_ENV, raising=False)
    monkeypatch.delenv(resumelib.FRESH_ENV, raising=False)


def _turn_files(run_dir: Path) -> TurnFiles:
    work_dir = run_dir / "target" / ".specular-output"
    work_dir.mkdir(parents=True)
    return TurnFiles(
        cwd=run_dir / "source",
        resume_state=work_dir / "phase.resume.json",
        prompt_file=work_dir / "phase.prompt.md",
        log_file=work_dir / "phase.log",
    )


def _prepare(
    files: TurnFiles,
    *,
    logical: tuple[str, ...] = ("phase", "validation", "target"),
    phase: str = "validation",
    model: str | None = "model-a",
    codex_profile: str | None = None,
    preview: resumelib.ResumeClaim | None = None,
) -> resumelib.ResumeClaim:
    return resumelib.prepare_turn(
        logical,
        phase=phase,
        target="target",
        kind="phase",
        adapter=Path("/adapters/codex.py"),
        model=model,
        effort="high",
        claude_alias="claude",
        cwd=files.cwd,
        resume_state=files.resume_state,
        prompt_file=files.prompt_file,
        log_file=files.log_file,
        codex_profile=codex_profile,
        preview=preview,
    )


def _start_manual_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(resumelib.INVOCATION_ENV, "invocation-2")
    monkeypatch.setenv(resumelib.MANUAL_ENV, "1")


def test_preview_neither_claims_nor_overwrites_a_changed_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    logical = ("phase", "validation", "target")
    preview = resumelib.preview_turn(logical, files.resume_state)
    assert resumelib.active_entries() == []
    assert _prepare(files, preview=preview) == preview
    files.resume_state.write_text("native session")
    retry = resumelib.preview_turn(logical, files.resume_state)
    assert retry.resumable and retry.attempt == 2
    resumelib.update_turn(logical, policy_attempt=1)
    before = resumelib.active_entries()
    with pytest.raises(resumelib.ResumeError, match="conversation changed"):
        _prepare(files, preview=retry)
    assert resumelib.active_entries() == before
    resumelib.complete_turn(logical)
    with pytest.raises(resumelib.ResumeError, match="conversation changed"):
        _prepare(files, preview=retry)
    assert files.resume_state.read_text() == "native session"


def test_blocked_launch_is_not_a_session_or_a_reason_to_ignore_missing_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    resumelib.record_blocked_launch("validation", "other", files.prompt_file, files.cwd)
    assert not resumelib.can_resume_conversations(tmp_path)
    _prepare(files)
    assert len(resumelib.blocked_launches(tmp_path)) == 1
    _start_manual_resume(monkeypatch)
    with pytest.raises(resumelib.ResumeError, match="native session state is unavailable"):
        _prepare(files)
    resumelib.initialize_run(tmp_path, reset=True)
    assert resumelib.blocked_launches(tmp_path) == []


def test_launch_directory_fails_closed(tmp_path: Path) -> None:
    for entries in ([{"cwd": ""}], [{"cwd": "relative"}], [{"cwd": "/a"}, {"cwd": "/b"}]):
        with pytest.raises(resumelib.ResumeError, match="fresh-context"):
            resumelib.launch_directory(entries)
    path = tmp_path / "project"
    with pytest.raises(resumelib.ResumeError, match="unavailable"):
        resumelib.launch_directory([{"cwd": str(path)}])
    path.symlink_to(tmp_path)
    with pytest.raises(resumelib.ResumeError, match="not safe"):
        resumelib.launch_directory([{"cwd": str(path)}])


def test_fresh_turn_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    assert not resumelib.can_resume_conversations(tmp_path)

    claim = _prepare(files)

    assert claim == resumelib.ResumeClaim(attempt=1, manual=False, resumable=False)
    entries = resumelib.active_entries()
    assert len(entries) == 1
    assert entries[0]["logical"] == ["phase", "validation", "target"]
    assert entries[0]["owner"] == "invocation-1"


def test_same_invocation_automatically_claims_native_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files)
    files.resume_state.write_text('{"session_id": "session-1"}\n')

    claim = _prepare(files)

    assert claim == resumelib.ResumeClaim(attempt=2, manual=False, resumable=True)


def test_new_invocation_manually_claims_exact_native_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files)
    files.resume_state.write_text('{"session_id": "session-1"}\n')
    assert resumelib.can_resume_conversations(tmp_path)
    _start_manual_resume(monkeypatch)

    claim = _prepare(files)

    assert claim == resumelib.ResumeClaim(attempt=2, manual=True, resumable=True)
    assert resumelib.active_entries()[0]["owner"] == "invocation-2"


def test_manual_claim_restores_retry_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    logical = ("phase", "validation", "target")
    _prepare(files, logical=logical)
    resumelib.update_turn(
        logical,
        rate_limit_attempt=3,
        policy_attempt=2,
        transient_attempt=1,
        invocation_attempt=6,
        retry_reason="rate_limit",
    )
    files.resume_state.write_text('{"session_id": "session-1"}\n')
    _start_manual_resume(monkeypatch)

    claim = _prepare(files, logical=logical)

    assert claim.rate_limit_attempt == 3
    assert claim.policy_attempt == 2
    assert claim.transient_attempt == 1
    assert claim.invocation_attempt == 6
    assert claim.retry_reason == "rate_limit"


def test_manual_claim_restores_policy_ladder_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    logical = ("phase", "validation", "target")
    _prepare(files, logical=logical)
    resumelib.update_turn(
        logical,
        policy_attempt=19,
        retry_reason="policy",
        policy_conversation=2,
        policy_continuations=3,
        policy_compactions=0,
        policy_stalled=1,
        policy_fresh_pending=False,
    )
    files.resume_state.write_text('{"session_id": "session-2"}\n')
    _start_manual_resume(monkeypatch)

    claim = _prepare(files, logical=logical)

    assert (claim.policy_conversation, claim.policy_continuations, claim.policy_compactions) == (2, 3, 0)
    assert claim.policy_stalled == 1
    assert claim.policy_fresh_pending is False


def test_records_without_policy_ladder_fields_claim_the_original_conversation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files)
    entry_path = Path(resumelib.active_entries()[0]["_path"])
    entry = json.loads(entry_path.read_text())
    assert not any(key.startswith("policy_") and key != "policy_attempt" for key in entry)
    files.resume_state.write_text('{"session_id": "session-1"}\n')
    _start_manual_resume(monkeypatch)

    claim = _prepare(files)

    assert claim.policy_conversation == 0
    assert claim.policy_fresh_pending is False


def test_manual_resume_accepts_a_fresh_recovery_conversation_without_a_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    logical = ("phase", "validation", "target")
    _prepare(files, logical=logical)
    # Policy recovery removed the old session; the run stopped before the new
    # conversation recorded its own.
    resumelib.update_turn(logical, policy_attempt=8, policy_conversation=1, policy_fresh_pending=True)
    assert not files.resume_state.exists()
    assert resumelib.can_resume_conversations(tmp_path)
    _start_manual_resume(monkeypatch)

    claim = _prepare(files, logical=logical)

    assert claim.manual is True
    assert claim.resumable is False
    assert claim.policy_fresh_pending is True


def test_manual_resume_without_a_pending_fresh_conversation_still_needs_its_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    logical = ("phase", "validation", "target")
    _prepare(files, logical=logical)
    resumelib.update_turn(logical, policy_attempt=8, policy_conversation=1, policy_fresh_pending=False)
    _start_manual_resume(monkeypatch)

    with pytest.raises(resumelib.ResumeError, match="native session state is unavailable"):
        _prepare(files, logical=logical)


@pytest.mark.parametrize(
    ("field", "value"),
    [("policy_conversation", -1), ("policy_stalled", True), ("policy_fresh_pending", "yes")],
)
def test_invalid_policy_ladder_cursor_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: object,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    logical = ("phase", "validation", "target")
    _prepare(files, logical=logical)

    with pytest.raises(resumelib.ResumeError, match=field):
        resumelib.update_turn(logical, **{field: value})


def test_completed_turn_is_not_resumed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logical = ("phase", "validation", "target")
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files, logical=logical)
    files.resume_state.write_text('{"session_id": "completed-session"}\n')
    resumelib.complete_turn(logical)
    _start_manual_resume(monkeypatch)

    claim = _prepare(files, logical=logical)

    assert claim == resumelib.ResumeClaim(attempt=1, manual=False, resumable=False)
    assert not files.resume_state.exists()
    assert resumelib.active_entries()[0]["owner"] == "invocation-2"


def test_new_turn_clears_stale_native_state_before_publishing_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    files.resume_state.write_text("OLD-COMPLETED-SESSION")

    _prepare(files)

    assert not files.resume_state.exists()
    assert len(resumelib.active_entries()) == 1


def test_new_turn_does_not_publish_checkpoint_when_stale_state_cannot_be_cleared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    files.resume_state.mkdir()

    with pytest.raises(resumelib.ResumeError, match="cannot clear stale native session state"):
        _prepare(files)

    assert resumelib.active_entries() == []


def test_crash_after_native_state_cleanup_leaves_no_misbound_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    files.resume_state.write_text("OLD-COMPLETED-SESSION")
    original_write = resumelib._atomic_write

    def crash_before_active(path: Path, data: dict[str, object]) -> None:
        if path.parent == resumelib.active_dir(tmp_path):
            raise OSError("injected checkpoint publication crash")
        original_write(path, data)

    monkeypatch.setattr(resumelib, "_atomic_write", crash_before_active)

    with pytest.raises(OSError, match="injected checkpoint publication crash"):
        _prepare(files)

    assert not files.resume_state.exists()
    assert resumelib.active_entries() == []


@pytest.mark.parametrize("state_kind", ["missing", "directory", "symlink"])
def test_manual_resume_fails_closed_for_unusable_native_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state_kind: str,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    if state_kind == "missing":
        files.resume_state.write_text("OLD-COMPLETED-SESSION")
    _prepare(files)
    if state_kind == "directory":
        files.resume_state.mkdir()
    elif state_kind == "symlink":
        other = files.resume_state.with_suffix(".other")
        other.write_text("not this turn's session")
        files.resume_state.symlink_to(other)
    else:
        assert not files.resume_state.exists()
    assert not resumelib.can_resume_conversations(tmp_path)
    _start_manual_resume(monkeypatch)

    with pytest.raises(resumelib.ResumeError, match="native session state|unsafe native session state"):
        _prepare(files)

    assert resumelib.active_entries()[0]["owner"] == "invocation-1"


def test_manual_resume_fails_closed_for_binding_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files)
    files.resume_state.write_text('{"session_id": "session-1"}\n')
    _start_manual_resume(monkeypatch)

    with pytest.raises(resumelib.ResumeError, match=r"recorded model='model-a'.*current value is 'model-b'"):
        _prepare(files, model="model-b")

    assert resumelib.active_entries()[0]["owner"] == "invocation-1"


@pytest.mark.parametrize(("recorded", "current"), [(None, "glm"), ("glm", None), ("glm", "other")])
def test_manual_resume_fails_closed_for_codex_profile_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: str | None,
    current: str | None,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files, codex_profile=recorded)
    entry = resumelib.active_entries()[0]
    assert entry.get("codex_profile") == recorded
    assert ("codex_profile" in entry) is (recorded is not None)
    files.resume_state.write_text('{"session_id": "session-1"}\n')
    _start_manual_resume(monkeypatch)

    with pytest.raises(resumelib.ResumeError, match=r"recorded codex_profile=.*--fresh-context"):
        _prepare(files, codex_profile=current)

    assert resumelib.active_entries()[0]["owner"] == "invocation-1"


def test_manual_resume_keeps_matching_codex_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files, codex_profile="glm")
    files.resume_state.write_text('{"session_id": "session-1"}\n')
    _start_manual_resume(monkeypatch)

    claim = _prepare(files, codex_profile="glm")

    assert claim.manual
    assert resumelib.active_entries()[0]["codex_profile"] == "glm"


@pytest.mark.parametrize("mutation", ["update", "complete", "mark_completed"])
def test_previous_owner_cannot_mutate_claimed_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    logical = ("phase", "validation", "target")
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files, logical=logical)
    files.resume_state.write_text('{"session_id": "session-1"}\n')
    _start_manual_resume(monkeypatch)
    _prepare(files, logical=logical)
    claimed = resumelib.active_entries()[0]

    monkeypatch.setenv(resumelib.INVOCATION_ENV, "invocation-1")
    with pytest.raises(resumelib.ResumeError, match="checkpoint ownership changed"):
        if mutation == "update":
            resumelib.update_turn(logical, invocation_attempt=9)
        elif mutation == "complete":
            resumelib.complete_turn(logical)
        else:
            resumelib.mark_completed(logical)

    assert resumelib.active_entries()[0] == claimed
    assert resumelib.completed_entries() == []


def test_previous_owner_cannot_clear_new_completed_checkpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logical = ("phase", "validation", "target")
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files, logical=logical)
    files.resume_state.write_text('{"session_id": "session-1"}\n')
    _start_manual_resume(monkeypatch)
    _prepare(files, logical=logical)
    resumelib.mark_completed(logical)
    completed = resumelib.completed_entries()[0]

    monkeypatch.setenv(resumelib.INVOCATION_ENV, "invocation-1")
    monkeypatch.delenv(resumelib.MANUAL_ENV, raising=False)
    with pytest.raises(resumelib.ResumeError, match="checkpoint ownership changed"):
        resumelib.clear_completed()

    assert resumelib.completed_entries()[0] == completed


def test_manual_resume_reconciles_completed_write_before_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logical = ("phase", "validation", "target")
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files, logical=logical)
    active_path = next(resumelib.active_dir(tmp_path).glob("*.json"))
    entry = json.loads(active_path.read_text())
    entry["updated_ns"] += 1
    done_path = resumelib.completed_dir(tmp_path) / active_path.name
    resumelib._atomic_write(done_path, entry)
    _start_manual_resume(monkeypatch)

    resumelib.reconcile_completed(logical)

    assert resumelib.active_entries() == []
    assert resumelib.completed_logicals() == {logical}


def test_manual_resume_rejects_mismatched_completed_crash_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logical = ("phase", "validation", "target")
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files, logical=logical)
    active_path = next(resumelib.active_dir(tmp_path).glob("*.json"))
    entry = json.loads(active_path.read_text())
    entry["attempt"] += 1
    entry["updated_ns"] += 1
    resumelib._atomic_write(resumelib.completed_dir(tmp_path) / active_path.name, entry)
    _start_manual_resume(monkeypatch)

    with pytest.raises(resumelib.ResumeError, match="does not match active conversation"):
        resumelib.reconcile_completed(logical)

    assert len(resumelib.active_entries()) == 1


def test_manual_resume_preserves_phase_and_turn_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files)
    _start_manual_resume(monkeypatch)

    resumelib.ensure_phase("validation")
    with pytest.raises(resumelib.ResumeError, match="unfinished conversation.*validation"):
        resumelib.ensure_phase("model-checking")
    with pytest.raises(resumelib.ResumeError, match="native session state path already belongs"):
        _prepare(files, logical=("phase", "validation", "other-target"))


@pytest.mark.parametrize("linked_component", ["root", "active", "completed"])
def test_fresh_reset_rejects_resume_directory_symlinks_without_deleting_outside(
    tmp_path: Path,
    linked_component: str,
) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.json"
    victim.write_text('{"keep": true}\n')

    if linked_component == "root":
        resumelib.resume_dir(run_dir).symlink_to(outside, target_is_directory=True)
    else:
        resumelib.resume_dir(run_dir).mkdir()
        linked_dir = resumelib.active_dir(run_dir) if linked_component == "active" else resumelib.completed_dir(run_dir)
        linked_dir.symlink_to(outside, target_is_directory=True)

    with pytest.raises(resumelib.ResumeError, match="not a real directory"):
        resumelib.initialize_run(run_dir, reset=True)

    assert victim.read_text() == '{"keep": true}\n'


def test_corrupt_active_record_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files)
    record = next(resumelib.active_dir(tmp_path).glob("*.json"))
    data = json.loads(record.read_text())
    data["attempt"] = "two"
    record.write_text(json.dumps(data))

    with pytest.raises(resumelib.ResumeError, match="invalid active conversation attempt"):
        resumelib.active_entries()


@pytest.mark.parametrize("record_state", ["active", "completed"])
def test_record_with_noncanonical_filename_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_state: str,
) -> None:
    logical = ("phase", "validation", "target")
    _enable_resume(tmp_path, monkeypatch)
    files = _turn_files(tmp_path)
    _prepare(files, logical=logical)
    if record_state == "completed":
        resumelib.mark_completed(logical)
        directory = resumelib.completed_dir(tmp_path)
    else:
        directory = resumelib.active_dir(tmp_path)
    record = next(directory.glob("*.json"))
    record.rename(directory / "wrong.json")

    reader = resumelib.completed_entries if record_state == "completed" else resumelib.active_entries
    with pytest.raises(resumelib.ResumeError, match="invalid .* filename"):
        reader()
