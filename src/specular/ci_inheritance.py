"""Reuse completed PR results when the merged source and check inputs match."""

from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from typing import Any

from specular import ci_init, update_workflow
from specular.ci_store import CIError, CIStore, git, read_json, write_json


def result_key(base: str, tree: str, configuration: str) -> str:
    return hashlib.sha256(json.dumps([base, tree, configuration]).encode()).hexdigest()


def matches_source(store: CIStore, checked: dict[str, Any], tree: str, configuration: str) -> bool:
    """Match the frozen, pre-instrumentation source, not just its original HEAD."""
    return (
        checked.get("verdict") in ("PASS", "WARNING", "FAIL")
        and checked.get("source_tree") == tree
        and checked.get("check_key") == configuration
        and checked.get("dirty") is False
        and git(store.path(checked["source"]), "rev-parse", f"{checked['snapshot_commit']}^{{tree}}") == tree
    )


def register_candidate(store: CIStore, token: str) -> None:
    candidate = store.snapshot(token)
    configuration = candidate.get("check_key")
    if not configuration or candidate.get("dirty") is not False:
        return
    directory = ci_init._directory(store.root, ".github-ci/candidates")
    key = result_key(candidate["previous"], candidate["source_tree"], configuration)
    write_json(directory / f"{key}.json", {"snapshot": token})


def reviewed_verdict(store: CIStore, run_id: str, original: str, *, snapshot: str | None = None) -> str:
    """Feedback changes a PR verdict, not the immutable model that was checked."""
    path = store.path(f"runs/{run_id}/ci-result.json")
    if not path.is_file():
        return original
    receipt = read_json(path)
    if (
        receipt.get("feedback")
        and receipt.get("run_id") == run_id
        and receipt.get("candidate") is True
        and (snapshot is None or receipt.get("snapshot") == snapshot)
    ):
        if receipt.get("complete") is False and receipt.get("verdict") == "INCOMPLETE":
            return "INCOMPLETE"
        if receipt.get("complete") is True and receipt.get("verdict") in ("FAIL", "WARNING", "PASS"):
            return str(receipt["verdict"])
    return original


def candidate_for(store: CIStore, current: dict[str, Any], tree: str, configuration: str) -> dict[str, Any] | None:
    key = result_key(current["token"], tree, configuration)
    path = store.path(f".github-ci/candidates/{key}.json")
    if not path.exists():
        return None
    candidate = store.snapshot(read_json(path)["snapshot"])
    if (candidate.get("previous"), candidate.get("source_tree"), candidate.get("check_key")) != (
        current["token"],
        tree,
        configuration,
    ):
        raise CIError("candidate index does not match its immutable check inputs")
    if not matches_source(store, candidate, tree, configuration):
        return None
    if (candidate.get("revisions") or {}).get("pr") is not None:
        candidate["verdict"] = reviewed_verdict(
            store, candidate["run_id"], candidate["verdict"], snapshot=candidate["token"]
        )
        if candidate["verdict"] == "INCOMPLETE":
            return None  # A dismissal cannot make an unfinished check safe to inherit.
    return candidate


def inherit(store: CIStore, source: Path, commit: str, configuration: str | None) -> dict[str, Any] | None:
    """Caller holds the ordinary CI store lease; no Agent or TLC is launched."""
    if configuration is None:
        return None
    current = store.current()
    tree = git(source, "rev-parse", f"{commit}^{{tree}}")
    from_current = matches_source(store, current, tree, configuration)
    if from_current:
        candidate = current
    else:
        found = candidate_for(store, current, tree, configuration)
        if found is None:
            return None
        candidate = found
    git(source, "merge-base", "--is-ancestor", current["source_commit"], commit)
    if from_current and current["source_commit"] == commit:
        return {**current, "reuse_kind": "current"}
    revisions = candidate.get("revisions")
    if not from_current and revisions is not None and revisions["pr"] is not None:
        # The bug history keeps an unmerged PR's findings apart from the branch's until the merge is recorded.
        # Unless it lets the branch reuse the PR result, check the merged code.
        try:
            reusable = update_workflow.record_merge(store.root, update_workflow.Revisions(**revisions), tree)
        except CIError as error:
            print(f"Not reusing the PR result: {error}")
            return None
        if not reusable:
            print("Not reusing the PR result: the update workflow asks for a check of the merged code")
            return None
    destination = ci_init._directory(store.root, f"inheritances/{secrets.token_hex(16)}")
    inputs = {
        **candidate,
        "previous": current["token"],
        "artifact": str(source),
        "source_commit": commit,
        "checked_source_commit": candidate.get("checked_source_commit", candidate["source_commit"]),
        "evidence_run_id": candidate.get("evidence_run_id", candidate["run_id"]),
        "revisions": None,
    }
    store.publish(destination, Path(candidate["model_path"]), inputs)
    return {**store.current(), "reuse_kind": "current" if from_current else "candidate"}
