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
from typing import Any

from presubmit.firmware import bad_firmware_gerrit
from presubmit.firmware import bad_firmware_git
from presubmit.firmware import bad_firmware_models


FORCE_BAD_FIRMWARE_FOOTER = "Force-Bad-Firmware"
FORCE_BCS_PIN_FOOTER = "Force-Bcs-Pin"

_BLOCKING_DOCS_URL = "go/cros-fw-blocking"
_BCS_URI_PREFIXES = ("gs://chromeos-binaries/", "bcs://")


@dataclasses.dataclass(frozen=True)
class PinCheckOutcome:
    """Formatted presubmit error and warning messages for pinned slots.

    Attributes:
        blocked_messages: Error strings for unforced BLOCK_* (on CQ) and
            unforced WARN_RELEASE matches.
        warning_messages: Warning strings for overridden matches and upload-only
            BLOCK_* notices.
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
    action_hint: str = "",
) -> str:
    """Formats a presubmit error or warning message for a matched record.

    Args:
        pinned_slot: Candidate PinnedSlot that matched record.
        matched_target: Build target or model string that matched record.
        record: Matched BadFirmwareRecord from Spanner.
        is_blocked: Whether the match is an unforced presubmit error.
        action_hint: Optional guidance line describing override requirements.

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
    lines = [
        f"Known-bad {pinned_slot.slot_kind} {version_text} ({location}) "
        f"{verb} {issue_url} (#{record.regression_id}, "
        f"{canonical_enforcement}): {record.impact_summary}",
        f"  Check: {check_command}",
    ]
    if action_hint:
        lines.append(f"  {action_hint}")
    lines.append(f"  Docs: {_BLOCKING_DOCS_URL}")
    return "\n".join(lines)


@dataclasses.dataclass(frozen=True)
class _SlotMatchMessages:
    """Presubmit messages for a single matched BadFirmwareRecord.

    Attributes:
        blocked_message: Formatted presubmit error text, or None if not blocked.
        warning_message: Formatted presubmit warning text, or None if silent.
    """

    blocked_message: str | None = None
    warning_message: str | None = None


@dataclasses.dataclass(frozen=True)
class _EvaluationPolicy:
    """Override and execution-mode flags governing slot evaluation.

    Attributes:
        force_warn_release: Whether Force-Bad-Firmware: <reason> is present.
        override_block_release: Whether Firmware-Block-Override+1 is present.
        is_committing: True on CQ/commit checks, False on local upload checks.
    """

    force_warn_release: bool = False
    override_block_release: bool = False
    is_committing: bool = True


def _classify_matched_record(
    pinned_slot: bad_firmware_models.PinnedSlot,
    matched_target: str,
    record: bad_firmware_models.BadFirmwareRecord,
    policy: _EvaluationPolicy,
) -> _SlotMatchMessages:
    """Classifies one matched record into a blocked or warning message.

    Args:
        pinned_slot: Candidate PinnedSlot that matched record.
        matched_target: Build target or model string that matched record.
        record: Matched BadFirmwareRecord from Spanner.
        policy: Override and commit-mode policy for the presubmit run.

    Returns:
        _SlotMatchMessages with at most one message populated.
    """
    override_label = bad_firmware_gerrit.OVERRIDE_LABEL
    if bad_firmware_models.blocks_release(record.enforcement):
        if policy.override_block_release:
            return _SlotMatchMessages(
                warning_message=_format_slot_match_message(
                    pinned_slot, matched_target, record, is_blocked=False
                )
            )
        if not policy.is_committing:
            return _SlotMatchMessages(
                warning_message=_format_slot_match_message(
                    pinned_slot,
                    matched_target,
                    record,
                    is_blocked=False,
                    action_hint=(
                        "Note: Upload allowed for review; CQ will fail unless "
                        f"a firmware manager votes {override_label}+1 on Gerrit"
                    ),
                )
            )
        return _SlotMatchMessages(
            blocked_message=_format_slot_match_message(
                pinned_slot,
                matched_target,
                record,
                is_blocked=True,
                action_hint=(
                    f"Override: Requires {override_label}+1 from a firmware "
                    "manager on Gerrit"
                ),
            )
        )
    if bad_firmware_models.warns_release(record.enforcement):
        if policy.force_warn_release or policy.override_block_release:
            return _SlotMatchMessages(
                warning_message=_format_slot_match_message(
                    pinned_slot, matched_target, record, is_blocked=False
                )
            )
        return _SlotMatchMessages(
            blocked_message=_format_slot_match_message(
                pinned_slot,
                matched_target,
                record,
                is_blocked=True,
                action_hint=(
                    f"Override: Add '{FORCE_BAD_FIRMWARE_FOOTER}: <reason>' "
                    "to the CL description (a tracking bug will still be filed "
                    "if shipped)"
                ),
            )
        )
    return _SlotMatchMessages()


def evaluate_pinned_slots(
    pinned_slots: Sequence[bad_firmware_models.PinnedSlot],
    bad_records: Sequence[bad_firmware_models.BadFirmwareRecord],
    force_warn_release: bool = False,
    override_block_release: bool = False,
    is_committing: bool = True,
) -> PinCheckOutcome:
    """Evaluates pinned firmware slots against BadFirmwareRecords.

    Args:
        pinned_slots: Added or modified PinnedSlot entries in the change.
        bad_records: BadFirmwareRecord rows fetched from Spanner.
        force_warn_release: When True (Force-Bad-Firmware footer present),
            downgrades WARN_RELEASE matches to warnings. Does not override
            BLOCK_FLASH, BLOCK_TEST, or BLOCK_RELEASE.
        override_block_release: When True (Firmware-Block-Override+1 on
            Gerrit), downgrades BLOCK_FLASH, BLOCK_TEST, BLOCK_RELEASE, and
            WARN_RELEASE matches to warnings.
        is_committing: When False (local upload), downgrades unforced BLOCK_*
            matches to upload warnings so the CL can be uploaded for manager
            Firmware-Block-Override+1 approval; CQ (is_committing=True) fails.

    Returns:
        PinCheckOutcome containing formatted error and warning messages.
    """
    blocked_messages: list[str] = []
    warning_messages: list[str] = []
    seen_hit_keys: set[
        tuple[str, str, bad_firmware_models.FirmwareVersion, int]
    ] = set()

    policy = _EvaluationPolicy(
        force_warn_release=force_warn_release,
        override_block_release=override_block_release,
        is_committing=is_committing,
    )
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
            classified = _classify_matched_record(
                pinned_slot=pinned_slot,
                matched_target=matched_target,
                record=record,
                policy=policy,
            )
            if classified.blocked_message is not None:
                blocked_messages.append(classified.blocked_message)
            elif classified.warning_message is not None:
                warning_messages.append(classified.warning_message)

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


def has_commit_footer(
    input_api: Any,
    footer_name: str,
    repo_root: pathlib.Path | None = None,
) -> bool:
    """Returns True when commit description carries a non-empty footer_name.

    Checks depot_tools GitFootersFromDescription() first, then falls back to
    inspecting per-commit trailers across <base>..HEAD in repo_root. This
    supports Boxster CQ (local_manifest_presubmit omits --description) and
    stacked CLs (where git_footers only parses the oldest commit).

    Args:
        input_api: depot_tools InputApi exposing commit footers.
        footer_name: Case-insensitive commit footer key.
        repo_root: Optional git repository root for per-commit git log lookup.

    Returns:
        True when at least one non-empty footer_name value is present.
    """
    footers_by_key = input_api.change.GitFootersFromDescription()
    for key, values in footers_by_key.items():
        if key.lower() == footer_name.lower() and any(
            str(value).strip() for value in (values or ())
        ):
            return True
    if repo_root is None:
        return False
    commit_messages = bad_firmware_git.read_commit_messages_since_base(
        repo_root
    )
    if not commit_messages:
        return False
    return any(
        bad_firmware_git.extract_commit_footer_values(message, footer_name)
        for message in commit_messages
    )


def has_force_bad_firmware_footer(
    input_api: Any, repo_root: pathlib.Path | None = None
) -> bool:
    """Returns True when commit carries a non-empty Force-Bad-Firmware footer.

    Args:
        input_api: depot_tools InputApi exposing commit footers.
        repo_root: Optional git repository root for per-commit git log lookup.

    Returns:
        True when Force-Bad-Firmware: <reason> is present.
    """
    return has_commit_footer(
        input_api, FORCE_BAD_FIRMWARE_FOOTER, repo_root=repo_root
    )


def read_git_base_file(
    repo_root: pathlib.Path, relative_path: pathlib.Path
) -> str | None:
    """Reads <base>:<relative_path> text, or returns None when absent.

    Args:
        repo_root: Root directory of the git repository.
        relative_path: Repository-relative path of the file to read.

    Returns:
        File text at the merge-base commit, or None if the file or git history
        is unavailable.
    """
    base_revision = bad_firmware_git.resolve_git_base_revision(repo_root)
    return bad_firmware_git.run_git_stdout(
        repo_root,
        ("cat-file", "blob", f"{base_revision}:{relative_path.as_posix()}"),
        strip=False,
    )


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


def evaluate_pins_with_overrides(
    input_api: Any,
    output_api: Any,
    repo_root: pathlib.Path,
    changed_slots: Sequence[bad_firmware_models.PinnedSlot],
    bad_records: Sequence[bad_firmware_models.BadFirmwareRecord],
) -> list[Any]:
    """Evaluates changed pins with lazy Gerrit override label lookup.

    Queries Gerrit for Firmware-Block-Override+1 only on commit/CQ runs that
    otherwise have unforced bad-firmware matches so clean CLs incur zero
    Gerrit RPCs.

    Args:
        input_api: depot_tools InputApi for the change.
        output_api: depot_tools OutputApi for building presubmit results.
        repo_root: Root directory of the git repository being checked.
        changed_slots: Added or modified PinnedSlot entries in the change.
        bad_records: BadFirmwareRecord rows fetched from Spanner.

    Returns:
        List of depot_tools PresubmitError / PresubmitPromptWarning results.
    """
    is_committing = bool(getattr(input_api, "is_committing", True))
    force_warn_release = has_force_bad_firmware_footer(
        input_api, repo_root=repo_root
    )
    initial_outcome = evaluate_pinned_slots(
        changed_slots,
        bad_records,
        force_warn_release=force_warn_release,
        override_block_release=False,
        is_committing=is_committing,
    )
    if not is_committing or not initial_outcome.blocked_messages:
        return format_outcome_results(output_api, initial_outcome)

    override_check = bad_firmware_gerrit.check_override_label(
        input_api, repo_root
    )
    if override_check.approved:
        overridden_outcome = evaluate_pinned_slots(
            changed_slots,
            bad_records,
            force_warn_release=force_warn_release,
            override_block_release=True,
            is_committing=is_committing,
        )
        return format_outcome_results(output_api, overridden_outcome)

    results = format_outcome_results(output_api, initial_outcome)
    if override_check.error_message:
        diagnostic = (
            "Unable to verify Gerrit "
            f"{bad_firmware_gerrit.OVERRIDE_LABEL} label: "
            f"{override_check.error_message}"
        )
        if os.environ.get("LUCI_CONTEXT"):
            results.append(output_api.PresubmitError(diagnostic))
        else:
            results.append(output_api.PresubmitNotifyResult(diagnostic))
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
