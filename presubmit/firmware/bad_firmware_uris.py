# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""GCS firmware archive URI parser and EC RW source selector."""

from __future__ import annotations

import dataclasses
import re

from presubmit.firmware import bad_firmware_models


_ARCHIVE_EXTENSIONS = (
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".tar.zst",
    ".tgz",
    ".tar.gz",
)
_MILESTONE_BUILDER_PREFIXES = (
    "firmware-ec-legacy-R",
    "firmware-ec-R",
    "firmware-ap-R",
    "firmware-android-R",
)

_ARCHIVE_URL_RE = re.compile(
    r"""
    ^gs://
    (?:
        firmware-image-archive/(?:(?P<firmware_board>[^/]+)/)?
        (?P<firmware_builder>(?:staging-)?firmware-[^/]+)
      |
        (?:staging-)?chromeos-image-archive/
        (?:
            (?:(?P<image_board>[^/]+)/)?
            (?P<image_builder>(?:staging-)?firmware-[^/]+)
          |
            (?P<legacy_builder>[^/]+-firmware)
        )
    )
    /(?:R\d+-)?(?P<version>\d+\.\d+\.\d+)(?:-[^/]*)?(?:/.*)?$
    """,
    re.VERBOSE,
)
_MILESTONE_POSTSUBMIT_RE = re.compile(
    r"^firmware-(?:ec-legacy|ec|ap|android)-R\d+-postsubmit$"
)
_BCS_BOARD_RE = re.compile(
    r"/(?:bcs-(?P<bcs_board>[a-zA-Z0-9_-]+)-private|"
    r"chromeos-firmware-(?P<package_board>[a-zA-Z0-9_-]+))/"
)
_TARBALL_STEM_RE = re.compile(
    r"^(?P<target>.+?)[._-](?:R\d+-)?(?P<version>\d+\.\d+\.\d+)$"
)


@dataclasses.dataclass(frozen=True)
class ArchiveMetadata:
    """Metadata extracted from a firmware archive GCS URI.

    Attributes:
        platform: Lowercase board name when present in the URI, else empty.
        target: Lowercase image build target when present, else empty.
        branch: Spanner firmware branch name when identifiable, else empty.
        firmware_version: Three-part firmware version from the URI.
        archive_uri: Trimmed source GCS URI when present.
    """

    platform: str
    target: str
    branch: str
    firmware_version: bad_firmware_models.FirmwareVersion
    archive_uri: str = ""


def clean_image_target(raw_target: str) -> str:
    """Normalizes a tarball target stem by stripping EC suffixes."""
    cleaned = raw_target.strip().lower()
    for suffix in (".ec", "_ec"):
        cleaned = cleaned.removesuffix(suffix)
    if cleaned in ("", "image", "firmware_from_source", "bios"):
        return ""
    return cleaned


def _normalize_builder_branch(builder_directory: str) -> str:
    """Normalizes a GCS firmware builder directory to its Spanner branch."""
    branch = builder_directory.removeprefix("staging-")
    if _MILESTONE_POSTSUBMIT_RE.fullmatch(branch):
        return ""
    branch = branch.removesuffix("-firmware").removesuffix("-branch")
    if ".B-target-" in branch:
        prefix, _, remainder = branch.partition(".B-target-")
        if remainder and "-" not in remainder:
            branch = f"{prefix}.B"
    if branch.endswith(".B"):
        if "-target-" in branch:
            left, _, right = branch.partition("-target-")
            if "-" in right:
                branch = f"{left}-{right.split('-', 1)[1]}"
        for milestone_prefix in _MILESTONE_BUILDER_PREFIXES:
            if branch.startswith(milestone_prefix):
                branch = "firmware-R" + branch.removeprefix(milestone_prefix)
                break
        return branch
    if branch.startswith("firmware-") and branch.endswith("-postsubmit"):
        return "snapshot"
    return ""


def _parse_version_text(
    version_text: str,
) -> bad_firmware_models.FirmwareVersion:
    """Parses 'major.minor.patch' into a FirmwareVersion."""
    major_text, minor_text, patch_text = version_text.split(".")
    return bad_firmware_models.FirmwareVersion(
        int(major_text), int(minor_text), int(patch_text)
    )


def parse_pinned_archive_uri(archive_uri: str) -> ArchiveMetadata | None:
    """Extracts platform, target, branch, and version from a firmware URI.

    Args:
        archive_uri: Candidate gs:// firmware archive or BCS tarball URI.

    Returns:
        ArchiveMetadata when archive_uri carries a valid non-zero 3-part
        firmware version, or None otherwise.
    """
    cleaned_uri = archive_uri.strip()
    basename = cleaned_uri.rsplit("/", 1)[-1]
    stem = ""
    for extension in _ARCHIVE_EXTENSIONS:
        if basename.lower().endswith(extension):
            stem = basename[: -len(extension)]
            break

    archive_match = _ARCHIVE_URL_RE.fullmatch(cleaned_uri)
    if archive_match is not None:
        firmware_version = _parse_version_text(archive_match.group("version"))
        if firmware_version.is_zero():
            return None
        board = (
            archive_match.group("firmware_board")
            or archive_match.group("image_board")
            or ""
        )
        builder = (
            archive_match.group("firmware_builder")
            or archive_match.group("image_builder")
            or archive_match.group("legacy_builder")
            or ""
        )
        target = ""
        if stem:
            stem_match = _TARBALL_STEM_RE.fullmatch(stem)
            if stem_match is not None:
                target = clean_image_target(stem_match.group("target"))
        return ArchiveMetadata(
            platform=board.strip().removesuffix("-kernelnext").lower(),
            target=target,
            branch=_normalize_builder_branch(builder),
            firmware_version=firmware_version,
            archive_uri=cleaned_uri,
        )

    if (
        not cleaned_uri.startswith(("gs://chromeos-binaries/", "bcs://"))
        or not stem
    ):
        return None
    stem_match = _TARBALL_STEM_RE.fullmatch(stem)
    if stem_match is None:
        return None
    firmware_version = _parse_version_text(stem_match.group("version"))
    if firmware_version.is_zero():
        return None
    bcs_match = _BCS_BOARD_RE.search(cleaned_uri)
    board = ""
    if bcs_match is not None:
        board = (
            bcs_match.group("bcs_board")
            or bcs_match.group("package_board")
            or ""
        )
    return ArchiveMetadata(
        platform=board.strip().removesuffix("-kernelnext").lower(),
        target=clean_image_target(stem_match.group("target")),
        branch="",
        firmware_version=firmware_version,
        archive_uri=cleaned_uri,
    )


def select_effective_ec_rw(
    ap_ro: ArchiveMetadata | None,
    ap_rw: ArchiveMetadata | None,
    ec_ro: ArchiveMetadata | None,
    ec_rw: ArchiveMetadata | None,
    ap_for_ec_rw: ArchiveMetadata | None = None,
) -> ArchiveMetadata | None:
    """Selects effective EC RW metadata following pack_firmware.py rules."""
    if ec_rw is not None:
        return ec_rw
    if ap_for_ec_rw is not None:
        return ap_for_ec_rw
    if (
        ap_ro is not None
        and ec_ro is not None
        and ap_ro.firmware_version.major != ec_ro.firmware_version.major
    ):
        return ec_ro
    if ap_rw is not None:
        return ap_rw
    return ec_ro
