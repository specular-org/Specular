"""GitHub event adapter for the existing incremental CI workflow."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import html
import json
import os
import re
import secrets
import shutil
import stat
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Literal

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from specular import (
    ci_config,
    ci_cost_limits,
    ci_init,
    ci_request,
    ci_verdict,
    pr_comment,
    rename_check,
    resumelib,
    runtime,
    summary_view,
    update_workflow,
)
from specular.adapters.utils.run_lock import CI_EVENT_LOCK_FD_ENV
from specular.adapters.utils.switches import exit_on_invalid as exit_on_invalid_switches
from specular.ci_identity import check_key
from specular.ci_inheritance import (
    candidate_for,
    inherit,
    matches_source,
    result_key,
    reviewed_verdict,
)
from specular.ci_store import CIError, CIStore, git, read_json, write_json
from specular.ci_workflow import INTERRUPTED_EXIT_CODES, CIPipeline, can_resume, failure_result, resume_command
from specular.pipelinelib import DISK_FULL_RC, MINIMUM_FREE_BYTES, Pipeline, _valid_run_id, disk_is_full
from specular.resource_summary import format_brief_usage


def _export_evidence_links(destination: Path, included: set[str]) -> None:
    """Refer to evidence kept on the runner without expanding the artifact allowlist."""

    def exported(match: re.Match[str]) -> str:
        label, target = match.groups()
        relative = target.strip("<>").partition("#")[0]
        if not relative or relative in included or re.match(r"^(?:[a-zA-Z][\w+.-]*:|//)", relative):
            return match[0]
        if re.fullmatch(r"evidence \d+", label):
            label = f"<code>{html.escape(relative)}</code>"
        return f"{label} (on runner)"

    links = re.compile(r"\[((?:\\.|[^\]\\])*)\]\((<[^>]+>|[^)\s]+)\)")
    for filename in ("ci-report.md", "confirmed-bugs.md", "summary.md", "index.md"):
        path = destination / filename
        if filename in included:
            original = path.read_text(errors="replace")
            content = summary_view.map_prose(original, lambda line: links.sub(exported, line))
            if content != original:
                path.write_text(content)


def sha(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is None:
        raise CIError("event does not identify an exact Git commit")
    return value


def mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class Event:
    repository: str
    branch: str
    kind: str
    target: str
    pr_number: int | None = None
    draft: bool = False
    head_ref: str | None = None
    requested_by: str | None = None
    action: str | None = None
    # Someone re-ran the job of this PR event in Actions.
    rerun: bool = False
    # The PR that a push merged, as `specular ci --find-merged-pr` found it.
    merged_pr: int | None = None

    @classmethod
    def parse(cls, name: str, payload: dict[str, Any], environment: dict[str, str]) -> Event | None:
        repository = mapping(payload.get("repository")).get("full_name")
        if not isinstance(repository, str) or repository != environment.get("GITHUB_REPOSITORY"):
            raise CIError("event repository does not match GITHUB_REPOSITORY")
        if name in {"pull_request", "pull_request_target"}:
            pr = mapping(payload.get("pull_request"))
            head = mapping(pr.get("head"))
            if mapping(head.get("repo")).get("full_name") != repository:
                return None  # Never acquire a runner-side CI lease for an external fork.
            if payload.get("action") not in {"opened", "reopened", "synchronize", "ready_for_review"}:
                return None
            branch = mapping(pr.get("base")).get("ref")
            if not isinstance(branch, str):
                raise CIError("PR event has no target branch")
            number = payload.get("number")
            if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
                raise CIError("invalid PR number")
            head_ref = head.get("ref")
            return cls(
                repository,
                branch,
                "pr",
                sha(head.get("sha")),
                pr_number=number,
                draft=pr.get("draft") is True,
                head_ref=head_ref if isinstance(head_ref, str) else None,
                action=payload["action"],
                rerun=environment.get("GITHUB_RUN_ATTEMPT", "1") != "1",
            )
        if name == "merge_group":
            group = mapping(payload.get("merge_group"))
            ref = group.get("base_ref", "")
            if (
                payload.get("action") != "checks_requested"
                or not isinstance(ref, str)
                or not ref.startswith("refs/heads/")
            ):
                raise CIError("unsupported merge-group event")
            return cls(repository, ref[len("refs/heads/") :], "candidate", sha(group.get("head_sha")))
        if name not in {"push", "schedule", "workflow_dispatch"}:
            raise CIError(f"unsupported CI event: {name}")
        ref = payload.get("ref") if name == "push" else environment.get("GITHUB_REF")
        if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
            raise CIError("CI events must select a branch, not a tag or an arbitrary ref")
        if name == "push" and payload.get("deleted"):
            return None
        target = sha(payload.get("after") if name == "push" else environment.get("GITHUB_SHA"))
        return cls(repository, ref[len("refs/heads/") :], name, target)

    @classmethod
    def requested(
        cls,
        payload: dict[str, Any],
        environment: dict[str, str],
        requested_head: str,
        requested_branch: str,
        requested_by: str,
    ) -> Event:
        """A PR check that `specular ci --authorize` accepted; the comment event has no head or target branch."""
        repository = mapping(payload.get("repository")).get("full_name")
        if not isinstance(repository, str) or repository != environment.get("GITHUB_REPOSITORY"):
            raise CIError("event repository does not match GITHUB_REPOSITORY")
        number = mapping(payload.get("issue")).get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise CIError("invalid PR number")
        return cls(repository, requested_branch, "pr", sha(requested_head), pr_number=number, requested_by=requested_by)


@dataclass(frozen=True)
class PRCheck:
    number: int
    base: str
    head: str
    tree: str


@dataclass
class CommitStatus:
    """A commit status for the workflow's status job, which writes every status but the pending one."""

    sha: str
    state: Literal["pending", "error", "failure", "success"]
    description: str
    # A failure that also goes to the PR's current head, if a push made it while the check ran.
    fails_later_head: bool = False
    base: str | None = None
    # Captured under the CI lock. GitHub may publish these results out of order.
    result_time: int = field(default_factory=time.time_ns)


class GitHubCI:
    def __init__(self, ci_dir: Path, artifact: Path, reports: Path, options: list[str]) -> None:
        self.store = CIStore(ci_dir.resolve())
        self.artifact = artifact.resolve()
        self.reports = reports.resolve()
        self.options = options
        # The update workflow keeps a bug history: its own verdicts, and PR checks recorded apart from the branch.
        self.use_update_workflow = "--workflow" in options
        self.cost_limits: dict[str, float] = {}
        self.directory = self.store.root / ".github-ci"
        self.source = self.directory / "source"
        self.fd: int | None = None
        self.rows: list[dict[str, Any]] = []
        self.manual = False
        self.configuration_file_missing = False
        # How to continue an unfinished PR check, or to start it over.
        self.retry_hint: str | None = None
        # Manual mode reports a PR's result as a commit status on its head, written by another job.
        self.commit_status: CommitStatus | None = None
        # What a PR check covers: the target branch, its tip, and the commit of its model.
        self.covered: dict[str, str] | None = None

    def validate_reports(self) -> None:
        if self.reports == self.reports.parent or self.reports.exists():
            raise CIError("--reports-dir must name a new report directory")
        for root in (self.store.root, self.artifact):
            if self.reports.is_relative_to(root) or root.is_relative_to(self.reports):
                raise CIError("report exports must be outside CI storage and source checkouts")

    @contextlib.contextmanager
    def serialized(self) -> Iterator[None]:
        # Jobs queue on the dedicated runner. This lease also protects shared
        # storage when more than one runner is configured, without canceling jobs.
        self.store.current()
        ci_init._directory(self.store.root, ".github-ci")
        fd = os.open(self.directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise CIError("automation lease is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.fd = fd
            os.environ[CI_EVENT_LOCK_FD_ENV] = str(fd)
            self.store.acquire()
            yield
        finally:
            self.store.close()
            self.fd = None
            os.environ.pop(CI_EVENT_LOCK_FD_ENV, None)
            os.close(fd)

    def _bind_branch(self, event: Event, *, create: bool) -> None:
        state_path = self.store.path(".github-ci/branch.json")
        identity = {"repository": event.repository, "branch": event.branch}
        if state_path.exists():
            if read_json(state_path) != identity:
                raise CIError("this CI directory tracks another repository/branch; configure a separate directory")
        elif create:
            write_json(state_path, identity)
        else:
            raise CIError("this CI directory has no GitHub check history to resume")

    def prepare(self, event: Event) -> None:
        git(self.artifact, "check-ref-format", f"refs/heads/{event.branch}")
        self._bind_branch(event, create=True)
        if not self.source.exists():
            git(
                self.directory,
                "clone",
                "--quiet",
                "--no-local",
                "--template=",
                str(self.artifact),
                str(self.source),
            )
        elif self.source.is_symlink():
            raise CIError("managed source must not be a symlink")
        if git(self.source, "status", "--porcelain"):
            raise CIError("managed CI checkout was modified outside the workflow")
        git(self.source, "fetch", "--quiet", str(self.artifact), event.target)
        self._fetch_branches()
        git(self.source, "checkout", "--quiet", "--detach", event.target)
        ci_init._directory(self.store.root, ".github-ci/attempts")
        ci_init._directory(self.store.root, ".github-ci/prs")
        ci_init._directory(self.store.root, ".github-ci/requested")
        ci_init._directory(self.store.root, ".github-ci/comments")

    def _fetch_branches(self) -> None:
        git(
            self.source,
            "fetch",
            "--quiet",
            str(self.artifact),
            "+refs/heads/*:refs/remotes/input/heads/*",
            "+refs/remotes/origin/*:refs/remotes/input/origin/*",
        )

    @contextlib.contextmanager
    def prepared(self, event: Event) -> Iterator[None]:
        with self.serialized():
            self.prepare(event)
            try:
                yield
            finally:
                # A PR candidate must not become the default source checkout
                # used by a later manual branch update.
                with contextlib.suppress(CIError):
                    target = self._branch_tip(event.branch, self.store.current()["source_commit"])
                    git(self.source, "checkout", "--quiet", "--detach", target)

    def configuration(self, current: dict[str, Any]) -> str:
        pipeline = CIPipeline()
        if pipeline.parse_args(["--incremental", f"--ci-dir={self.store.root}", *self.options]) is not None:
            raise CIError("invalid incremental execution options")
        guidance = pipeline.guidance_text
        if guidance is None and pipeline.guidance_path is not None:
            guidance = pipeline.guidance_path.read_text(errors="replace")
        key = check_key(pipeline, current["guidance"] if guidance is None else guidance)
        if key is None:
            if pipeline.checker != "tlc" and not pipeline.checker_version:
                raise CIError(f"cannot identify {pipeline.checker} for automatic CI reuse")
            raise CIError("automatic CI needs an explicit model (--model or a configured model environment variable)")
        return key

    def _pr_latest_check_path(self, pr_number: int) -> Path:
        """Where a PR's latest check with the update workflow is kept: its tree, head, target and run, for feedback."""
        return self.directory / "prs" / f"{pr_number}.json"

    def _merged_pr(self, event: Event) -> int | None:
        """The PR that this push merged, for the update workflow, which records the merge of that PR."""
        return event.merged_pr if self.use_update_workflow else None

    def _record_review(self, number: int, row: dict[str, Any], *, resume: bool = False) -> None:
        """Pin the attempt shown to the developer, not the one on disk when a comment arrives."""
        path = self._pr_latest_check_path(number)
        if not path.is_file() or not row.get("run_id"):
            return
        review = read_json(path)
        if resume and review.get("run_id") != row["run_id"]:
            return
        review["run_id"] = row["run_id"]
        if row.get("complete"):
            output = self.store.path(f"runs/{row['run_id']}/workflow")
            review.update(attempt=update_workflow.load(output)["ci"]["attempt"], reviewed_at=time.time())
        write_json(path, review)

    def _reused_review(self, event: Event, run_id: str, base: str | None) -> None:
        """A rebase or empty commit can reuse a check but needs a new feedback cutoff."""
        if event.pr_number is None or not self.use_update_workflow:
            return
        path = self._pr_latest_check_path(event.pr_number)
        review = read_json(path)
        if review.get("run_id") != run_id or not review.get("attempt") or not base:
            return
        if review.get("head") != event.target or review.get("base") != base:
            write_json(path, {**review, "head": event.target, "base": base, "reviewed_at": time.time()})

    def ignore(self, event: Event, base: str, payload: dict[str, Any]) -> int:
        """Apply feedback to a saved PR check without touching the source checkout."""
        assert event.pr_number is not None and event.requested_by
        comment = mapping(payload.get("comment"))
        feedback = ci_request.dismissal(ci_request.command(str(comment.get("body"))) or "")
        if (
            not self.use_update_workflow
            or not feedback
            or payload.get("action") != "created"
            or not isinstance(mapping(payload.get("issue")).get("pull_request"), dict)
            or mapping(comment.get("user")).get("login") != event.requested_by
        ):
            raise CIError("expected an authorized /specular ignore comment on a PR checked with --workflow")
        bug, reason = feedback
        created = datetime.strptime(str(comment.get("created_at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        with self.serialized():
            self._bind_branch(event, create=False)
            path = self._pr_latest_check_path(event.pr_number)
            review = read_json(path) if path.is_file() else {}
            run_id = review.get("run_id")
            if (
                review.get("head") != event.target
                or review.get("base") != base
                or not review.get("attempt")
                or not isinstance(run_id, str)
                or not _valid_run_id(run_id)
                or created.timestamp() <= review.get("reviewed_at", float("inf"))
            ):
                raise CIError("Review the latest completed check of this PR and target, then post a new comment.")
            run = self.store.path(f"runs/{run_id}")
            inputs = read_json(run / "ci-input.json")
            receipt = read_json(run / "ci-result.json")
            revisions = mapping(inputs.get("revisions"))
            output = self.store.path(f"runs/{run_id}/workflow")
            ci = mapping(update_workflow.load(output).get("ci"))
            reviewed_incomplete = (
                receipt.get("feedback") == review["attempt"] and receipt.get("verdict") == "INCOMPLETE"
            )
            if (
                receipt.get("run_id") != run_id
                or receipt.get("candidate") is not True
                or (receipt.get("complete") is not True and not reviewed_incomplete)
            ):
                raise CIError("Feedback requires a finished PR check.")
            if (
                inputs.get("artifact") != str(self.source)
                or inputs.get("previous") != self.store.current_token()
                or revisions.get("pr") != event.pr_number
                or revisions.get("revision") != review.get("tree")
            ):
                raise CIError("The PR check no longer matches the current model or revision.")
            if (
                not revisions.items() <= ci.items()
                or ci.get("directory") != str(self.store.root / update_workflow.BUG_HISTORY)
                or ci.get("attempt") != review["attempt"]
            ):
                raise CIError("The PR check has changed. Review the latest result before ignoring a finding.")
            config = self._configuration_file(base)
            self.cost_limits, self.manual = config.cost_limits, config.mode == "manual"
            self.covered = {"branch": event.branch, "base": base, "model": self.store.current()["source_commit"]}
            target = inputs["target"].split("|", 1)[0].strip()
            work = self.store.path(f"runs/{run_id}/{target}/.specular-output")
            verdict = update_workflow.ignore(output, review["attempt"], bug, event.requested_by, reason)
            update_workflow.write_report(output, update_workflow.load(output), work)
            complete = verdict != "INCOMPLETE"
            receipt.update(complete=complete, verdict=verdict, feedback=review["attempt"])
            if not complete:
                receipt.update(failure="incomplete", exit_code=1, resume=None)
            write_json(run / "ci-result.json", receipt)
            row = {
                "commit": event.target,
                "status": f"ignored {bug}",
                "ignored": bug,
                "complete": complete,
                "verdict": verdict,
                "run_id": run_id,
            }
            self._save_pr_result(event, row)
            self.rows.append(row)
            self.commit_status = self._status_of(event.target, row)
            self.commit_status.base = base
            return ci_verdict.exit_code(verdict) if complete else 1

    def _attempt_path(self, event: Event, commit: str, configuration: str | None) -> Path:
        # Do not automatically retry a failed task. Native resume can supply a
        # completed result; newer targets include its changes cumulatively.
        candidate = event.kind in {"pr", "candidate"}
        source_id = git(self.source, "rev-parse", f"{commit}^{{tree}}") if candidate else commit
        identity = json.dumps(
            [
                event.repository,
                event.branch,
                candidate,
                event.pr_number,
                source_id,
                self.store.current_token() if candidate else None,
                configuration,
            ]
        )
        return self.directory / "attempts" / f"{result_key(identity, '', '')}.json"

    def _receipt(self, request: str) -> dict[str, Any]:
        path = self.directory / "receipts" / f"{request}.json"
        return read_json(path) if path.is_file() else {}

    def _invoke(
        self,
        request: str,
        *,
        candidate: bool,
        resume_run_id: str | None,
        cost_limit: str | None,
        pr: PRCheck | None,
    ) -> tuple[int, dict[str, Any]]:
        arguments = ["--incremental", f"--ci-dir={self.store.root}"]
        if candidate:
            arguments.append("--ci-candidate")
        if pr is not None:
            arguments += [f"--ci-pr-number={pr.number}", f"--ci-pr-base={pr.base}"]
        if resume_run_id is not None:
            arguments.append(f"--run-id={resume_run_id}")
        else:
            arguments.extend([f"--artifact={self.source}", *self.options])
        if cost_limit is not None:
            arguments.append(f"--cost-limit={cost_limit}")
        previous = os.environ.get("SPECULAR_CI_RECEIPT")
        prior_borrow = os.environ.get("SPECULAR_CI_BORROW_LEASE")
        os.environ["SPECULAR_CI_RECEIPT"] = request
        os.environ["SPECULAR_CI_BORROW_LEASE"] = "1"
        code = 0
        try:
            Pipeline()._run_launcher("launch_pipeline.sh", arguments)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        finally:
            if prior_borrow is None:
                os.environ.pop("SPECULAR_CI_BORROW_LEASE", None)
            else:
                os.environ["SPECULAR_CI_BORROW_LEASE"] = prior_borrow
            if previous is None:
                os.environ.pop("SPECULAR_CI_RECEIPT", None)
            else:
                os.environ["SPECULAR_CI_RECEIPT"] = previous
        return code, self._receipt(request)

    def _latest_outcome(self, row: dict[str, Any]) -> dict[str, Any]:
        # A manual resume updates the run's result record, not this attempt.
        run_id = row.get("run_id")
        if run_id is None and "request" in row:
            run_id = self._receipt(row["request"]).get("run_id")
        if not isinstance(run_id, str) or not _valid_run_id(run_id):
            return row
        run = self.store.path(f"runs/{run_id}")
        if not (run / "ci-input.json").is_file():
            return {**row, "resume": None}  # Someone deleted the run.
        try:
            latest = read_json(run / "ci-result.json")
        except (OSError, ValueError, CIError):
            if not can_resume(run):
                return row
            command = resume_command(self.store.root, run_id)
            latest = {"run_id": run_id, "complete": False, "failure": "interrupted", "resume": command}
        row = {key: value for key, value in row.items() if key not in ("failure", "reason", "resume")}
        if latest.get("complete") is False and latest.get("run_id") == run_id:
            row.update({key: latest[key] for key in ("run_id", "failure", "reason", "resume") if key in latest})
        return row

    def check(
        self,
        event: Event,
        commit: str,
        *,
        candidate: bool,
        force: bool = False,
        reuse_only: bool = False,
        not_run_reason: str = "manual mode",
        requested: bool = False,
        pr_base: str | None = None,
    ) -> int:
        current = self.store.current()
        configuration = self.configuration(current)
        attempt_path = self._attempt_path(event, commit, configuration)
        git(self.source, "checkout", "--quiet", "--detach", commit)
        tree = git(self.source, "rev-parse", f"{commit}^{{tree}}")
        # The bug history judges a PR push by the PR's earlier pushes and keeps each PR's reports to itself, so
        # with it a PR reuses only the result of its own latest check, never one from before a later push or
        # from another PR with the same tree.
        history_pr = event.pr_number if candidate and self.use_update_workflow else None
        superseded = False
        review: dict[str, Any] = {}
        if history_pr is not None:
            checked = self._pr_latest_check_path(history_pr)
            review = read_json(checked) if checked.is_file() else {}
            superseded = review.get("tree") != tree
            # A different target can produce the same merge tree. Only rebind
            # feedback if the files on the target itself are also unchanged.
            if not superseded and pr_base and review.get("base") != pr_base:
                superseded = not review.get("base") or git(
                    self.source, "rev-parse", f"{review['base']}^{{tree}}"
                ) != git(self.source, "rev-parse", f"{pr_base}^{{tree}}")
        # A native resume can publish a result after this event recorded a
        # failure. Reconcile validated publications before consulting attempts.
        if candidate and not force and not superseded and configuration is not None:
            reused_candidate = candidate_for(self.store, current, tree, configuration)
            if history_pr is not None and reused_candidate is not None:
                if (reused_candidate.get("revisions") or {}).get("pr") != history_pr:
                    reused_candidate = None
            from_current = matches_source(self.store, current, tree, configuration)
            if from_current or reused_candidate is not None:
                evidence = current if from_current else reused_candidate
                assert evidence is not None
                result = {
                    "commit": commit,
                    "status": "reused current result" if from_current else "reused candidate result",
                    "complete": True,
                    "verdict": evidence["verdict"],
                    "run_id": evidence.get("evidence_run_id", evidence["run_id"]),
                }
                write_json(attempt_path, result)
                if not from_current:
                    self._reused_review(event, result["run_id"], pr_base)
                self.rows.append(result)
                return ci_verdict.exit_code(evidence["verdict"])
        if not candidate and not force:
            merged_pr = self._merged_pr(event)
            reused = inherit(self.store, self.source, commit, configuration, merged_pr=merged_pr)
            if reused is not None:
                status = "inherited PR result" if reused["reuse_kind"] == "candidate" else "reused current result"
                if status == "inherited PR result" and self.use_update_workflow and merged_pr is None:
                    # Without the merged PR's number, the result of another PR with the same tree can match.
                    status += " (matched by files; the merged PR is unknown)"
                result = {
                    "commit": commit,
                    "status": status,
                    "complete": True,
                    "verdict": reused["verdict"],
                    "run_id": reused["evidence_run_id"],
                }
                write_json(attempt_path, result)
                self.rows.append(result)
                return ci_verdict.exit_code(reused["verdict"])
        if attempt_path.exists() and not force and not superseded:
            previous = read_json(attempt_path)
            if history_pr is not None and previous.get("run_id") and previous.get("verdict") in ci_verdict.VERDICTS:
                previous["verdict"] = reviewed_verdict(self.store, previous["run_id"], previous["verdict"])
                if previous["verdict"] == "INCOMPLETE":
                    previous.update(complete=False, status="incomplete", exit_code=1)
                    # The check finished, and a re-run is how its job shows that a finding was ignored.
                    requested = requested and not event.rerun
            # Asking again is a reason to retry an unfinished check, not a finished one.
            if previous.get("complete") is not True and not requested:
                self.rows.append(
                    self._latest_outcome({**previous, "status": f"already attempted ({previous['status']})"})
                )
                return 1
            outcome = self._latest_outcome(previous)
            # The bug history only continues the PR's latest check, which can be one with another configuration.
            latest = history_pr is None or review.get("request") == previous.get("request")
            if requested and outcome.get("resume") and latest:
                # Starting over would pay again for what the stopped check already did.
                run_id = outcome["run_id"]
                if outcome.get("failure") == "cost_limit":
                    status = f"stopped at a cost limit; resume run {run_id} with Run workflow"
                    self.rows.append({**outcome, "status": status})
                    return update_workflow.COST_LIMIT_EXIT_CODE
                # The run has its own copy of this code, which was merged as another commit then.
                merged = sha(read_json(self.store.path(f"runs/{run_id}/ci-input.json")).get("source_commit"))
                code = self._run_check(merged, candidate=candidate, resume_run_id=run_id)
                if history_pr is not None:
                    self._record_review(history_pr, self.rows[-1])
                    self._reused_review(event, run_id, pr_base)
                return code
            if previous.get("verdict") in ("PASS", "WARNING", "FAIL"):
                if history_pr is not None and previous.get("run_id"):
                    self._reused_review(event, previous["run_id"], pr_base)
                self.rows.append({**previous, "status": f"already attempted ({previous['status']})"})
                return ci_verdict.exit_code(previous["verdict"])
            # Legacy completion receipts have no bug verdict; run a fresh check.
        if reuse_only:
            # Manual mode: nobody asked for this check, and no result covers it.
            return self._not_run(replace(event, target=commit), not_run_reason)
        pr = None
        if candidate and self.use_update_workflow:
            if event.pr_number is None or pr_base is None:
                # The bug history keeps a PR's findings apart until its merge; a merge queue group has no single PR.
                return self._not_run(event, "the update workflow does not check merge queue groups")
            pr = PRCheck(event.pr_number, base=pr_base, head=event.target, tree=tree)
        code = self._run_check(
            commit, candidate=candidate, configuration=configuration, attempt_path=attempt_path, pr=pr
        )
        if pr is not None:
            self._record_review(pr.number, self.rows[-1])
        return code

    def resume(self, event: Event, run_id: str, cost_limit: str | None = None) -> int:
        if not _valid_run_id(run_id):
            raise CIError("--resume-run-id must be a valid Specular run ID")
        with self.serialized():
            self._bind_branch(event, create=False)
            run = self.store.path(f"runs/{run_id}")
            try:
                inputs = read_json(run / "ci-input.json")
            except FileNotFoundError as exc:
                raise CIError(f"CI run '{run_id}' has no saved inputs in this CI directory") from exc
            if inputs.get("artifact") != str(self.source):
                raise CIError(f"CI run '{run_id}' is not a GitHub check in this CI directory")
            candidate = self._resume_candidate(run)
            if inputs.get("previous") != self.store.current_token():
                raise CIError("current model advanced since this run started; start a new incremental run")
            self._fetch_branches()
            tip = self._branch_tip(event.branch, self.store.current()["source_commit"])
            self.cost_limits = dict(self._configuration_file(tip).cost_limits)
            if self.cost_limits and not (run / "workflow").is_dir():
                raise CIError(f"{ci_config.FILE}: cost_limit_usd only works for runs with --workflow")
            if cost_limit is not None:
                self.configuration_file_missing = False  # The default of no limits does not apply.
                self.cost_limits.pop("per_run", None)
                if cost_limit != "none":
                    self.cost_limits["per_run"] = float(cost_limit)
            # The saved run already has its own source snapshot. Do not check
            # out the dispatch revision or apply new model options.
            code = self._run_check(sha(inputs.get("source_commit")), candidate=candidate, resume_run_id=run_id)
            number = mapping(inputs.get("revisions")).get("pr")
            if candidate and number is not None:
                self._record_review(number, self.rows[-1], resume=True)
            return code

    def _resume_candidate(self, run: Path) -> bool:
        try:
            result = read_json(run / "ci-result.json")
        except FileNotFoundError:
            # A hard stop can leave a durable checkpoint without a result file.
            saved = resumelib.load_configuration(run)
            candidate = saved.get("candidate")
            if (
                saved.get("ci_directory") == str(self.store.root)
                and saved.get("incremental") is True
                and isinstance(candidate, bool)
                and can_resume(run)
            ):
                return candidate
            raise CIError(f"CI run '{run.name}' has no saved resume checkpoint") from None
        if result.get("run_id") != run.name:
            raise CIError(f"saved result does not match the requested run ID '{run.name}'")
        if result.get("complete") is True:
            raise CIError(f"CI run '{run.name}' is already complete")
        candidate = result.get("candidate")
        command = result.get("resume")
        if result.get("complete") is not False or not isinstance(command, str) or not command.strip():
            raise CIError(f"CI run '{run.name}' has no saved resume command")
        if not isinstance(candidate, bool):
            raise CIError(f"CI run '{run.name}' has no saved publication mode")
        return candidate

    def _interrupted_result(self, run_id: str, candidate: bool, code: int, receipt: dict[str, Any]) -> dict[str, Any]:
        run = self.store.path(f"runs/{run_id}")
        path = run / "ci-result.json"
        if receipt.get("exit_code") == code:
            result = receipt
        else:
            # A signal can stop the pipeline before it writes its result.
            with contextlib.suppress(FileNotFoundError):
                saved = read_json(path)
                if saved.get("complete") is True:
                    return saved
            result = failure_result(run_id, code, candidate=candidate, resume=None)
        # The active record is written before the agent saves its session.
        command = resume_command(self.store.root, run_id) if can_resume(run) else None
        result = {**result, "resume": command}
        if result != receipt:
            write_json(path, result)
        return result

    def _run_check(
        self,
        commit: str,
        *,
        candidate: bool,
        configuration: str | None = None,
        attempt_path: Path | None = None,
        resume_run_id: str | None = None,
        pr: PRCheck | None = None,
    ) -> int:
        result = {"commit": commit, "status": "incomplete", "complete": False}
        request = secrets.token_hex(16)
        with contextlib.ExitStack() as stack:
            if attempt_path is not None:
                pipeline = CIPipeline()
                if pipeline.parse_args(["--incremental", f"--ci-dir={self.store.root}", *self.options]) is not None:
                    raise CIError("invalid incremental execution options")
                if self.cost_limits and not pipeline.use_update_workflow:
                    raise CIError(f"{ci_config.FILE}: cost_limit_usd only works with --workflow")
                if pipeline.use_update_workflow:
                    # Before the runtime preflight, which would first ask to install the agent's CLI.
                    update_workflow.check_agent(pipeline._agent_selection().agent)
            run = self.store.path(f"runs/{resume_run_id}") if resume_run_id is not None else None
            limit, period = ci_cost_limits.allowed(self.cost_limits, self.store.path("runs"), run)
            if limit is not None and limit < ci_cost_limits.MINIMUM:
                # Without an attempt record, so re-running the job starts the check once it may cost something.
                print(f"Not started: the checks reached cost_limit_usd.{period} in {ci_config.FILE}")
                reason = f"{period}, not started"
                self.rows.append({**result, "run_id": resume_run_id, "failure": "cost_limit", "reason": reason})
                return update_workflow.COST_LIMIT_EXIT_CODE
            if disk_is_full(self.store.root):
                # Without an attempt record, so re-running the job starts the check once there is space.
                print("Not started: the disk with the CI directory is almost full")
                self.rows.append({**result, "run_id": resume_run_id, "failure": "disk_full", "reason": "not started"})
                return DISK_FULL_RC
            if attempt_path is not None:
                try:
                    runtime.preflight(stack, *pipeline.runtime_requirements(), interactive=False)
                except SystemExit as exc:
                    raise CIError(str(exc)) from exc
                if pipeline.use_update_workflow:
                    update_workflow.preflight()
                write_json(attempt_path, {**result, "request": request})
                # A refused start must not invalidate feedback on the last completed check.
                if pr is not None:
                    write_json(
                        self._pr_latest_check_path(pr.number),
                        {"tree": pr.tree, "head": pr.head, "base": pr.base, "request": request},
                    )
            cost_limit = str(round(limit, 6)) if limit is not None else None
            if cost_limit is None and run is not None and (run / "workflow").is_dir():
                cost_limit = "none"  # The run would keep its earlier limit.
            code, receipt = self._invoke(
                request, candidate=candidate, resume_run_id=resume_run_id, cost_limit=cost_limit, pr=pr
            )
        run_id = receipt.get("run_id", resume_run_id)
        if resume_run_id is not None and run_id != resume_run_id:
            raise CIError("resume receipt does not match the requested run ID")
        if code in INTERRUPTED_EXIT_CODES and isinstance(run_id, str) and _valid_run_id(run_id):
            receipt = self._interrupted_result(run_id, candidate, code, receipt)
        if period is not None and receipt.get("failure") == "cost_limit" and receipt.get("reason") == "reached":
            receipt["reason"] = period
            write_json(self.store.path(f"runs/{run_id}/ci-result.json"), receipt)
        result.update({"run_id": run_id, "exit_code": code})
        usage = None
        if code in {0, ci_verdict.BUG_EXIT_CODE} and receipt.get("complete") is True:
            if receipt.get("candidate") is not candidate:
                raise CIError("incremental command did not return a completed result receipt")
            snapshot = self.store.snapshot(receipt["snapshot"])
            if snapshot["source_commit"] != commit or (
                configuration is not None and snapshot["check_key"] != configuration
            ):
                raise CIError("completed result does not match this task's source/configuration")
            if (
                snapshot.get("verdict") != receipt.get("verdict")
                or ci_verdict.exit_code(snapshot.get("verdict")) != code
            ):
                raise CIError("completed result does not match the CI verdict/exit status")
            status = "candidate checked" if candidate else "checked"
            result.update(
                {
                    "status": "resumed" if resume_run_id is not None else status,
                    "complete": True,
                    "verdict": snapshot["verdict"],
                }
            )
            usage = receipt.get("usage")
        elif code == 0:
            raise CIError("incremental command did not return a completed result receipt")
        else:
            if receipt.get("complete") is False and receipt.get("exit_code") == code:
                result.update({key: receipt[key] for key in ("failure", "reason", "resume") if key in receipt})
                usage = receipt.get("usage")
        if attempt_path is not None:
            write_json(attempt_path, {**result, "request": request})
        # Only a row that launched the Agent in this workflow run shows usage.
        self.rows.append({**result, "usage": usage})
        if code in INTERRUPTED_EXIT_CODES:
            raise CIError("CI execution was interrupted; remaining updates were not started")
        return code

    def _branch_tip(self, branch: str, fallback: str) -> str:
        for ref in (f"refs/remotes/input/origin/{branch}", f"refs/remotes/input/heads/{branch}"):
            try:
                return git(self.source, "rev-parse", "--verify", f"{ref}^{{commit}}")
            except CIError:
                continue
        return fallback

    def _configuration_file(self, tip: str) -> ci_config.Config:
        # Read from the target branch, never from the checked-out PR head, so a
        # PR cannot change how its own check is triggered or what it may cost.
        try:
            text = git(self.source, "show", f"{tip}:{ci_config.FILE}")
        except CIError:
            self.configuration_file_missing = True
            return ci_config.DEFAULT
        return ci_config.parse(text)

    def _has_newer_commit(self, branch: str, head: str) -> bool:
        # Only a descendant counts: a stale ref of a deleted branch, or a
        # force-push to unrelated history, leaves the event to be checked.
        tip = self._branch_tip(branch, head)
        if tip == head:
            return False
        try:
            git(self.source, "merge-base", "--is-ancestor", head, tip)
        except CIError:
            return False
        return True

    def _only_ignored(self, base: str, target: str, config: ci_config.Config) -> bool:
        changed = git(self.source, "diff", "--name-only", "--no-renames", "-z", base, target).split("\0")
        return ci_config.only_ignored(filter(None, changed), config.ignore_paths)

    def _status_of(self, sha: str, row: dict[str, Any]) -> CommitStatus:
        """The commit status for a check result row; not run passes."""
        if str(row["status"]).startswith("not run:"):
            return CommitStatus(sha, "success", str(row["status"]))
        verdict = row.get("verdict")
        if verdict == "INCOMPLETE":
            return CommitStatus(sha, "error", f"INCOMPLETE: {row['status']}")
        if row.get("complete") is not True:
            return CommitStatus(sha, "error", str(row["status"]))
        if verdict == "FAIL":
            return CommitStatus(sha, "failure", f"FAIL: {row['status']}")
        return CommitStatus(sha, "success", f"{verdict}: {row['status']}")

    def _pr_record(self, number: int) -> Path:
        # The PR's latest finished requested check, so a later push keeps its failure.
        return self.directory / "requested" / f"{number}.json"

    def _requested_check(
        self,
        event: Event,
        target: str,
        *,
        force: bool,
        pr_base: str,
    ) -> int:
        """A check that someone asked for with a PR comment; its result becomes the PR head's status."""
        code = self.check(event, target, candidate=True, force=force, requested=True, pr_base=pr_base)
        row = self.rows[-1]
        notes = [f"requested by @{event.requested_by}"]
        # Manual mode leaves main unchecked, so this check also covers the commits since the model.
        unchecked = self._unchecked_commits()
        if unchecked:
            notes.append(f"also covers {unchecked} unchecked commit{'s' if unchecked > 1 else ''} on {event.branch}")
        row["status"] = f"{row['status']} ({'; '.join(notes)})"
        self.commit_status = self._status_of(event.target, row)
        if self.use_update_workflow:
            self.commit_status.base = pr_base
        self.commit_status.fails_later_head = self.commit_status.state == "failure"
        self._save_pr_result(event, row)
        return code

    def _unchecked_commits(self) -> int:
        """How many commits the target branch of the PR is ahead of its latest checked model."""
        assert self.covered is not None
        return int(git(self.source, "rev-list", "--count", f"{self.covered['model']}..{self.covered['base']}"))

    def _save_pr_result(self, event: Event, row: dict[str, Any]) -> None:
        """Keep the last finished check and any later dismissal on that check."""
        if event.pr_number is None:
            return
        path = self._pr_record(event.pr_number)
        if row.get("complete") is not True:
            # Ignoring the last bug can expose a TLC timeout. An unrelated incomplete run cannot clear a failure.
            if not row.get("ignored") or not path.is_file() or read_json(path).get("run_id") != row["run_id"]:
                return
        write_json(path, {"head": event.target, "verdict": row.get("verdict"), "run_id": row.get("run_id")})

    def _not_run_reason(self, current: dict[str, Any], event: Event, config: ci_config.Config) -> str:
        """Why a push or merge queue in manual mode is not run when no result covers it."""
        if self._only_ignored(current["source_commit"], event.target, config):
            return "only ignored paths changed since the current model"
        return "manual mode"

    def _manual_merge_queue(self, event: Event, current: dict[str, Any], config: ci_config.Config) -> int:
        """A merge queue in manual mode reuses a result and reports it, or passes as not run."""
        code = self.check(
            event,
            event.target,
            candidate=True,
            reuse_only=True,
            not_run_reason=self._not_run_reason(current, event, config),
        )
        # The queue waits for the required status on its own commit.
        self.commit_status = self._status_of(event.target, self.rows[-1])
        return code

    def _unrequested_pr(self, event: Event, target: str, base: str) -> int:
        """A new PR head in manual mode: its status shows a result only a check produced."""
        assert event.pr_number is not None
        code = self.check(
            event, target, candidate=True, reuse_only=True, not_run_reason="no check was requested", pr_base=base
        )
        row = self.rows[-1]
        if not str(row["status"]).startswith("not run:"):
            self.commit_status = self._status_of(event.target, row)
            self._save_pr_result(event, row)
            return code
        self.commit_status = self._unchecked_head_status(event, "comment /specular run to check")
        return code

    def _failed_head(self, number: int) -> str | None:
        """The PR head whose failure still counts. A new push does not clear it; only a check of that version can."""
        record = self._pr_record(number)
        previous = read_json(record) if record.is_file() else {}
        return str(previous["head"]) if previous.get("verdict") == "FAIL" else None

    def _unchecked_head_status(self, event: Event, reason: str) -> CommitStatus:
        """A PR head that no check covers passes as not run, or keeps the PR's failure."""
        assert event.pr_number is not None
        failed = self._failed_head(event.pr_number)
        if failed is not None:
            return CommitStatus(
                event.target, "failure", f"FAIL on {failed[:12]}; comment /specular run to check this version"
            )
        return CommitStatus(event.target, "success", f"not run: {reason}")

    def _not_run(self, event: Event, reason: str, **details: Any) -> int:
        print(f"Not run: {reason}")
        self.rows.append({"commit": event.target, "status": f"not run: {reason}", "complete": False, **details})
        return 0

    def process(self, event: Event, *, force: bool = False, revision: str | None = None) -> int:
        with self.prepared(event):
            current = self.store.current()
            config = self._configuration_file(self._branch_tip(event.branch, current["source_commit"]))
            self.cost_limits = config.cost_limits
            manual = self.manual = config.mode == "manual"
            if event.kind == "pr":
                self.retry_hint = f"Comment `{ci_request.COMMAND}`" if manual else "Re-run the `check` job"
                if event.requested_by is not None and not manual:
                    return self._not_run(event, "manual commands are off")
                if manual:
                    if event.requested_by is None and event.action not in {"opened", "synchronize"}:
                        # Reopening or marking ready keeps the head, and the result already on it.
                        return self._not_run(event, "no check was requested")
                    # A required status must arrive even if this run stops early; a result replaces it.
                    self.commit_status = CommitStatus(event.target, "error", "Specular CI did not finish")
                else:
                    if event.draft:
                        return self._not_run(event, "draft")
                    # The runner fetches the PR branch when the job starts, so an
                    # event that waited behind a newer push sees the newer commit.
                    if event.head_ref and self._has_newer_commit(event.head_ref, event.target):
                        return self._not_run(event, "a newer commit is on the PR")
            if event.kind in {"pr", "candidate"}:
                pr_base = None
                if event.kind == "pr":
                    base = pr_base = self._branch_tip(event.branch, current["source_commit"])
                    git(self.source, "checkout", "--quiet", "--detach", base)
                    try:
                        git(
                            self.source,
                            "merge",
                            "--no-ff",
                            "--no-edit",
                            "-m",
                            "Specular CI merge candidate",
                            event.target,
                        )
                    except CIError:
                        # Git reports conflicts on stdout, which the error leaves out; list the files instead.
                        conflicts = ""
                        with contextlib.suppress(CIError):
                            conflicts = git(self.source, "diff", "--name-only", "--diff-filter=U")
                        with contextlib.suppress(CIError):
                            git(self.source, "merge", "--abort")
                        if not conflicts:
                            raise
                        files = ", ".join(conflicts.splitlines())
                        reason = (
                            f"the PR does not merge cleanly into {event.branch} (conflicts in {files});"
                            " merge or rebase it first"
                        )
                        if manual:
                            self.commit_status = self._unchecked_head_status(event, reason)
                        return self._not_run(event, reason, conflicts=conflicts.splitlines())
                    target = git(self.source, "rev-parse", "HEAD")
                    self.covered = {"branch": event.branch, "base": base, "model": current["source_commit"]}
                    if event.requested_by is not None:
                        return self._requested_check(event, target, force=force, pr_base=pr_base)
                    if manual:
                        return self._unrequested_pr(event, target, base)
                    if self._only_ignored(base, target, config):
                        code = self._not_run(event, "only ignored paths changed")
                        # Unlike a draft or a conflict, nothing else keeps this PR from merging.
                        if self.use_update_workflow:
                            self.commit_status = self._status_of(event.target, self.rows[-1])
                        return code
                else:
                    target = event.target
                    if manual:
                        return self._manual_merge_queue(event, current, config)
                    if self._only_ignored(current["source_commit"], target, config):
                        code = self._not_run(event, "only ignored paths changed since the current model")
                        if self.use_update_workflow:
                            self.commit_status = self._status_of(event.target, self.rows[-1])
                        return code
                code = self.check(event, target, candidate=True, force=force, requested=event.rerun, pr_base=pr_base)
                if self.use_update_workflow:
                    # A merge queue waits for the required status on its own commit.
                    self.commit_status = self._status_of(event.target, self.rows[-1])
                    self.commit_status.base = pr_base
                return code
            target = event.target
            if event.kind in {"schedule", "workflow_dispatch"}:
                target = self._branch_tip(event.branch, event.target)
                if revision:
                    requested = git(self.source, "rev-parse", "--verify", f"{revision}^{{commit}}")
                    git(self.source, "merge-base", "--is-ancestor", requested, target)
                    target = requested
            if target != current["source_commit"]:
                try:
                    git(self.source, "merge-base", "--is-ancestor", current["source_commit"], target)
                except CIError:
                    git(self.source, "merge-base", "--is-ancestor", target, current["source_commit"])
                    if revision or force:
                        raise CIError(
                            "requested revision is older than the current model; cannot move it backward"
                        ) from None
                    self.rows.append(
                        {
                            "commit": target,
                            "status": f"included in cumulative update to {current['source_commit']}; no separate check for this event",
                            "complete": False,
                            "verdict": current.get("verdict"),
                            "run_id": current["evidence_run_id"],
                        }
                    )
                    return ci_verdict.exit_code(current.get("verdict"))
            # Skipped changes stay in the diff from the current model, so the
            # next check that runs covers them.
            if event.kind == "push" and manual:
                # A requested check's result is reused first, so the model advances.
                return self.check(
                    event,
                    target,
                    candidate=False,
                    reuse_only=True,
                    not_run_reason=self._not_run_reason(current, replace(event, target=target), config),
                )
            if event.kind == "push" and self._only_ignored(current["source_commit"], target, config):
                return self._not_run(event, "only ignored paths changed since the current model")
            # The incremental runner diffs from the last completed snapshot to
            # this target, including all intervening net changes in one run.
            return self.check(event, target, candidate=False, force=force)

    def write_status_outputs(self) -> None:
        """Hand the commit status to the workflow's status job; the check job itself has no token to write it."""
        output = os.environ.get("GITHUB_OUTPUT")
        if self.commit_status is None or not output:
            return
        with Path(output).open("a") as stream:
            for key, value in (
                ("sha", self.commit_status.sha),
                ("state", self.commit_status.state),
                ("description", " ".join(self.commit_status.description.split())[:140]),
                ("fails_later_head", str(self.commit_status.fails_later_head).lower()),
            ):
                stream.write(f"status_{key}={value}\n")
            if self.commit_status.base:
                stream.write(f"status_base={self.commit_status.base}\nstatus_time={self.commit_status.result_time}\n")

    def report(self, error: str | None = None) -> None:
        self.reports.mkdir(parents=True, exist_ok=False)
        lines = [
            "# Specular CI",
            "",
            "| Source commit | Result | Verdict | Specular run | Usage |",
            "|---|---|---|---|---|",
        ]
        resumes: list[str] = []
        needs_fresh_check = False
        stopped: set[str] = set()
        for row in self.rows:
            status = str(row["status"])
            if row.get("failure") == "cost_limit":
                stopped.add(str(row.get("reason")).partition(",")[0])
            if row.get("failure") not in (None, "incomplete"):
                status += f" ({row['failure']}{': ' + str(row['reason']) if row.get('reason') else ''})"
            lines.append(
                f"| {html.escape(str(row['commit']))} | {html.escape(status)} | {html.escape(str(row.get('verdict') or '-'))} | {html.escape(str(row.get('run_id') or '-'))} | {format_brief_usage(row.get('usage'))} |"
            )
            if row.get("resume"):
                resumes.append(f"- {html.escape(str(row['commit']))}: <code>{html.escape(str(row['resume']))}</code>")
            elif row.get("failure") == "interrupted":
                needs_fresh_check = True
            if row.get("verdict") == "WARNING" and os.environ.get("GITHUB_ACTIONS") == "true":
                if self.use_update_workflow:
                    print("::warning::Specular found bugs reported before or findings to review; see the CI report.")
                else:
                    print(
                        "::warning::Specular found masked defects; see the CI report for their safeguards and evidence."
                    )
            run_id = row.get("run_id")
            if not isinstance(run_id, str) or not _valid_run_id(run_id):
                continue
            run = self.store.path(f"runs/{run_id}")
            try:
                target = read_json(run / "ci-input.json")["target"].split("|", 1)[0].strip()
            except (OSError, ValueError, CIError):
                continue
            work = run / target / ".specular-output"
            destination = self.reports / run_id
            destination.mkdir(exist_ok=True)
            included: set[str] = set()
            for relative in (
                "ci-report.md",
                ci_verdict.FILENAME,
                "summary.md",
                "index.md",
                "confirmed-bugs.md",
                "spec/changelog.md",
                "spec/bug-report.md",
            ):
                if ci_init._regular_file(work, relative):
                    path = destination / relative
                    path.parent.mkdir(exist_ok=True)
                    shutil.copy2(work / relative, path)
                    included.add(relative)
            _export_evidence_links(destination, included)
            for filename in ("source.diff", "model.diff", "ci-result.json"):
                if ci_init._regular_file(run, filename):
                    shutil.copy2(run / filename, destination / filename)
        if resumes:
            if self.retry_hint is not None and not self.manual and not stopped:
                lines += ["", "Re-run this job to continue the check, or resume it in one of these ways."]
            lines += [
                "",
                "In Actions, use **Run workflow** and enter the Specular run ID in **Resume run ID**."
                + (" Enter a higher limit in **Cost limit**, or `none`." if "reached" in stopped else ""),
                "",
                "Resume an unfinished check on the runner with:",
                "",
                *resumes,
            ]
        for period in ci_cost_limits.PERIODS:
            if period in stopped:
                lines += [
                    "",
                    f"The checks reached the limit per {period[4:]}. When the next {period[4:]} starts, or after raising "
                    f"`cost_limit_usd.{period}` in `{ci_config.FILE}`, re-run a job that was not started and resume a "
                    "check that was stopped.",
                ]
        if "unknown_price" in stopped:
            lines += [
                "",
                "Cost limits do not work without a known price for the model. Enter `none` in **Cost limit**, and remove "
                f"any limit per week, month or year from `{ci_config.FILE}`.",
            ]
        if any(row.get("failure") == "disk_full" for row in self.rows):
            lines += [
                "",
                f"The disk with the CI directory has less than {MINIMUM_FREE_BYTES / 1e9:.0f} GB free. Free some space, "
                "then re-run a job that was not started and resume a check that was stopped.",
            ]
        if needs_fresh_check:
            lines += ["", "An interrupted check has no usable resume checkpoint. Start a new check for that revision."]
        if self.configuration_file_missing:
            lines += [
                "",
                f"The checked branch has no `{ci_config.FILE}`, so the defaults apply: `mode: auto`, no `ignore_paths`"
                " and no cost limits.",
            ]
        if error:
            lines += ["", f"Error: {html.escape(error)}"]
        lines += [
            "",
            "Each update checks the cumulative diff to its target, not every intermediate version separately.",
            "Usage is the runtime and estimated cost of an Agent run started by this workflow; other rows show `-`.",
            (
                "FAIL means a real test reproduced a bug that was not reported before; WARNING means only bugs"
                " reported before, unverified findings or review notes remain."
                if self.use_update_workflow
                else "FAIL means confirmed bugs (REPRODUCED or ENV_LIMITED); WARNING means masked findings only."
            ),
            "",
        ]
        content = "\n".join(lines)
        (self.reports / "summary.md").write_text(content)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with Path(summary).open("a") as stream:
                stream.write(content)

    def _checked_comments(self, event: Event, row: dict[str, Any] | None) -> tuple[dict[str, str], dict[str, Any]]:
        """The comments on a check, and what the summary keeps of it when a later commit is on the PR."""
        run_id = row.get("run_id") if row is not None else None
        run = self.store.path(f"runs/{run_id}") if isinstance(run_id, str) and _valid_run_id(run_id) else None
        month = None
        if self.use_update_workflow:
            start = ci_cost_limits.period_start("per_month", datetime.now())
            month = ci_cost_limits.usage_since(self.store.path("runs"), start)
        limit = self.cost_limits.get("per_month")
        covered = None
        if row is not None and row.get("complete") is True and self.covered is not None:
            covered = {**self.covered, "unchecked": self._unchecked_commits()}
        check = partial(pr_comment.check, event.target, row, run, covered)
        texts = {"comment": pr_comment.summary(*check(month, limit, retry_hint=self.retry_hint, short=self.manual))}
        if event.requested_by is not None:
            texts["comment_result"] = pr_comment.titled(*check(month, limit, retry_hint=self.retry_hint))
        result, text = check(None, None, short=self.manual)
        return texts, {"result": result, "text": text, "run": os.environ.get("GITHUB_RUN_ID", "")}

    def comment(self, event: Event | None) -> None:
        """Hand the texts of the PR comments to the job that may post them."""
        output = os.environ.get("GITHUB_OUTPUT")
        if not output or event is None or event.pr_number is None:
            return
        row = self.rows[-1] if self.rows else None
        failed = self._failed_head(event.pr_number) if self.manual else None
        saved = self.directory / "comments" / f"{event.pr_number}.json"
        if row is not None and str(row["status"]).startswith("not run: "):
            if self.manual and self.commit_status is None:
                return  # The PR's commit and its status are unchanged.
            reason = str(row["status"]).removeprefix("not run: ")
            state = pr_comment.not_run(event.target, reason, row.get("conflicts", []), failed)
            if state is None:
                return
            last = read_json(saved).get("last") if saved.is_file() else None
            texts = {"comment": pr_comment.summary(*state, last)}
            if event.requested_by is not None:
                texts["comment_result"] = pr_comment.titled(*state)
        else:
            texts, last = self._checked_comments(event, row)
            if saved.parent.is_dir():
                write_json(saved, {"last": last})
        # The run that the summary links. Without one, the job does not start a summary.
        if last is not None:
            texts["comment_run"] = last["run"]
            # For a commit pushed since the check started. In manual mode, nobody asked to check it yet.
            later = pr_comment.not_run("LATER_HEAD", "no check was requested", [], failed) if self.manual else None
            texts["comment_later"] = pr_comment.summary(*(later or pr_comment.PENDING), last)
        elif row is not None and row.get("conflicts"):
            texts["comment_run"] = os.environ.get("GITHUB_RUN_ID", "")
        delimiter = secrets.token_hex(16)
        with Path(output).open("a") as stream:
            for key, text in texts.items():
                stream.write(f"{key}<<{delimiter}\n{text}\n{delimiter}\n")


def _append(variable: str, text: str) -> None:
    path = os.environ.get(variable)
    if path:
        with Path(path).open("a") as stream:
            stream.write(text)


def authorize_comment(event_name: str | None, event_path: Path | None, branch: str | None) -> int:
    """The workflow's authorize job: it has a read-only token and no checkout, and starts no check."""
    try:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        repository = os.environ.get("GITHUB_REPOSITORY")
        if event_name != "issue_comment" or event_path is None:
            raise ValueError("--authorize handles an issue_comment event")
        if not token or not repository:
            raise ValueError("--authorize needs GH_TOKEN and GITHUB_REPOSITORY")
        if not branch:
            raise ValueError("--authorize needs --branch, the branch that Specular CI checks")
        result = ci_request.authorize(read_json(event_path), repository, branch, ci_request.github_get(token))
    except (OSError, ValueError, CIError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        _append("GITHUB_STEP_SUMMARY", f"# Specular CI\n\nError: {html.escape(str(error))}\n")
        return 1
    if isinstance(result, str):
        print(f"Not run: {result}")
        _append("GITHUB_STEP_SUMMARY", f"# Specular CI\n\nNot run: {html.escape(result)}\n")
        return 0
    print(f"Check requested by @{result.requested_by} at {result.head}")
    _append("GITHUB_OUTPUT", f"head={result.head}\nbranch={result.branch}\nrequested_by={result.requested_by}\n")
    if result.feedback_base:
        _append("GITHUB_OUTPUT", f"feedback_base={result.feedback_base}\n")
    return 0


def find_merged_pr(event_name: str | None, event_path: Path | None) -> int:
    """The workflow's merged-pr job: it has a read-only token and no checkout, and starts no check.

    If it fails, the check job still runs and finds a PR result by the merged files.
    """
    try:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        repository = os.environ.get("GITHUB_REPOSITORY")
        if event_name != "push" or event_path is None:
            raise ValueError("--find-merged-pr handles a push event")
        if not token or not repository:
            raise ValueError("--find-merged-pr needs GH_TOKEN and GITHUB_REPOSITORY")
        result = ci_request.merged_pr(read_json(event_path), repository, ci_request.github_get(token))
    except (OSError, ValueError, CIError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        _append("GITHUB_STEP_SUMMARY", f"# Specular CI\n\nCannot find the merged PR: {html.escape(str(error))}\n")
        return 1
    if isinstance(result, str):
        print(f"No merged PR: {result}")
        return 0
    print(f"Merged PR: {result}")
    _append("GITHUB_OUTPUT", f"merged_pr={result}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    rename_check.exit_on_legacy_settings()
    exit_on_invalid_switches()
    parser = argparse.ArgumentParser(
        prog="specular ci", description="Handle a GitHub event using the incremental CI workflow"
    )
    parser.add_argument("--ci-dir", type=Path)
    parser.add_argument("--artifact", type=Path)
    parser.add_argument("--reports-dir", type=Path)
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME"))
    parser.add_argument("--event-path", type=Path, default=os.environ.get("GITHUB_EVENT_PATH"))
    parser.add_argument("--force", action="store_true", help="Explicitly rerun a manual task")
    parser.add_argument(
        "--branch",
        help="The branch Specular CI checks: of a scheduled or Run workflow check, or that a comment's PR must target",
    )
    parser.add_argument("--revision", help="Specific revision on the branch for a manual dispatch")
    parser.add_argument("--resume-run-id", help="Resume a saved GitHub check by its Specular run ID (manual dispatch)")
    parser.add_argument(
        "--authorize",
        action="store_true",
        help="Decide whether a PR comment asks for a check (with GH_TOKEN); write the request to GITHUB_OUTPUT",
    )
    parser.add_argument("--requested-head", help="PR head that `--authorize` accepted for a comment event")
    parser.add_argument("--requested-branch", help="Target branch of that PR")
    parser.add_argument("--requested-by", help="GitHub user who asked for the check")
    parser.add_argument("--requested-base", help="Target commit authorized for feedback on a PR check")
    parser.add_argument("--cost-limit", help="New cost limit in USD for the resumed check, or none")
    parser.add_argument(
        "--find-merged-pr",
        action="store_true",
        help="Find the PR that a push merged (with GH_TOKEN); write its number to GITHUB_OUTPUT",
    )
    parser.add_argument("--merged-pr", type=int, help="PR that `--find-merged-pr` found for a push event")
    args, options = parser.parse_known_args(argv)
    if args.authorize:
        return authorize_comment(args.event_name, args.event_path, args.branch)
    if args.find_merged_pr:
        return find_merged_pr(args.event_name, args.event_path)
    if args.ci_dir is None or args.artifact is None or args.reports_dir is None:
        parser.error("--ci-dir, --artifact and --reports-dir are required")
    runner = GitHubCI(args.ci_dir, args.artifact, args.reports_dir, options)
    error: str | None = None
    code = 1
    event: Event | None = None
    report_safe = False
    try:
        runner.validate_reports()
        report_safe = True
        if not args.event_name or args.event_path is None:
            raise CIError("GITHUB_EVENT_NAME and GITHUB_EVENT_PATH are required")
        payload = read_json(args.event_path)
        requested = (args.requested_head, args.requested_branch, args.requested_by)
        if args.event_name == "issue_comment":
            if not all(requested):
                raise CIError("a comment event needs --requested-head, --requested-branch and --requested-by")
            assert args.requested_head and args.requested_branch and args.requested_by
            line = ci_request.command(str(mapping(payload.get("comment")).get("body") or ""))
            if not args.requested_base and line != ci_request.COMMAND:
                raise CIError("only /specular run can start a requested check")
            event = Event.requested(
                payload, dict(os.environ), args.requested_head, args.requested_branch, args.requested_by
            )
        elif any(requested) or args.requested_base:
            raise CIError("--requested-head, --requested-branch and --requested-by are only for a comment event")
        else:
            event = Event.parse(args.event_name, payload, dict(os.environ))
        if args.branch and event is not None:
            if args.event_name not in {"schedule", "workflow_dispatch"} and args.branch != event.branch:
                raise CIError("configured branch does not match the source event")
            event = replace(event, branch=args.branch)
        if args.merged_pr is not None and event is not None:
            if args.event_name != "push" or args.merged_pr <= 0:
                raise CIError("--merged-pr needs a push event and a PR number")
            event = replace(event, merged_pr=args.merged_pr)
        if args.force and args.event_name != "workflow_dispatch":
            raise CIError("--force is only available for an explicit manual dispatch")
        if args.revision and (args.event_name != "workflow_dispatch" or args.revision.startswith("-")):
            raise CIError("--revision requires a manual dispatch and a valid Git revision")
        if args.resume_run_id is not None:
            if args.event_name != "workflow_dispatch":
                raise CIError("--resume-run-id is only available for a manual dispatch")
            if args.force or args.revision is not None or options:
                raise CIError("--resume-run-id cannot be combined with --force, --revision, or incremental run options")
        if args.cost_limit is not None:
            if args.resume_run_id is None:
                raise CIError(f"--cost-limit requires --resume-run-id; set the limit of new checks in {ci_config.FILE}")
            update_workflow.check_cost_limit(args.cost_limit)
        if event is None:
            print("Event skipped: no authorized source update to execute")
            runner.rows.append(
                {"commit": "-", "status": "skipped (external fork or irrelevant event)", "complete": False}
            )
            code = 0
        elif args.requested_base:
            code = runner.ignore(event, sha(args.requested_base), payload)
        elif args.resume_run_id is not None:
            code = runner.resume(event, args.resume_run_id, args.cost_limit)
        else:
            code = runner.process(event, force=args.force, revision=args.revision)
    except (OSError, ValueError, CIError, ci_init.CIInitError, resumelib.ResumeError) as exc:
        error = str(exc)
        print(f"ERROR: {error}", file=sys.stderr)
    finally:
        try:
            if report_safe:
                runner.report(error)
        except (OSError, ValueError, CIError) as exc:
            print(f"ERROR: could not publish CI report: {exc}", file=sys.stderr)
            code = 1
        runner.write_status_outputs()
        try:
            if not args.requested_base or runner.rows:
                runner.comment(event)
        except (OSError, ValueError, CIError) as exc:
            print(f"ERROR: could not write the PR comment: {exc}", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
