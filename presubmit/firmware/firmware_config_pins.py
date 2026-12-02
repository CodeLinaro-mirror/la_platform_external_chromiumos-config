# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Presubmit check for chromeos/firmware-config .txtpb firmware pins."""

from __future__ import annotations

from collections.abc import Sequence
import pathlib
from typing import Any

from presubmit.firmware import bad_firmware_eval
from presubmit.firmware import bad_firmware_models
from presubmit.firmware import bad_firmware_spanner
from presubmit.firmware import firmware_config_parser


def _collect_changed_txtpb_slots(
    repo_root: pathlib.Path, affected_files: Sequence[Any]
) -> tuple[bad_firmware_models.PinnedSlot, ...]:
    """Collects added or modified PinnedSlots across affected .txtpb files."""
    changed_slots: list[bad_firmware_models.PinnedSlot] = []
    for affected in affected_files:
        relative_path = pathlib.Path(affected.LocalPath())
        full_path = repo_root / relative_path
        if relative_path.suffix.lower() != ".txtpb" or not full_path.is_file():
            continue
        after_text = full_path.read_text(encoding="utf-8")
        before_text = bad_firmware_eval.read_git_base_file(
            repo_root, relative_path
        )
        if before_text == after_text:
            continue
        after_slots = firmware_config_parser.parse_firmware_config_textproto(
            relative_path, after_text
        )
        before_slots = (
            firmware_config_parser.parse_firmware_config_textproto(
                relative_path, before_text
            )
            if before_text is not None
            else ()
        )
        changed_slots.extend(
            bad_firmware_eval.diff_pinned_slots(before_slots, after_slots)
        )
    return tuple(changed_slots)


def check_firmware_config_pins(input_api: Any, output_api: Any) -> list[Any]:
    """Checks modified .txtpb files in firmware-config against Spanner."""
    repo_root = pathlib.Path(input_api.PresubmitLocalPath())
    changed_slots = _collect_changed_txtpb_slots(
        repo_root, input_api.AffectedFiles(include_deletes=False)
    )
    if not changed_slots:
        return []

    results = bad_firmware_eval.format_outcome_results(
        output_api,
        bad_firmware_eval.evaluate_bcs_pins(
            changed_slots,
            force=bad_firmware_eval.has_commit_footer(
                input_api, bad_firmware_eval.FORCE_BCS_PIN_FOOTER
            ),
        ),
    )

    platforms = {slot.platform for slot in changed_slots if slot.platform}
    query_platform = next(iter(platforms)) if len(platforms) == 1 else ""
    try:
        bad_records = bad_firmware_spanner.query_bad_firmware_records(
            query_platform
        )
    except bad_firmware_spanner.SpannerAccessUnavailableError as auth_error:
        results.extend(
            bad_firmware_eval.format_spanner_unavailable_results(
                output_api, auth_error
            )
        )
        return results

    results.extend(
        bad_firmware_eval.format_outcome_results(
            output_api,
            bad_firmware_eval.evaluate_pinned_slots(
                changed_slots,
                bad_records,
                force=bad_firmware_eval.has_force_bad_firmware_footer(
                    input_api
                ),
            ),
        )
    )
    return results
