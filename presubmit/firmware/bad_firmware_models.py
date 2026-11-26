# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Data models and version matcher for known-bad firmware presubmit checks."""

from __future__ import annotations

import dataclasses
import pathlib
import re
import types


ENFORCEMENT_BLOCK = "BLOCK"
ENFORCEMENT_WARN = "WARN"

_SLOT_KIND_BY_ALIAS = types.MappingProxyType(
    {
        "": "",
        "ap": "ap",
        "ap-ro": "ap-ro",
        "ap-rw": "ap-rw",
        "ec": "ec",
        "ec-ro": "ec-ro",
        "ec-rw": "ec-rw",
        "ro": "ap-ro",
        "rw": "ap-rw",
    }
)
_SUB_BRANCH_VERSION_RE = re.compile(
    r"^firmware-.*-(?P<major>\d+)\.(?P<minor>\d+)\.b$"
)
_PARENT_BRANCH_VERSION_RE = re.compile(r"^firmware-.*-(?P<major>\d+)\.b$")


@dataclasses.dataclass(frozen=True, order=True)
class FirmwareVersion:
    """Three-part ChromeOS firmware version number.

    Attributes:
        major: Major platform version number.
        minor: Minor branch version number.
        patch: Patch build number.
    """

    major: int
    minor: int = 0
    patch: int = 0

    def is_zero(self) -> bool:
        """Returns True when all three components are zero."""
        return self.major == 0 and self.minor == 0 and self.patch == 0

    def format_text(self) -> str:
        """Formats the version as 'major.minor.patch'."""
        return f"{self.major}.{self.minor}.{self.patch}"


@dataclasses.dataclass(frozen=True)
class PinnedSlot:  # pylint: disable=too-many-instance-attributes
    """Effective firmware version pinned for one model slot.

    Attributes:
        model: Canonical lowercase device model name.
        platform: Lowercase board/platform name.
        slot_kind: Normalized slot ("ap-ro", "ap-rw", "ec-ro", "ec-rw").
        firmware_version: Three-part ChromeOS firmware version.
        config_path: Repository-relative path where the pin is declared.
        targets: Candidate lowercase build target names for matching.
        branch: Firmware branch name when known, or empty string.
        archive_uri: Source GCS archive URI when present, or empty string.
        variant: Optional design or custom-label variant identifier.
    """

    model: str
    platform: str
    slot_kind: str
    firmware_version: FirmwareVersion
    config_path: pathlib.Path
    targets: tuple[str, ...] = ()
    branch: str = ""
    archive_uri: str = ""
    variant: str = ""


@dataclasses.dataclass(frozen=True)
class BadFirmwareRecord:  # pylint: disable=too-many-instance-attributes
    """One row from the Spanner BadFirmwareRecords view.

    Attributes:
        regression_id: Unique RegressionId in FirmwareRegressions.
        primary_issue_id: Buganizer issue ID tracking the regression.
        impact_summary: Concise description of the regression's impact.
        enforcement: Enforcement policy ("INFORM", "WARN", or "BLOCK").
        platform: Lowercase board name, or empty wildcard.
        target: Lowercase target/model name, or empty wildcard.
        kind: Slot kind filter, or empty wildcard.
        branch: Firmware branch filter, or empty wildcard.
        first_version: Inclusive start of affected version range.
        last_version: Inclusive end of range, or None through branch ToT.
    """

    regression_id: int
    primary_issue_id: int
    impact_summary: str
    enforcement: str
    platform: str
    target: str
    kind: str
    branch: str
    first_version: FirmwareVersion
    last_version: FirmwareVersion | None = None

    def matches_slot(
        self, pinned_slot: PinnedSlot, candidate_target: str
    ) -> bool:
        """Returns True when this record applies to pinned_slot."""
        if not self._matches_target_and_slot(pinned_slot, candidate_target):
            return False
        if self.branch and not _branch_matches_slot(
            self.branch,
            self.first_version,
            pinned_slot.branch,
            pinned_slot.firmware_version,
        ):
            return False
        if pinned_slot.firmware_version < self.first_version:
            return False
        return (
            self.last_version is None
            or pinned_slot.firmware_version <= self.last_version
        )

    def _matches_target_and_slot(
        self, pinned_slot: PinnedSlot, candidate_target: str
    ) -> bool:
        """Returns True when platform, target, and slot kind match."""
        clean_platform = (
            pinned_slot.platform.strip().removesuffix("-kernelnext").lower()
        )
        if self.platform and clean_platform and self.platform != clean_platform:
            return False
        clean_target = candidate_target.strip().lower()
        if self.target and clean_target and self.target != clean_target:
            return False
        return _slot_matches(self.kind, pinned_slot.slot_kind)


def _canonicalize_branch(branch: str) -> str:
    """Canonicalizes equivalent firmware branch names for comparison."""
    cleaned = branch.strip().lower()
    if cleaned == "main":
        return "snapshot"
    if cleaned == "firmware-android-nissa-15217.b":
        return "firmware-nissa-15217.b"
    return cleaned


def _branch_matches_slot(
    record_branch: str,
    first_version: FirmwareVersion,
    slot_branch: str,
    candidate_version: FirmwareVersion,
) -> bool:
    """Returns True when slot_branch/candidate_version matches record_branch."""
    if slot_branch.strip():
        return _canonicalize_branch(record_branch) == _canonicalize_branch(
            slot_branch
        )
    return _branch_compatible_with_version(
        record_branch, first_version, candidate_version
    )


def _branch_compatible_with_version(
    record_branch: str,
    first_version: FirmwareVersion,
    candidate_version: FirmwareVersion,
) -> bool:
    """Returns True when candidate_version can originate from record_branch."""
    canonical = _canonicalize_branch(record_branch)
    if canonical == "snapshot":
        return candidate_version.minor == 0 and candidate_version.patch == 0
    sub_match = _SUB_BRANCH_VERSION_RE.fullmatch(canonical)
    if sub_match is not None:
        return candidate_version.major == int(
            sub_match.group("major")
        ) and candidate_version.minor == int(sub_match.group("minor"))
    parent_match = _PARENT_BRANCH_VERSION_RE.fullmatch(canonical)
    if parent_match is not None:
        branch_major = int(parent_match.group("major"))
        if first_version.major in (0, branch_major):
            return candidate_version.major == branch_major
    return True


def _slot_matches(record_kind: str, query_kind: str) -> bool:
    """Returns True when record_kind applies to query_kind."""
    normalized_record_kind = _SLOT_KIND_BY_ALIAS.get(
        record_kind.strip().lower(), record_kind
    )
    normalized_query_kind = _SLOT_KIND_BY_ALIAS.get(
        query_kind.strip().lower(), query_kind
    )
    if (
        not normalized_record_kind
        or not normalized_query_kind
        or normalized_record_kind == normalized_query_kind
    ):
        return True
    if normalized_record_kind == "ap":
        return normalized_query_kind in ("ap-ro", "ap-rw")
    if normalized_record_kind == "ec":
        return normalized_query_kind in ("ec-ro", "ec-rw")
    return False
