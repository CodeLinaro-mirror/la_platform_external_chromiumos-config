# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Shared local git metadata and commit trailer helpers for presubmits."""

from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import pathlib
import re
import subprocess


# Local git metadata, log, and cat-file reads operate on local packfiles and
# finish in milliseconds; 5s bounds stalled filesystem reads without slowing
# uploads or CQ presubmits.
_GIT_TIMEOUT_SECONDS = 5

_REMOTE_REF_PREFIX = "refs/remotes/"
_MANIFEST_REMOTE_NAME = "m"

# Matches Git trailer / Gerrit footer lines ('Key: value') in a commit footer.
_GIT_FOOTER_LINE_RE = re.compile(
    r"^(?P<key>[A-Za-z0-9-]+):[ \t]*(?P<value>.*)$"
)
_PARAGRAPH_SPLIT_RE = re.compile(r"\r?\n[ \t]*\r?\n")


@dataclasses.dataclass(frozen=True)
class RemoteBranch:
    """Git remote name and upstream branch name without refs/remotes/ prefix.

    Attributes:
        remote_name: Configured git remote name (e.g. "cros-internal").
        branch_name: Branch name on that remote (e.g. "main").
    """

    remote_name: str
    branch_name: str

    @property
    def tracking_ref(self) -> str:
        """Returns the full refs/remotes/<remote>/<branch> ref name."""
        return f"{_REMOTE_REF_PREFIX}{self.remote_name}/{self.branch_name}"


def run_git_stdout(
    repo_root: pathlib.Path,
    arguments: Sequence[str],
    *,
    strip: bool = True,
) -> str | None:
    """Runs a read-only git command in repo_root and returns its stdout.

    Args:
        repo_root: Root directory of the git repository.
        arguments: Subcommand and flags passed to git.
        strip: When True, strips leading and trailing whitespace from stdout.

    Returns:
        Stdout string on success, or None if git fails or times out.
    """
    try:
        completed = subprocess.run(
            ["git", *arguments],
            cwd=repo_root,
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if strip:
        return completed.stdout.strip()
    return completed.stdout


def resolve_git_base_revision(
    repo_root: pathlib.Path, upstream_ref: str = "@{u}"
) -> str:
    """Returns merge-base with upstream_ref, or HEAD~1 fallback.

    Args:
        repo_root: Root directory of the git repository.
        upstream_ref: Git ref for the upstream target branch (defaults to
            '@{u}').

    Returns:
        Merge-base commit SHA when resolvable, otherwise 'HEAD~1'.
    """
    return (
        run_git_stdout(repo_root, ("merge-base", "HEAD", upstream_ref))
        or "HEAD~1"
    )


def read_commit_messages_since_base(
    repo_root: pathlib.Path,
    upstream_ref: str = "@{u}",
    *,
    exclude_merges: bool = False,
) -> tuple[str, ...] | None:
    """Returns individual commit messages in <base>..HEAD, or None on git error.

    Args:
        repo_root: Root directory of the git repository being checked.
        upstream_ref: Git ref for resolving the base commit (defaults to
            '@{u}').
        exclude_merges: When True, passes '--no-merges' to git log so synthetic
            CQ merge commits do not mask merged CL commits.

    Returns:
        Tuple of commit message strings from newest to oldest, or None when git
        history is unavailable (for example, outside a git checkout).
    """
    base_revision = resolve_git_base_revision(
        repo_root, upstream_ref=upstream_ref
    )
    log_arguments = ["log", "--format=%B%x00"]
    if exclude_merges:
        log_arguments.append("--no-merges")
    log_arguments.append(f"{base_revision}..HEAD")
    raw_log = run_git_stdout(repo_root, log_arguments, strip=False)
    if raw_log is None:
        return None
    if "\x00" in raw_log:
        return tuple(message.strip() for message in raw_log.split("\x00")[:-1])
    stripped = raw_log.strip()
    return (stripped,) if stripped else ()


def extract_commit_footer_values(
    commit_message: str, footer_name: str
) -> tuple[str, ...]:
    """Extracts non-empty trailer values for footer_name from one commit.

    Parses only the final paragraph of commit_message so body text mentioning a
    footer name does not match as a trailer.

    Args:
        commit_message: Full git commit message for a single commit.
        footer_name: Case-insensitive trailer key to look up.

    Returns:
        Tuple of stripped non-empty values for footer_name in the commit's
        trailer block, or an empty tuple if absent.
    """
    paragraphs = [
        paragraph.strip()
        for paragraph in _PARAGRAPH_SPLIT_RE.split(commit_message.strip())
        if paragraph.strip()
    ]
    if len(paragraphs) < 2:
        return ()
    target_key = footer_name.lower()
    values: list[str] = []
    for raw_line in paragraphs[-1].splitlines():
        footer_match = _GIT_FOOTER_LINE_RE.fullmatch(raw_line.strip())
        if footer_match is None:
            continue
        if footer_match.group("key").lower() == target_key:
            cleaned_value = footer_match.group("value").strip()
            if cleaned_value:
                values.append(cleaned_value)
    return tuple(values)


def _parse_remote_tracking_ref(ref_name: str) -> RemoteBranch | None:
    """Parses 'refs/remotes/<remote>/<branch>' into a RemoteBranch.

    Excludes repo manifest meta-refs ('refs/remotes/m/*') and symbolic remote
    HEAD aliases ('refs/remotes/*/HEAD').

    Args:
        ref_name: Full git ref name.

    Returns:
        Parsed RemoteBranch, or None if ref_name is not a branch tracking ref.
    """
    cleaned = ref_name.strip()
    if not cleaned.startswith(_REMOTE_REF_PREFIX):
        return None
    remainder = cleaned.removeprefix(_REMOTE_REF_PREFIX)
    if "/" not in remainder:
        return None
    remote_name, branch_name = remainder.split("/", 1)
    if (
        not remote_name
        or not branch_name
        or remote_name == _MANIFEST_REMOTE_NAME
        or branch_name == "HEAD"
    ):
        return None
    return RemoteBranch(remote_name=remote_name, branch_name=branch_name)


def _resolve_unique_remote_branch(
    raw_refs_output: str | None,
) -> RemoteBranch | None:
    """Returns the unique RemoteBranch parsed from git for-each-ref output.

    Args:
        raw_refs_output: Newline-delimited git ref output, or None on git error.

    Returns:
        Unique RemoteBranch when exactly one valid tracking ref is present,
        otherwise None.
    """
    if not raw_refs_output:
        return None
    candidates: set[RemoteBranch] = set()
    for line in raw_refs_output.splitlines():
        parsed = _parse_remote_tracking_ref(line)
        if parsed is not None:
            candidates.add(parsed)
    if len(candidates) != 1:
        return None
    return next(iter(candidates))


def _resolve_detached_remote_branch(
    repo_root: pathlib.Path,
) -> RemoteBranch | None:
    """Infers a unique upstream remote branch on detached-HEAD checkouts.

    Checks two unambiguous sources without guessing across multi-branch
    cherry-picks:
    1. A single remote-tracking branch pointing directly at HEAD~1.
    2. A single repo manifest symbolic ref under refs/remotes/m/ that is an
       ancestor of HEAD.

    Args:
        repo_root: Root directory of the git repository.

    Returns:
        Unique RemoteBranch when safely inferable, otherwise None.
    """
    parent_refs = run_git_stdout(
        repo_root,
        (
            "for-each-ref",
            "--points-at=HEAD~1",
            "--format=%(refname)",
            _REMOTE_REF_PREFIX,
        ),
    )
    parent_branch = _resolve_unique_remote_branch(parent_refs)
    if parent_branch is not None:
        return parent_branch

    manifest_symrefs = run_git_stdout(
        repo_root,
        (
            "for-each-ref",
            "--format=%(symref)",
            f"{_REMOTE_REF_PREFIX}{_MANIFEST_REMOTE_NAME}/",
        ),
    )
    manifest_branch = _resolve_unique_remote_branch(manifest_symrefs)
    if manifest_branch is None:
        return None
    if (
        run_git_stdout(
            repo_root,
            (
                "merge-base",
                "--is-ancestor",
                manifest_branch.tracking_ref,
                "HEAD",
            ),
        )
        is None
    ):
        return None
    return manifest_branch


def resolve_upstream_remote_branch(
    repo_root: pathlib.Path,
) -> RemoteBranch | None:
    """Resolves the upstream remote and branch from @{u}, if configured.

    Uses '--symbolic-full-name' without '--abbrev-ref' so local stacked
    branches containing '/' (refs/heads/*) and manifest meta-refs
    (refs/remotes/m/*) are not misidentified as remote tracking branches.

    Args:
        repo_root: Root directory of the git repository.

    Returns:
        Resolved RemoteBranch when @{u} points to a remote tracking branch,
        otherwise None.
    """
    upstream_ref = run_git_stdout(
        repo_root, ("rev-parse", "--symbolic-full-name", "@{u}")
    )
    if not upstream_ref:
        return None
    return _parse_remote_tracking_ref(upstream_ref)


def resolve_tracking_remote_and_branch(
    repo_root: pathlib.Path,
) -> RemoteBranch | None:
    """Resolves the upstream remote and branch for tracking or detached HEAD.

    Args:
        repo_root: Root directory of the git repository.

    Returns:
        Resolved RemoteBranch, or None when neither @{u} nor detached-HEAD
        inference yields a unique upstream branch.
    """
    upstream_branch = resolve_upstream_remote_branch(repo_root)
    if upstream_branch is not None:
        return upstream_branch
    return _resolve_detached_remote_branch(repo_root)


def read_remote_url(repo_root: pathlib.Path, remote_name: str) -> str | None:
    """Returns the configured git URL for remote_name, or None when unset.

    Args:
        repo_root: Root directory of the git repository.
        remote_name: Configured git remote name.

    Returns:
        Stripped remote URL string, or None on git error or missing config.
    """
    return (
        run_git_stdout(
            repo_root, ("config", "--get", f"remote.{remote_name}.url")
        )
        or None
    )


def read_all_remote_urls(repo_root: pathlib.Path) -> tuple[str, ...]:
    """Returns configured URLs for all git remotes in repo_root.

    Args:
        repo_root: Root directory of the git repository.

    Returns:
        Tuple of non-empty remote URL strings, or empty tuple if unavailable.
    """
    remotes_output = run_git_stdout(repo_root, ("remote",))
    if not remotes_output:
        return ()
    remote_urls: list[str] = []
    for raw_remote_name in remotes_output.splitlines():
        remote_name = raw_remote_name.strip()
        if not remote_name:
            continue
        remote_url = read_remote_url(repo_root, remote_name)
        if remote_url:
            remote_urls.append(remote_url)
    return tuple(remote_urls)
