# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Gerrit REST client checking Firmware-Block-Override votes for presubmits."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
from http import client as http_client
import io
import json
import os
import pathlib
import re
import subprocess
import types
from typing import Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from presubmit.firmware import bad_firmware_git


OVERRIDE_LABEL = "Firmware-Block-Override"

# Set by ChromeOS presubmit recipes (local_manifest_presubmit.py and
# presubmit_tests.py) scoped to CLs matching the checked-out (project, branch).
# _check_explicit_targets also filters by the current repository's (host,
# project) as defense-in-depth if another caller includes Cq-Depend CLs.
GERRIT_CHANGES_ENV = "CROS_PRESUBMIT_GERRIT_CHANGES"

_GERRIT_SCOPE = "https://www.googleapis.com/auth/gerritcodereview"
_SKIP_NETWORK_ENV = "PRESUBMIT_SKIP_NETWORK"
_GERRIT_XSSI_PREFIX = ")]}'"

# Allow only canonical *.googlesource.com review hosts so environment variables
# or git remotes cannot redirect OAuth2 bearer tokens to untrusted hosts or
# hit HTTP 302 redirects from *.git.corp.google.com aliases.
_ALLOWED_GERRIT_HOSTS = frozenset(
    {
        "chrome-internal-review.googlesource.com",
        "chromium-review.googlesource.com",
    }
)

# Maps GoB git fetch hosts (HTTPS, corp, or SSO/RPC aliases) and corp review
# hosts (which return HTTP 302 to *.googlesource.com) to canonical review hosts.
_REVIEW_HOST_BY_GIT_HOST = types.MappingProxyType(
    {
        "chrome-internal.googlesource.com": (
            "chrome-internal-review.googlesource.com"
        ),
        "chromium.googlesource.com": "chromium-review.googlesource.com",
        "chrome-internal.git.corp.google.com": (
            "chrome-internal-review.googlesource.com"
        ),
        "chrome-internal-review.git.corp.google.com": (
            "chrome-internal-review.googlesource.com"
        ),
        "chromium.git.corp.google.com": "chromium-review.googlesource.com",
        "chromium-review.git.corp.google.com": (
            "chromium-review.googlesource.com"
        ),
        "chrome-internal": "chrome-internal-review.googlesource.com",
        "chromium": "chromium-review.googlesource.com",
    }
)

# Matches '<host>/<change>[/<patchset>]' entries in GERRIT_CHANGES_ENV.
_CHANGE_SPEC_RE = re.compile(
    r"^(?P<host>[a-zA-Z0-9.-]+)/(?P<change>\d+)(?:/(?P<patchset>\d+))?$"
)

# Matches https://, sso://, or rpc:// git remote URLs pointing to GoB.
_GIT_REMOTE_URL_RE = re.compile(
    r"^(?P<scheme>https|sso|rpc)://(?P<host>[^/]+)/"
    r"(?P<project>.+?)(?:\.git)?/?$",
    re.IGNORECASE,
)

# Matches Gerrit Change-Id footers (uppercase 'I' followed by 40 hex chars).
_CHANGE_ID_RE = re.compile(r"^I[0-9a-fA-F]{40}$")

# Matches bad_firmware_spanner.py token timeout so cold LUCI local_auth
# exchanges succeed without stalling presubmits.
_TOKEN_TIMEOUT_SECONDS = 10

# Single-CL Gerrit REST lookups normally complete in <1s; 15s bounds stalled
# network requests during CQ presubmits.
_GERRIT_HTTP_TIMEOUT_SECONDS = 15


class GerritAccessUnavailableError(OSError):
    """Raised when Gerrit credentials, permissions, or network fail."""


class _NoRedirectHandler(urllib_request.HTTPRedirectHandler):
    """Blocks HTTP 30x redirects so OAuth2 bearer tokens never leave Gerrit."""

    def http_error_302(  # pylint: disable=too-many-arguments
        self,
        req: urllib_request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> None:
        """Rejects every HTTP redirect without parsing untrusted Location.

        Args:
            req: Original HTTP request being redirected.
            fp: Open response body stream left open by urllib.
            code: HTTP 30x status code.
            msg: HTTP status reason string.
            headers: HTTP response headers.

        Raises:
            urllib_error.HTTPError: Unconditionally, refusing every redirect.
        """
        del msg
        if fp is not None:
            fp.close()
        raise urllib_error.HTTPError(
            req.full_url,
            code,
            f"Refused HTTP {code} redirect while querying Gerrit",
            headers,
            io.BytesIO(b""),
        )

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


_NO_REDIRECT_OPENER = urllib_request.build_opener(_NoRedirectHandler)


@dataclasses.dataclass(frozen=True)
class GerritChangeTarget:
    """Identifies one Gerrit CL and optional patchset under presubmit check.

    Attributes:
        host: Allow-listed Gerrit review hostname.
        change_number: Numeric Gerrit CL number.
        patchset: Expected numeric patchset, or None when unspecified.
    """

    host: str
    change_number: int
    patchset: int | None = None


@dataclasses.dataclass(frozen=True)
class OverrideLabelCheck:
    """Result of checking a Gerrit override label vote for a change.

    Attributes:
        approved: True only when all target CLs carry a positive override vote
            without negative vetoes on the expected patchset.
        error_message: Non-empty diagnostic string when Gerrit could not be
            verified (fail-closed).
    """

    approved: bool = False
    error_message: str = ""


@dataclasses.dataclass(frozen=True)
class _RepoGerritRemote:
    """Canonical Gerrit review host and project parsed from a git remote URL.

    Attributes:
        host: Allow-listed Gerrit review hostname.
        project: Repository path on Gerrit (e.g. "chromeos/firmware-config").
    """

    host: str
    project: str


@dataclasses.dataclass(frozen=True)
class _RepoGerritContext:
    """Gerrit review host, project, and target branch inferred from git.

    Attributes:
        host: Allow-listed Gerrit review hostname.
        project: Repository path on Gerrit (e.g. "chromeos/firmware-config").
        branch: Target branch name without refs/heads/ prefix.
        upstream_ref: Full remote-tracking ref for resolving local commits.
    """

    host: str
    project: str
    branch: str
    upstream_ref: str


@dataclasses.dataclass(frozen=True)
class _ChangeIdLookup:
    """Resolved Change-Ids or diagnostic error for fallback Gerrit queries.

    Attributes:
        change_ids: Non-empty tuple of validated Change-Id values on success.
        error_message: Non-empty diagnostic string when resolution failed.
    """

    change_ids: tuple[str, ...] = ()
    error_message: str = ""


@dataclasses.dataclass(frozen=True)
class _TargetVerification:
    """Verification result for one GerritChangeTarget from the env var.

    Attributes:
        matched_repo: True when the target belongs to the current repository
            (or when repository filtering could not be determined).
        approved: True when the target passed patchset and label verification.
        error_message: Non-empty diagnostic string on malformed responses or
            patchset mismatch.
    """

    matched_repo: bool
    approved: bool = False
    error_message: str = ""


def parse_gerrit_changes_env(raw_value: str) -> tuple[GerritChangeTarget, ...]:
    """Parses comma-separated '<host>/<change>[/<patchset>]' change targets.

    ChromeOS recipes (local_manifest_presubmit.py and presubmit_tests.py)
    populate CROS_PRESUBMIT_GERRIT_CHANGES with CLs matching the checked-out
    (project, branch). Corp review aliases (*.git.corp.google.com) are
    normalized to canonical *.googlesource.com hosts.

    Args:
        raw_value: Raw value of CROS_PRESUBMIT_GERRIT_CHANGES.

    Returns:
        Tuple of validated GerritChangeTarget objects.

    Raises:
        ValueError: When any entry is malformed, has a non-positive ID, or
            references a Gerrit host outside _ALLOWED_GERRIT_HOSTS.
    """
    targets: list[GerritChangeTarget] = []
    for raw_entry in raw_value.split(","):
        cleaned = raw_entry.strip()
        if not cleaned:
            continue
        spec_match = _CHANGE_SPEC_RE.fullmatch(cleaned)
        if spec_match is None:
            raise ValueError(f"Malformed Gerrit change spec: {cleaned!r}")
        raw_host = spec_match.group("host").lower()
        host = _REVIEW_HOST_BY_GIT_HOST.get(raw_host, raw_host)
        if host not in _ALLOWED_GERRIT_HOSTS:
            raise ValueError(f"Disallowed Gerrit host: {raw_host!r}")
        change_number = int(spec_match.group("change"))
        if change_number <= 0:
            raise ValueError(f"Invalid Gerrit change number: {change_number}")
        raw_patchset = spec_match.group("patchset")
        patchset = int(raw_patchset) if raw_patchset is not None else None
        if patchset is not None and patchset <= 0:
            raise ValueError(f"Invalid Gerrit patchset: {patchset}")
        targets.append(
            GerritChangeTarget(
                host=host,
                change_number=change_number,
                patchset=patchset,
            )
        )
    if not targets:
        raise ValueError("Gerrit change spec list is empty")
    return tuple(targets)


def _fetch_gerrit_access_token() -> str:
    """Mints a Gerrit OAuth2 access token via luci-auth.

    Returns:
        Non-empty OAuth2 bearer token string.

    Raises:
        GerritAccessUnavailableError: If luci-auth fails or returns empty text.
    """
    try:
        completed = subprocess.run(
            [
                "luci-auth",
                "token",
                "-scopes",
                _GERRIT_SCOPE,
            ],
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TOKEN_TIMEOUT_SECONDS,
        )
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip() or str(error)
        raise GerritAccessUnavailableError(detail) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise GerritAccessUnavailableError(str(error)) from error
    access_token = completed.stdout.strip()
    if not access_token:
        raise GerritAccessUnavailableError("luci-auth returned an empty token")
    if any(character.isspace() for character in access_token):
        raise GerritAccessUnavailableError(
            "luci-auth returned a malformed token"
        )
    return access_token


def _fetch_gerrit_json(endpoint_url: str, access_token: str) -> Any:
    """Fetches and decodes a Gerrit REST JSON response.

    Args:
        endpoint_url: Full HTTPS Gerrit REST endpoint URL.
        access_token: OAuth2 bearer token for Authorization header.

    Returns:
        Decoded JSON value after stripping Gerrit's XSSI prefix.

    Raises:
        GerritAccessUnavailableError: On HTTP, network, or JSON parse failure.
    """
    http_request = urllib_request.Request(
        endpoint_url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with _NO_REDIRECT_OPENER.open(
            http_request, timeout=_GERRIT_HTTP_TIMEOUT_SECONDS
        ) as response:
            raw_body = response.read().decode("utf-8")
    except urllib_error.HTTPError as http_error:
        try:
            try:
                error_body = http_error.read().decode(
                    "utf-8", errors="replace"
                ).strip() or str(http_error.reason)
            except (OSError, http_client.HTTPException):
                error_body = str(http_error.reason)
        finally:
            http_error.close()
        raise GerritAccessUnavailableError(
            f"Gerrit HTTP {http_error.code}: {error_body}"
        ) from http_error
    except (
        OSError,
        http_client.HTTPException,
        UnicodeError,
    ) as network_error:
        raise GerritAccessUnavailableError(
            f"Gerrit request failed: {network_error}"
        ) from network_error

    trimmed_body = raw_body.lstrip()
    if trimmed_body.startswith(_GERRIT_XSSI_PREFIX):
        trimmed_body = trimmed_body[len(_GERRIT_XSSI_PREFIX) :]
    try:
        return json.loads(trimmed_body)
    except ValueError as parse_error:
        raise GerritAccessUnavailableError(
            f"Gerrit returned invalid JSON: {parse_error}"
        ) from parse_error


def _matches_expected_patchset(
    change_detail: Mapping[str, Any], expected_patchset: int | None
) -> bool:
    """Returns True when change_detail matches expected_patchset (or unset).

    Args:
        change_detail: Decoded Gerrit ChangeInfo mapping.
        expected_patchset: Required current patchset number, or None to skip
            patchset matching.

    Returns:
        True if expected_patchset is None or matches current_revision's number.
    """
    if expected_patchset is None:
        return True
    current_revision = change_detail.get("current_revision")
    revisions_by_sha = change_detail.get("revisions")
    if not isinstance(current_revision, str) or not isinstance(
        revisions_by_sha, Mapping
    ):
        return False
    revision_info = revisions_by_sha.get(current_revision)
    if not isinstance(revision_info, Mapping):
        return False
    raw_number = revision_info.get("_number")
    return (
        not isinstance(raw_number, bool)
        and isinstance(raw_number, int)
        and raw_number == expected_patchset
    )


def _extract_vote_entries(
    label_info: Mapping[str, Any],
) -> Sequence[Mapping[str, Any]] | None:
    """Returns Gerrit label vote entries, or None when malformed.

    Args:
        label_info: Decoded Gerrit LabelInfo mapping.

    Returns:
        Sequence of vote entry mappings (empty tuple when 'all' is absent), or
        None when 'all' is not a valid sequence of mappings.
    """
    vote_entries = label_info.get("all")
    if vote_entries is None:
        return ()
    if not isinstance(vote_entries, Sequence) or isinstance(
        vote_entries, (str, bytes)
    ):
        return None
    if any(not isinstance(entry, Mapping) for entry in vote_entries):
        return None
    return vote_entries


def _label_is_approved(
    change_detail: Mapping[str, Any],
    label_name: str,
    expected_patchset: int | None,
) -> bool:
    """Returns True when change_detail carries a positive vote on label_name.

    Args:
        change_detail: Decoded Gerrit ChangeInfo mapping.
        label_name: Gerrit label name to inspect.
        expected_patchset: Required current patchset number, or None to skip
            patchset matching.

    Returns:
        True when label_name has a positive vote on expected_patchset with no
        negative veto or rejection.
    """
    if not _matches_expected_patchset(change_detail, expected_patchset):
        return False
    label_info_by_name = change_detail.get("labels")
    if not isinstance(label_info_by_name, Mapping):
        return False
    label_info = label_info_by_name.get(label_name)
    if (
        not isinstance(label_info, Mapping)
        or label_info.get("rejected")
        or label_info.get("disliked")
    ):
        return False

    vote_entries = _extract_vote_entries(label_info)
    if vote_entries is None:
        return False
    has_positive_vote = bool(label_info.get("approved"))
    for vote_entry in vote_entries:
        raw_value = vote_entry.get("value")
        if isinstance(raw_value, bool) or not isinstance(raw_value, int):
            continue
        if raw_value < 0:
            return False
        if raw_value >= 1:
            has_positive_vote = True
    return has_positive_vote


def _parse_remote_url(remote_url: str) -> _RepoGerritRemote | None:
    """Parses a GoB remote URL into an allow-listed review host and project.

    Args:
        remote_url: Raw git remote URL string.

    Returns:
        Validated _RepoGerritRemote, or None if the URL does not point to an
        allow-listed GoB host with a non-empty project path.
    """
    url_match = _GIT_REMOTE_URL_RE.fullmatch(remote_url.strip())
    if url_match is None:
        return None
    raw_host = url_match.group("host").lower()
    review_host = _REVIEW_HOST_BY_GIT_HOST.get(raw_host, raw_host)
    if review_host not in _ALLOWED_GERRIT_HOSTS:
        return None
    project = url_match.group("project").strip("/")
    if url_match.group("scheme").lower() == "https" and project.startswith(
        "a/"
    ):
        project = project.removeprefix("a/").strip("/")
    if not project:
        return None
    return _RepoGerritRemote(host=review_host, project=project)


def _infer_repo_gerrit_remote(
    repo_root: pathlib.Path,
) -> _RepoGerritRemote | None:
    """Infers canonical Gerrit (host, project) for repo_root, even detached.

    Args:
        repo_root: Root directory of the git repository.

    Returns:
        Validated _RepoGerritRemote when uniquely identifiable, otherwise None.
    """
    upstream_branch = bad_firmware_git.resolve_upstream_remote_branch(repo_root)
    if upstream_branch is not None:
        remote_url = bad_firmware_git.read_remote_url(
            repo_root, upstream_branch.remote_name
        )
        if remote_url:
            parsed_upstream = _parse_remote_url(remote_url)
            if parsed_upstream is not None:
                return parsed_upstream

    parsed_remotes = {
        parsed
        for remote_url in bad_firmware_git.read_all_remote_urls(repo_root)
        if (parsed := _parse_remote_url(remote_url)) is not None
    }
    if len(parsed_remotes) != 1:
        return None
    return next(iter(parsed_remotes))


def _infer_repo_gerrit_context(
    repo_root: pathlib.Path,
) -> _RepoGerritContext | None:
    """Infers Gerrit host, project, and target branch from local git config.

    Args:
        repo_root: Root directory of the git repository.

    Returns:
        Validated _RepoGerritContext, or None when upstream tracking branch or
        allow-listed GoB remote cannot be determined.
    """
    remote_branch = bad_firmware_git.resolve_tracking_remote_and_branch(
        repo_root
    )
    if remote_branch is None:
        return None
    remote_url = bad_firmware_git.read_remote_url(
        repo_root, remote_branch.remote_name
    )
    if not remote_url:
        return None
    repo_remote = _parse_remote_url(remote_url)
    if repo_remote is None:
        return None
    return _RepoGerritContext(
        host=repo_remote.host,
        project=repo_remote.project,
        branch=remote_branch.branch_name,
        upstream_ref=remote_branch.tracking_ref,
    )


def _extract_commit_change_id(commit_message: str) -> str:
    """Returns a single validated Change-Id from one commit's trailer block.

    Args:
        commit_message: Full git commit message for a single commit.

    Returns:
        Unique validated Change-Id string, or empty string if missing or
        ambiguous.
    """
    distinct_change_ids = {
        value
        for value in bad_firmware_git.extract_commit_footer_values(
            commit_message, "Change-Id"
        )
        if _CHANGE_ID_RE.fullmatch(value)
    }
    if len(distinct_change_ids) != 1:
        return ""
    return next(iter(distinct_change_ids))


def _read_commit_change_ids(
    repo_root: pathlib.Path, upstream_ref: str = "@{u}"
) -> _ChangeIdLookup | None:
    """Reads per-commit Change-Ids across <base>..HEAD in repo_root.

    Args:
        repo_root: Root directory of the git repository.
        upstream_ref: Upstream ref passed to resolve the git base commit.

    Returns:
        _ChangeIdLookup containing unique Change-Ids or an error message, or
        None when git history is unavailable.
    """
    commit_messages = bad_firmware_git.read_commit_messages_since_base(
        repo_root, upstream_ref=upstream_ref, exclude_merges=True
    )
    if commit_messages is None:
        return None
    if not commit_messages:
        # Genuine merge-commit CLs have no non-merge commits in <base>..HEAD;
        # fall back to all commits so merge CLs with Change-Id still verify.
        commit_messages = bad_firmware_git.read_commit_messages_since_base(
            repo_root, upstream_ref=upstream_ref, exclude_merges=False
        )
        if commit_messages is None:
            return None
    if not commit_messages:
        return _ChangeIdLookup(
            error_message=(
                "No local commits found since base revision to look up Gerrit "
                "Change-Id"
            )
        )
    change_ids: list[str] = []
    for commit_message in commit_messages:
        commit_change_id = _extract_commit_change_id(commit_message)
        if not commit_change_id:
            return _ChangeIdLookup(
                error_message=(
                    "Local commit is missing a unique valid Change-Id footer"
                )
            )
        if commit_change_id not in change_ids:
            change_ids.append(commit_change_id)
    return _ChangeIdLookup(change_ids=tuple(change_ids))


def _extract_change_id(input_api: Any) -> str:
    """Returns a single validated Gerrit Change-Id footer, or '' if ambiguous.

    Args:
        input_api: depot_tools InputApi exposing commit footers.

    Returns:
        Unique validated Change-Id string, or empty string when absent or when
        multiple distinct Change-Id footers are present.
    """
    footers_by_key = input_api.change.GitFootersFromDescription()
    distinct_change_ids: set[str] = set()
    for key, values in footers_by_key.items():
        if key.lower() != "change-id" or not values:
            continue
        for raw_value in values:
            candidate = str(raw_value).strip()
            if _CHANGE_ID_RE.fullmatch(candidate):
                distinct_change_ids.add(candidate)
    if len(distinct_change_ids) != 1:
        return ""
    return next(iter(distinct_change_ids))


def _resolve_fallback_change_ids(
    input_api: Any, repo_root: pathlib.Path, upstream_ref: str
) -> _ChangeIdLookup:
    """Resolves Change-Ids from git log, falling back to input_api footers.

    Args:
        input_api: depot_tools InputApi exposing commit footers.
        repo_root: Root directory of the git repository.
        upstream_ref: Upstream ref for resolving local commit history.

    Returns:
        _ChangeIdLookup with validated Change-Ids or a diagnostic error.
    """
    git_lookup = _read_commit_change_ids(repo_root, upstream_ref=upstream_ref)
    if git_lookup is not None:
        return git_lookup
    fallback_change_id = _extract_change_id(input_api)
    if not fallback_change_id:
        return _ChangeIdLookup(
            error_message=(
                "Could not extract a unique valid Change-Id footer from the "
                "CL description"
            )
        )
    return _ChangeIdLookup(change_ids=(fallback_change_id,))


def _verify_explicit_target(
    target: GerritChangeTarget,
    access_token: str,
    repo_remote: _RepoGerritRemote | None,
    label_name: str,
) -> _TargetVerification:
    """Fetches and verifies one GerritChangeTarget against label_name.

    Args:
        target: Parsed GerritChangeTarget from CROS_PRESUBMIT_GERRIT_CHANGES.
        access_token: OAuth2 bearer token for Gerrit REST requests.
        repo_remote: Current repository's canonical (host, project), or None
            when repository filtering is unavailable.
        label_name: Gerrit label name granting the override.

    Returns:
        _TargetVerification indicating whether the target belonged to the
        current repo and whether it passed verification.
    """
    detail_url = (
        f"https://{target.host}/a/changes/{target.change_number}/detail"
        "?o=CURRENT_REVISION&o=DETAILED_LABELS"
    )
    detail = _fetch_gerrit_json(detail_url, access_token)
    if not isinstance(detail, Mapping):
        return _TargetVerification(
            matched_repo=True,
            approved=False,
            error_message=(
                "Malformed Gerrit ChangeInfo response for "
                f"{target.host}/{target.change_number}"
            ),
        )
    if repo_remote is not None:
        raw_project = detail.get("project")
        if not isinstance(raw_project, str) or not raw_project.strip():
            return _TargetVerification(
                matched_repo=True,
                approved=False,
                error_message=(
                    "Gerrit ChangeInfo missing project for "
                    f"{target.host}/{target.change_number}"
                ),
            )
        if raw_project.strip().strip("/") != repo_remote.project:
            return _TargetVerification(matched_repo=False)

    if not _matches_expected_patchset(detail, target.patchset):
        return _TargetVerification(
            matched_repo=True,
            approved=False,
            error_message=(
                f"Gerrit CL {target.host}/{target.change_number} current "
                f"patchset does not match expected patchset {target.patchset}"
            ),
        )
    return _TargetVerification(
        matched_repo=True,
        approved=_label_is_approved(detail, label_name, target.patchset),
    )


def _check_explicit_targets(
    raw_env_changes: str, repo_root: pathlib.Path, label_name: str
) -> OverrideLabelCheck:
    """Verifies label_name on current-repo targets in GERRIT_CHANGES_ENV.

    ChromeOS presubmit recipes already scope CROS_PRESUBMIT_GERRIT_CHANGES to
    CLs matching the checked-out (project, branch). When repo_root resolves to
    a unique GoB (host, project), targets from other repositories (such as
    Cq-Depend CLs) are skipped, and zero matching targets fails closed.

    Args:
        raw_env_changes: Comma-separated Gerrit change specifications.
        repo_root: Root directory of the git repository being checked.
        label_name: Gerrit label name granting the override.

    Returns:
        OverrideLabelCheck with approved=True only when at least one target
        matches the repository and every matching target is approved on its
        expected patchset.
    """
    try:
        targets = parse_gerrit_changes_env(raw_env_changes)
    except ValueError as parse_error:
        return OverrideLabelCheck(
            approved=False, error_message=str(parse_error)
        )

    repo_remote = _infer_repo_gerrit_remote(repo_root)
    if repo_remote is not None:
        candidate_targets = tuple(
            target for target in targets if target.host == repo_remote.host
        )
        if not candidate_targets:
            return OverrideLabelCheck(
                approved=False,
                error_message=(
                    f"No targets in {GERRIT_CHANGES_ENV} matched repository "
                    f"{repo_remote.host}/{repo_remote.project}"
                ),
            )
    else:
        candidate_targets = targets

    matched_target_count = 0
    try:
        access_token = _fetch_gerrit_access_token()
        for target in candidate_targets:
            verification = _verify_explicit_target(
                target, access_token, repo_remote, label_name
            )
            if not verification.matched_repo:
                continue
            matched_target_count += 1
            if not verification.approved:
                return OverrideLabelCheck(
                    approved=False, error_message=verification.error_message
                )
    except GerritAccessUnavailableError as gerrit_error:
        return OverrideLabelCheck(
            approved=False, error_message=str(gerrit_error)
        )
    if matched_target_count == 0 and repo_remote is not None:
        return OverrideLabelCheck(
            approved=False,
            error_message=(
                f"No targets in {GERRIT_CHANGES_ENV} matched repository "
                f"{repo_remote.host}/{repo_remote.project}"
            ),
        )
    return OverrideLabelCheck(approved=True)


def _verify_change_id_query(
    repo_context: _RepoGerritContext,
    change_id: str,
    access_token: str,
    label_name: str,
) -> OverrideLabelCheck:
    """Queries Gerrit for one open CL matching change_id and verifies its vote.

    Args:
        repo_context: Inferred Gerrit host, project, and target branch.
        change_id: Validated Gerrit Change-Id footer value.
        access_token: OAuth2 bearer token for Gerrit REST requests.
        label_name: Gerrit label name granting the override.

    Returns:
        OverrideLabelCheck with approved=True only when Gerrit returns a single
        open CL carrying an unvetoed positive vote on label_name.
    """
    query = (
        f"status:open change:{change_id} "
        f"project:{repo_context.project} branch:{repo_context.branch}"
    )
    query_url = (
        f"https://{repo_context.host}/a/changes/?"
        f"{urllib_parse.urlencode({'q': query})}"
        "&o=CURRENT_REVISION&o=DETAILED_LABELS"
    )
    matches = _fetch_gerrit_json(query_url, access_token)
    if not isinstance(matches, list):
        return OverrideLabelCheck(
            approved=False,
            error_message=f"Unexpected Gerrit query response for {change_id}",
        )
    if not matches:
        return OverrideLabelCheck(
            approved=False,
            error_message=(
                f"No open Gerrit CL found for {change_id} on "
                f"{repo_context.project} ({repo_context.branch})"
            ),
        )
    if len(matches) > 1:
        return OverrideLabelCheck(
            approved=False,
            error_message=(
                f"Ambiguous Gerrit query for {change_id} on "
                f"{repo_context.project} ({repo_context.branch}): "
                f"matched {len(matches)} open CLs"
            ),
        )
    matched_change = matches[0]
    if not isinstance(matched_change, Mapping):
        return OverrideLabelCheck(
            approved=False,
            error_message=f"Malformed Gerrit ChangeInfo entry for {change_id}",
        )
    return OverrideLabelCheck(
        approved=_label_is_approved(
            matched_change, label_name, expected_patchset=None
        )
    )


def _check_change_id_fallback(
    input_api: Any, repo_root: pathlib.Path, label_name: str
) -> OverrideLabelCheck:
    """Queries open Gerrit changes by Change-Id, project, and target branch.

    Inspects every commit in <base>..HEAD via git log when available so stacked
    unapproved commits cannot hitchhike on an approved parent CL.

    Args:
        input_api: depot_tools InputApi exposing commit footers.
        repo_root: Root directory of the git repository being checked.
        label_name: Gerrit label name granting the override.

    Returns:
        OverrideLabelCheck with approved=True only when every commit matches
        exactly one open CL carrying a positive vote on label_name.
    """
    repo_context = _infer_repo_gerrit_context(repo_root)
    if repo_context is None:
        return OverrideLabelCheck(
            approved=False,
            error_message=(
                "Could not infer Gerrit host, project, and target branch from "
                "local git (detached HEAD or missing upstream tracking branch "
                f"while {GERRIT_CHANGES_ENV} is unset)"
            ),
        )
    change_id_lookup = _resolve_fallback_change_ids(
        input_api, repo_root, repo_context.upstream_ref
    )
    if not change_id_lookup.change_ids:
        return OverrideLabelCheck(
            approved=False, error_message=change_id_lookup.error_message
        )

    try:
        access_token = _fetch_gerrit_access_token()
        for change_id in change_id_lookup.change_ids:
            query_check = _verify_change_id_query(
                repo_context, change_id, access_token, label_name
            )
            if not query_check.approved:
                return query_check
    except GerritAccessUnavailableError as gerrit_error:
        return OverrideLabelCheck(
            approved=False, error_message=str(gerrit_error)
        )
    return OverrideLabelCheck(approved=True)


def check_override_label(
    input_api: Any,
    repo_root: pathlib.Path,
    label_name: str = OVERRIDE_LABEL,
) -> OverrideLabelCheck:
    """Checks whether the Gerrit CL carries a positive override label vote.

    Prefers explicit recipe-provided CL targets from
    CROS_PRESUBMIT_GERRIT_CHANGES so multi-branch cherry-picks and stacked CQ
    changes are verified exactly. Falls back to Change-Id + project + branch
    lookup when the env var is unset.

    Args:
        input_api: depot_tools InputApi exposing commit footers.
        repo_root: Root directory of the git repository being checked.
        label_name: Gerrit label name granting the override.

    Returns:
        OverrideLabelCheck with approved=True only when Gerrit confirms a
        positive vote on the current patchset without negative vetoes.
    """
    if os.environ.get(_SKIP_NETWORK_ENV):
        return OverrideLabelCheck(
            approved=False, error_message=f"{_SKIP_NETWORK_ENV} is set"
        )
    raw_env_changes = os.environ.get(GERRIT_CHANGES_ENV, "").strip()
    if raw_env_changes:
        return _check_explicit_targets(raw_env_changes, repo_root, label_name)
    return _check_change_id_fallback(input_api, repo_root, label_name)
