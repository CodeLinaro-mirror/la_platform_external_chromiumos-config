# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Shared slot diffing, evaluation, and git helpers for firmware presubmits."""

from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import os
import pathlib
import shlex
import subprocess
from typing import Any

from presubmit.firmware import bad_firmware_models


FORCE_BAD_FIRMWARE_FOOTER = "Force-Bad-Firmware"
FORCE_BCS_PIN_FOOTER = "Force-Bcs-Pin"

_BLOCKING_DOCS_URL = "go/cros-fw-blocking"
_BCS_URI_PREFIXES = ("gs://chromeos-binaries/", "bcs://")

# Local git cat-file reads local packfiles and completes in <1s; 5s bounds
# stalled filesystem reads without slowing uploads.
_GIT_READ_TIMEOUT_SECONDS = 5


@dataclasses.dataclass(frozen=True)
class PinCheckOutcome:
    """Formatted presubmit error and warning messages for pinned slots.

    Attributes:
        blocked_messages: Error strings for unforced release-blocking matches.
        warning_messages: Warning strings for WARN_RELEASE and forced matches.
    """

    blocked_messages: tuple[str, ...] = ()
    warning_messages: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class _SlotIdentity:
    """Identity key for comparing pinned slots before and after a change.

    Attributes:
        model: Canonical lowercase model name.
        variant: Design or custom-label variant identifier.
        slot_kind: Normalized firmware slot.
        targets: Candidate lowercase build targets.
    """

    model: str
    variant: str
    slot_kind: str
    targets: tuple[str, ...]


def diff_pinned_slots(
    before_slots: Sequence[bad_firmware_models.PinnedSlot],
    after_slots: Sequence[bad_firmware_models.PinnedSlot],
) -> tuple[bad_firmware_models.PinnedSlot, ...]:
    """Returns slots in after_slots added or modified relative to before_slots.

    Args:
        before_slots: PinnedSlot entries parsed from the parent commit.
        after_slots: PinnedSlot entries parsed from the working tree.

    Returns:
        Tuple of PinnedSlot entries whose version or URI changed.
    """
    slot_values_by_identity: dict[
        _SlotIdentity, set[tuple[bad_firmware_models.FirmwareVersion, str]]
    ] = {}
    for previous_slot in before_slots:
        identity = _SlotIdentity(
            model=previous_slot.model,
            variant=previous_slot.variant,
            slot_kind=previous_slot.slot_kind,
            targets=previous_slot.targets,
        )
        slot_values_by_identity.setdefault(identity, set()).add(
            (previous_slot.firmware_version, previous_slot.archive_uri)
        )

    changed_slots: list[bad_firmware_models.PinnedSlot] = []
    for candidate_slot in after_slots:
        identity = _SlotIdentity(
            model=candidate_slot.model,
            variant=candidate_slot.variant,
            slot_kind=candidate_slot.slot_kind,
            targets=candidate_slot.targets,
        )
        previous_values = slot_values_by_identity.get(identity, set())
        if (
            candidate_slot.firmware_version,
            candidate_slot.archive_uri,
        ) not in previous_values:
            changed_slots.append(candidate_slot)
    return tuple(changed_slots)


def _format_fw_bugs_check_command(
    pinned_slot: bad_firmware_models.PinnedSlot,
    matched_target: str,
    record: bad_firmware_models.BadFirmwareRecord,
) -> str:
    """Formats a copy-pasteable fw-bugs check command for a matched slot.

    Args:
        pinned_slot: Candidate PinnedSlot that matched record.
        matched_target: Build target or model string that matched record.
        record: Matched BadFirmwareRecord from Spanner.

    Returns:
        Shell-quoted fw-bugs check command reproducing the match.
    """
    command_parts: list[str] = ["fw-bugs", "check"]
    platform_name = (
        pinned_slot.platform.strip().removesuffix("-kernelnext").lower()
        or record.platform.strip().lower()
    )
    if platform_name:
        command_parts.extend(["-platform", platform_name])
    target_name = matched_target.strip() or record.target.strip()
    if target_name:
        command_parts.extend(["-target", target_name])
    slot_kind = pinned_slot.slot_kind.strip()
    if slot_kind:
        command_parts.extend(["-kind", slot_kind])
    branch_name = pinned_slot.branch.strip() or record.branch.strip()
    if branch_name:
        command_parts.extend(["-branch", branch_name])
    command_parts.extend(
        ["-version", pinned_slot.firmware_version.format_text()]
    )
    return shlex.join(command_parts)


def _format_slot_match_message(
    pinned_slot: bad_firmware_models.PinnedSlot,
    matched_target: str,
    record: bad_firmware_models.BadFirmwareRecord,
    is_blocked: bool,
) -> str:
    """Formats a presubmit error or warning message for a matched record.

    Args:
        pinned_slot: Candidate PinnedSlot that matched record.
        matched_target: Build target or model string that matched record.
        record: Matched BadFirmwareRecord from Spanner.
        is_blocked: Whether the match is an unforced release-blocking error.

    Returns:
        Multi-line presubmit message with issue URL, check command, and docs.
    """
    location = (
        f"{pinned_slot.platform}/{pinned_slot.model} "
        f"in {pinned_slot.config_path.as_posix()}"
    )
    version_text = pinned_slot.firmware_version.format_text()
    issue_url = (
        f"https://issuetracker.google.com/issues/{record.primary_issue_id}"
    )
    check_command = _format_fw_bugs_check_command(
        pinned_slot, matched_target, record
    )
    canonical_enforcement = bad_firmware_models.canonicalize_enforcement(
        record.enforcement
    )
    verb = "is blocked by" if is_blocked else "tracked in"
    return (
        f"Known-bad {pinned_slot.slot_kind} {version_text} ({location}) "
        f"{verb} {issue_url} (#{record.regression_id}, "
        f"{canonical_enforcement}): "
        f"{record.impact_summary}\n"
        f"  Check: {check_command}\n"
        f"  Docs: {_BLOCKING_DOCS_URL}"
    )


def evaluate_pinned_slots(
    pinned_slots: Sequence[bad_firmware_models.PinnedSlot],
    bad_records: Sequence[bad_firmware_models.BadFirmwareRecord],
    force: bool = False,
) -> PinCheckOutcome:
    """Evaluates pinned firmware slots against BadFirmwareRecords.

    Args:
        pinned_slots: Added or modified PinnedSlot entries in the change.
        bad_records: BadFirmwareRecord rows fetched from Spanner.
        force: When True, downgrades release-blocking matches to warnings.

    Returns:
        PinCheckOutcome containing formatted error and warning messages.
    """
    blocked_messages: list[str] = []
    warning_messages: list[str] = []
    seen_hit_keys: set[
        tuple[str, str, bad_firmware_models.FirmwareVersion, int]
    ] = set()

    for pinned_slot in pinned_slots:
        candidate_targets = pinned_slot.targets or (pinned_slot.model,)
        for record in bad_records:
            matched_target = next(
                (
                    candidate_target
                    for candidate_target in candidate_targets
                    if record.matches_slot(pinned_slot, candidate_target)
                ),
                None,
            )
            if matched_target is None:
                continue
            hit_key = (
                pinned_slot.model,
                pinned_slot.slot_kind,
                pinned_slot.firmware_version,
                record.regression_id,
            )
            if hit_key in seen_hit_keys:
                continue
            seen_hit_keys.add(hit_key)
            if bad_firmware_models.blocks_release(record.enforcement):
                if force:
                    warning_messages.append(
                        _format_slot_match_message(
                            pinned_slot,
                            matched_target,
                            record,
                            is_blocked=False,
                        )
                    )
                else:
                    blocked_messages.append(
                        _format_slot_match_message(
                            pinned_slot,
                            matched_target,
                            record,
                            is_blocked=True,
                        )
                    )
            elif bad_firmware_models.warns_release(record.enforcement):
                warning_messages.append(
                    _format_slot_match_message(
                        pinned_slot, matched_target, record, is_blocked=False
                    )
                )

    return PinCheckOutcome(
        blocked_messages=tuple(blocked_messages),
        warning_messages=tuple(warning_messages),
    )


def _is_bcs_pin(pinned_slot: bad_firmware_models.PinnedSlot) -> bool:
    """Returns True when pinned_slot resolves to a BCS firmware archive."""
    cleaned_uri = pinned_slot.archive_uri.strip().lower()
    return not cleaned_uri or cleaned_uri.startswith(_BCS_URI_PREFIXES)


def evaluate_bcs_pins(
    pinned_slots: Sequence[bad_firmware_models.PinnedSlot],
    force: bool = False,
) -> PinCheckOutcome:
    """Evaluates added or modified slots for disallowed BCS firmware pins.

    Args:
        pinned_slots: Added or modified PinnedSlot entries in the change.
        force: When True, downgrades BCS pin errors to warnings.

    Returns:
        PinCheckOutcome containing formatted error and warning messages.
    """
    blocked_messages: list[str] = []
    warning_messages: list[str] = []
    seen_pin_keys: set[
        tuple[str, str, bad_firmware_models.FirmwareVersion, str]
    ] = set()

    for pinned_slot in pinned_slots:
        if not _is_bcs_pin(pinned_slot):
            continue
        pin_key = (
            pinned_slot.model,
            pinned_slot.slot_kind,
            pinned_slot.firmware_version,
            pinned_slot.archive_uri,
        )
        if pin_key in seen_pin_keys:
            continue
        seen_pin_keys.add(pin_key)
        location = (
            f"{pinned_slot.platform}/{pinned_slot.model} "
            f"in {pinned_slot.config_path.as_posix()}"
        )
        if pinned_slot.archive_uri:
            message = (
                f"Pinning BCS path {pinned_slot.archive_uri} for "
                f"{pinned_slot.slot_kind} ({location}) is disallowed; "
                "pin a gs://firmware-image-archive/ path instead."
            )
        else:
            version_text = pinned_slot.firmware_version.format_text()
            message = (
                f"Pinning implicit BCS firmware {pinned_slot.slot_kind} "
                f"{version_text} ({location}) is disallowed; "
                "use *_path with a gs://firmware-image-archive/ URI instead."
            )
        if force:
            warning_messages.append(message)
        else:
            blocked_messages.append(message)

    return PinCheckOutcome(
        blocked_messages=tuple(blocked_messages),
        warning_messages=tuple(warning_messages),
    )


def has_commit_footer(input_api: Any, footer_name: str) -> bool:
    """Returns True when commit description carries footer_name."""
    footers_by_key = input_api.change.GitFootersFromDescription()
    return any(
        key.lower() == footer_name.lower() and values
        for key, values in footers_by_key.items()
    )


def has_force_bad_firmware_footer(input_api: Any) -> bool:
    """Returns True when commit description carries Force-Bad-Firmware."""
    return has_commit_footer(input_api, FORCE_BAD_FIRMWARE_FOOTER)


def _resolve_git_base_revision(repo_root: pathlib.Path) -> str:
    """Returns merge-base with the upstream branch, or HEAD~1 fallback."""
    try:
        completed = subprocess.run(
            ["git", "merge-base", "HEAD", "@{u}"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=_GIT_READ_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return "HEAD~1"
    return completed.stdout.strip() or "HEAD~1"


def read_git_base_file(
    repo_root: pathlib.Path, relative_path: pathlib.Path
) -> str | None:
    """Reads <base>:<relative_path> text, or returns None when absent."""
    base_revision = _resolve_git_base_revision(repo_root)
    try:
        completed = subprocess.run(
            [
                "git",
                "cat-file",
                "blob",
                f"{base_revision}:{relative_path.as_posix()}",
            ],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=_GIT_READ_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout


def format_outcome_results(
    output_api: Any, outcome: PinCheckOutcome
) -> list[Any]:
    """Converts a PinCheckOutcome into depot_tools presubmit results."""
    results: list[Any] = [
        output_api.PresubmitError(message)
        for message in outcome.blocked_messages
    ]
    results.extend(
        output_api.PresubmitPromptWarning(message)
        for message in outcome.warning_messages
    )
    return results


def format_spanner_unavailable_results(
    output_api: Any, error: Exception
) -> list[Any]:
    """Formats presubmit result when Spanner or network is unavailable."""
    if os.environ.get("LUCI_CONTEXT"):
        return [
            output_api.PresubmitError(
                "Unable to query Spanner BadFirmwareRecords to verify "
                f"firmware pins: {error}"
            )
        ]
    return [
        output_api.PresubmitNotifyResult(
            "Skipped local Spanner firmware pin check (CQ will verify): "
            f"{error}"
        )
    ]
