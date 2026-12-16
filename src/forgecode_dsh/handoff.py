"""Bind a team review to the exact Python snapshot seen by the foreground host."""

import hashlib
import stat
from pathlib import Path

from .project import snapshot


def fingerprint(base: Path) -> str:
    """Hash sorted relative paths, permission bits and bytes independent of checkout location."""
    digest = hashlib.sha256()
    for name, data in sorted(snapshot(base).items()):
        mode = stat.S_IMODE((base / name).stat().st_mode)
        digest.update(name.encode() + b"\0" + mode.to_bytes(2) + hashlib.sha256(data).digest())
    return digest.hexdigest()


def review_plan(
    job_id: str, base: Path, *, sample: bool, commit: str, src_layout: bool, working_tree: bool
) -> str:
    """Recheck compatibility before pytest runs. Only the lead's text crosses into repair."""
    from .jobs import read_review

    review = read_review(job_id)
    if (
        review.get("sample") is not sample
        or review.get("commit") != commit
        or review.get("src_layout") is not src_layout
        or review.get("working_tree") is not working_tree
        or review.get("fingerprint") != fingerprint(base)
    ):
        raise ValueError(
            "Review job does not match this repair snapshot or mode. Start a fresh review."
        )
    plan = review.get("plan")
    if not isinstance(plan, str) or not plan.strip():
        raise ValueError("Expected a nonempty review plan.")
    return plan
