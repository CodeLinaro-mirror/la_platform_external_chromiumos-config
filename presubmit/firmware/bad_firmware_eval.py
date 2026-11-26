# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Shared slot diffing, evaluation, and git helpers for firmware presubmits."""

from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import os
import pathlib
import subprocess
from typing import Any

from presubmit.firmware import bad_firmware_models


FORCE_BAD_FIRMWARE_FOOTER = "Force-Bad-Firmware"

# Local git cat-file reads local packfiles and completes in <1s; 5s bounds
# stalled filesystem reads without slowing uploads.
_GIT_READ_TIMEOUT_SECONDS = 5


@dataclasses.dataclass(frozen=True)
class PinCheckOutcome:
    """Formatted presubmit error and warning messages for pinned slots.

    Attributes:
        blocked_messages: Error strings for unforced BLOCK matches.
        warning_messages: Warning strings for WARN and forced BLOCK matches.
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


def evaluate_pinned_slots(
    pinned_slots: Sequence[bad_firmware_models.PinnedSlot],
    bad_records: Sequence[bad_firmware_models.BadFirmwareRecord],
    force: bool = False,
) -> PinCheckOutcome:
    """Evaluates pinned firmware slots against BadFirmwareRecords.

    Args:
        pinned_slots: Added or modified PinnedSlot entries in the change.
        bad_records: BadFirmwareRecord rows fetched from Spanner.
        force: When True, downgrades BLOCK matches to warnings.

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
            if not any(
                record.matches_slot(pinned_slot, candidate_target)
                for candidate_target in candidate_targets
            ):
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
            location = (
                f"{pinned_slot.platform}/{pinned_slot.model} "
                f"in {pinned_slot.config_path.as_posix()}"
            )
            version_text = pinned_slot.firmware_version.format_text()
            if (
                record.enforcement == bad_firmware_models.ENFORCEMENT_BLOCK
                and not force
            ):
                blocked_messages.append(
                    f"Known-bad {pinned_slot.slot_kind} {version_text} "
                    f"({location}) is blocked by "
                    "https://issuetracker.google.com/issues/"
                    f"{record.primary_issue_id}: "
                    f"{record.impact_summary}"
                )
            elif record.enforcement in (
                bad_firmware_models.ENFORCEMENT_BLOCK,
                bad_firmware_models.ENFORCEMENT_WARN,
            ):
                warning_messages.append(
                    f"Known-bad {pinned_slot.slot_kind} {version_text} "
                    f"({location}) tracked in "
                    "https://issuetracker.google.com/issues/"
                    f"{record.primary_issue_id}: "
                    f"{record.impact_summary}"
                )

    return PinCheckOutcome(
        blocked_messages=tuple(blocked_messages),
        warning_messages=tuple(warning_messages),
    )


def has_force_bad_firmware_footer(input_api: Any) -> bool:
    """Returns True when commit description carries Force-Bad-Firmware."""
    footers_by_key = input_api.change.GitFootersFromDescription()
    return any(
        key.lower() == FORCE_BAD_FIRMWARE_FOOTER.lower() and values
        for key, values in footers_by_key.items()
    )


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
