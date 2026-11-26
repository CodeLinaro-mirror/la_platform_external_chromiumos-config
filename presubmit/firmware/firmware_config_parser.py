# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Parser for chromeos/firmware-config .txtpb firmware pins."""

from __future__ import annotations

import dataclasses
import pathlib

from presubmit.firmware import bad_firmware_models
from presubmit.firmware import bad_firmware_uris


@dataclasses.dataclass(frozen=True)
class _FirmwareConfigFields:
    """Extracted URI fields from one firmware-config .txtpb file.

    Attributes:
        model: Declared model string, or empty string when omitted.
        ap_ro_uri: URI from ap_firmware.ro_firmware.uri.
        ap_rw_uri: URI from ap_firmware.rw_firmware.uri.
        ec_ro_uri: URI from ec_firmware.ro_firmware.uri.
        ec_rw_uri: URI from ec_firmware.rw_firmware.uri.
        ap_for_ec_rw_uri: URI from ap_firmware_for_ec_rw.uri.
    """

    model: str = ""
    ap_ro_uri: str = ""
    ap_rw_uri: str = ""
    ec_ro_uri: str = ""
    ec_rw_uri: str = ""
    ap_for_ec_rw_uri: str = ""


def _read_quoted_string(source: str, start_index: int) -> tuple[str, int]:
    """Reads a quoted textproto string literal starting at start_index."""
    quote_char = source[start_index]
    characters: list[str] = []
    index = start_index + 1
    while index < len(source):
        char = source[index]
        if char == "\n":
            raise ValueError("Unterminated textproto string literal")
        if char == "\\":
            if index + 1 >= len(source):
                raise ValueError("Dangling escape in textproto string literal")
            escaped = source[index + 1]
            escape_by_char = {"n": "\n", "t": "\t", "r": "\r"}
            characters.append(escape_by_char.get(escaped, escaped))
            index += 2
            continue
        if char == quote_char:
            return "".join(characters), index + 1
        characters.append(char)
        index += 1
    raise ValueError("Unterminated textproto string literal")


def _read_concatenated_string(source: str, start_index: int) -> tuple[str, int]:
    """Reads one or more adjacent quoted textproto string literals."""
    fragments: list[str] = []
    index = start_index
    length = len(source)
    while index < length and source[index] in ('"', "'"):
        literal, index = _read_quoted_string(source, index)
        fragments.append(literal)
        while index < length:
            if source[index] in " \t\r\n":
                index += 1
            elif source[index] == "#":
                while index < length and source[index] != "\n":
                    index += 1
            else:
                break
    return "".join(fragments), index


def _extract_textproto_fields(raw_text: str) -> _FirmwareConfigFields:
    """Extracts firmware URI fields from a firmware-config .txtpb payload."""
    value_by_path: dict[str, str] = {}
    block_stack: list[str] = []
    current_identifier = ""
    index = 0
    length = len(raw_text)

    while index < length:
        char = raw_text[index]
        if char in " \t\r\n,:;":
            index += 1
            continue
        if char == "#":
            while index < length and raw_text[index] != "\n":
                index += 1
            continue
        if char == "{":
            block_stack.append(current_identifier)
            current_identifier = ""
            index += 1
            continue
        if char == "}":
            if not block_stack:
                raise ValueError("Unexpected '}' in textproto")
            block_stack.pop()
            current_identifier = ""
            index += 1
            continue
        if char in ('"', "'"):
            literal, index = _read_concatenated_string(raw_text, index)
            field_path = ".".join((*block_stack, current_identifier))
            value_by_path[field_path] = literal
            current_identifier = ""
            continue

        token_start = index
        while index < length and raw_text[index] not in " \t\r\n:{}#\"',;":
            index += 1
        token = raw_text[token_start:index]
        current_identifier = "" if current_identifier else token

    if block_stack:
        raise ValueError("Unclosed '{' block in textproto")
    return _FirmwareConfigFields(
        model=value_by_path.get("model", ""),
        ap_ro_uri=value_by_path.get("ap_firmware.ro_firmware.uri", ""),
        ap_rw_uri=value_by_path.get("ap_firmware.rw_firmware.uri", ""),
        ec_ro_uri=value_by_path.get("ec_firmware.ro_firmware.uri", ""),
        ec_rw_uri=value_by_path.get("ec_firmware.rw_firmware.uri", ""),
        ap_for_ec_rw_uri=value_by_path.get("ap_firmware_for_ec_rw.uri", ""),
    )


def _resolve_slot_metadata_pairs(
    relative_path: pathlib.Path, fields: _FirmwareConfigFields
) -> tuple[
    str, tuple[tuple[str, bad_firmware_uris.ArchiveMetadata | None], ...]
]:
    """Resolves fallback platform and effective (slot_kind, metadata) pairs."""
    ap_ro = bad_firmware_uris.parse_pinned_archive_uri(fields.ap_ro_uri)
    ap_rw = bad_firmware_uris.parse_pinned_archive_uri(fields.ap_rw_uri)
    ec_ro = bad_firmware_uris.parse_pinned_archive_uri(fields.ec_ro_uri)
    ec_rw = bad_firmware_uris.parse_pinned_archive_uri(fields.ec_rw_uri)
    ap_for_ec_rw = bad_firmware_uris.parse_pinned_archive_uri(
        fields.ap_for_ec_rw_uri
    )
    file_platform = ""
    for candidate in (ap_ro, ap_rw, ec_ro, ec_rw, ap_for_ec_rw):
        if candidate is not None and candidate.platform:
            file_platform = candidate.platform
            break
    if not file_platform and relative_path.parent != pathlib.Path("."):
        file_platform = (
            relative_path.parent.name.strip()
            .removesuffix("-kernelnext")
            .lower()
        )
    effective_ap_rw = (
        ap_ro if ap_rw is None and not fields.ap_rw_uri.strip() else ap_rw
    )
    effective_ec_rw = bad_firmware_uris.select_effective_ec_rw(
        ap_ro, ap_rw, ec_ro, ec_rw, ap_for_ec_rw
    )
    return file_platform, (
        ("ap-ro", ap_ro),
        ("ap-rw", effective_ap_rw),
        ("ec-ro", ec_ro),
        ("ec-rw", effective_ec_rw),
    )


def parse_firmware_config_textproto(
    relative_path: pathlib.Path, raw_text: str
) -> tuple[bad_firmware_models.PinnedSlot, ...]:
    """Parses a firmware-config .txtpb file into effective PinnedSlots."""
    fields = _extract_textproto_fields(raw_text)
    lower_model = (fields.model.strip() or relative_path.stem).lower()
    base_model = lower_model.split("-", 1)[0]
    variant = lower_model if lower_model != base_model else ""
    file_platform, slot_pairs = _resolve_slot_metadata_pairs(
        relative_path, fields
    )

    slots: list[bad_firmware_models.PinnedSlot] = []
    for slot_kind, metadata in slot_pairs:
        if metadata is None:
            continue
        targets = tuple(
            dict.fromkeys(
                target_name
                for target_name in (metadata.target, base_model, variant)
                if target_name
            )
        )
        slots.append(
            bad_firmware_models.PinnedSlot(
                model=base_model,
                platform=metadata.platform or file_platform,
                slot_kind=slot_kind,
                firmware_version=metadata.firmware_version,
                config_path=relative_path,
                targets=targets,
                branch=metadata.branch,
                archive_uri=metadata.archive_uri,
                variant=variant,
            )
        )
    return tuple(slots)
