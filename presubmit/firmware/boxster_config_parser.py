# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Parser for Boxster generated/config.jsonproto firmware pins."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import pathlib
from typing import Any

from presubmit.firmware import bad_firmware_models
from presubmit.firmware import bad_firmware_uris


# Android OS build IDs in gs://android-build/ paths start above 1,000,000 and
# are not three-part ChromeOS firmware major versions.
_MIN_ANDROID_BUILD_ID = 1_000_000


def _dedupe_targets(candidates: Sequence[str]) -> tuple[str, ...]:
    """Deduplicates non-empty lowercase target strings preserving order."""
    ordered: list[str] = []
    for candidate in candidates:
        cleaned = candidate.strip().lower()
        if cleaned and cleaned not in ordered:
            ordered.append(cleaned)
    return tuple(ordered)


def _parse_boxster_payload(
    payload_by_field: Mapping[str, Any] | None,
) -> bad_firmware_uris.ArchiveMetadata | None:
    """Extracts ArchiveMetadata from one Boxster firmware payload object."""
    if not payload_by_field:
        return None
    archive_uri = str(
        (payload_by_field.get("firmwareImagePath") or {}).get("path") or ""
    ).strip()
    if archive_uri.startswith("gs://android-build/"):
        return None
    image_target = bad_firmware_uris.clean_image_target(
        str(payload_by_field.get("firmwareImageName") or "")
    )
    if archive_uri:
        parsed_uri = bad_firmware_uris.parse_pinned_archive_uri(archive_uri)
        if parsed_uri is not None:
            return bad_firmware_uris.ArchiveMetadata(
                platform=parsed_uri.platform,
                target=parsed_uri.target or image_target,
                branch=parsed_uri.branch,
                firmware_version=parsed_uri.firmware_version,
                archive_uri=parsed_uri.archive_uri,
            )

    version_by_field = payload_by_field.get("version")
    if not isinstance(version_by_field, Mapping):
        return None
    firmware_version = bad_firmware_models.FirmwareVersion(
        int(version_by_field.get("major") or 0),
        int(version_by_field.get("minor") or 0),
        int(version_by_field.get("patch") or 0),
    )
    if (
        firmware_version.is_zero()
        or firmware_version.major >= _MIN_ANDROID_BUILD_ID
    ):
        return None
    return bad_firmware_uris.ArchiveMetadata(
        platform="",
        target=image_target,
        branch="",
        firmware_version=firmware_version,
        archive_uri=archive_uri,
    )


def _extract_design_overrides(
    document_by_field: Mapping[str, Any],
) -> dict[str, str]:
    """Maps lowercase design IDs to modelNameDesignIdOverride values."""
    override_by_design: dict[str, str] = {}
    for design_by_field in document_by_field.get("designList") or ():
        design_id_by_field = design_by_field.get("id") or {}
        design_key = str(design_id_by_field.get("value") or "").strip().lower()
        override_name = (
            str(
                (design_id_by_field.get("modelNameDesignIdOverride") or {}).get(
                    "value"
                )
                or ""
            )
            .strip()
            .lower()
        )
        if design_key and override_name:
            override_by_design[design_key] = override_name
    return override_by_design


def _slot_triples_for_software_config(
    software_by_field: Mapping[str, Any],
) -> tuple[
    tuple[str, bad_firmware_uris.ArchiveMetadata | None, tuple[str, str]], ...
]:
    """Builds (slot_kind, metadata, build_targets) triples for a config."""
    firmware_by_field = software_by_field.get("firmware")
    if not isinstance(firmware_by_field, Mapping):
        return ()
    main_rw_payload = firmware_by_field.get("mainRwPayload")
    main_rw_uri = (
        str(
            (main_rw_payload.get("firmwareImagePath") or {}).get("path") or ""
        ).strip()
        if isinstance(main_rw_payload, Mapping)
        else ""
    )
    ap_ro = _parse_boxster_payload(firmware_by_field.get("mainRoPayload"))
    ap_rw = _parse_boxster_payload(main_rw_payload)
    effective_ap_rw = ap_ro if ap_rw is None and not main_rw_uri else ap_rw
    ec_ro = _parse_boxster_payload(firmware_by_field.get("ecRoPayload"))
    ec_rw = _parse_boxster_payload(firmware_by_field.get("ecRwPayload"))
    targets_by_field = (software_by_field.get("firmwareBuildConfig") or {}).get(
        "buildTargets"
    ) or {}
    ap_targets = (
        str(targets_by_field.get("coreboot") or ""),
        str(targets_by_field.get("depthcharge") or ""),
    )
    ec_targets = (
        str(targets_by_field.get("zephyrEc") or ""),
        str(targets_by_field.get("ec") or ""),
    )
    return (
        ("ap-ro", ap_ro, ap_targets),
        ("ap-rw", effective_ap_rw, ap_targets),
        ("ec-ro", ec_ro, ec_targets),
        (
            "ec-rw",
            bad_firmware_uris.select_effective_ec_rw(
                ap_ro, ap_rw, ec_ro, ec_rw
            ),
            ec_targets,
        ),
    )


def _slots_from_software_config(
    clean_platform: str,
    config_path: pathlib.Path,
    override_by_design: Mapping[str, str],
    software_by_field: Mapping[str, Any],
) -> tuple[bad_firmware_models.PinnedSlot, ...]:
    """Extracts effective PinnedSlot entries for one softwareConfig object."""
    lower_design = (
        str((software_by_field.get("designConfigId") or {}).get("value") or "")
        .split(":", 1)[0]
        .strip()
        .lower()
    )
    if not lower_design:
        return ()
    model = override_by_design.get(lower_design, lower_design)
    variant = lower_design if lower_design != model else ""
    slots: list[bad_firmware_models.PinnedSlot] = []
    for slot_kind, metadata, build_targets in _slot_triples_for_software_config(
        software_by_field
    ):
        if metadata is None:
            continue
        slots.append(
            bad_firmware_models.PinnedSlot(
                model=model,
                platform=clean_platform or metadata.platform,
                slot_kind=slot_kind,
                firmware_version=metadata.firmware_version,
                config_path=config_path,
                targets=_dedupe_targets(
                    (metadata.target, *build_targets, model, variant)
                ),
                branch=metadata.branch,
                archive_uri=metadata.archive_uri,
                variant=variant,
            )
        )
    return tuple(slots)


def parse_boxster_config_json(
    platform: str, config_path: pathlib.Path, raw_text: str
) -> tuple[bad_firmware_models.PinnedSlot, ...]:
    """Parses Boxster config.jsonproto into deduplicated PinnedSlots."""
    document_by_field: Mapping[str, Any] = json.loads(raw_text)
    clean_platform = platform.strip().removesuffix("-kernelnext").lower()
    program_list = document_by_field.get("programList") or ()
    if not clean_platform and program_list:
        clean_platform = (
            str(program_list[0].get("name") or "")
            .strip()
            .removesuffix("-kernelnext")
            .lower()
        )
    override_by_design = _extract_design_overrides(document_by_field)
    pinned_slots: list[bad_firmware_models.PinnedSlot] = []
    seen_slots: set[bad_firmware_models.PinnedSlot] = set()
    for software_by_field in document_by_field.get("softwareConfigs") or ():
        for slot in _slots_from_software_config(
            clean_platform, config_path, override_by_design, software_by_field
        ):
            if slot not in seen_slots:
                seen_slots.add(slot)
                pinned_slots.append(slot)
    return tuple(pinned_slots)
