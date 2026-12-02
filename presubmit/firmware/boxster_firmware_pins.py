# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Presubmit check for Boxster generated/config.jsonproto firmware pins."""

from __future__ import annotations

from collections.abc import Mapping
import json
import pathlib
from typing import Any

from presubmit.firmware import bad_firmware_eval
from presubmit.firmware import bad_firmware_spanner
from presubmit.firmware import boxster_config_parser


_GENERATED_CONFIG_PATH = pathlib.Path("generated/config.jsonproto")
_PROGRAM_CONFIG_PATH = pathlib.Path("program/generated/config.jsonproto")


def _resolve_boxster_platform(repo_root: pathlib.Path) -> str:
    """Resolves the lowercase program/board name for a Boxster project repo."""
    program_file = repo_root / _PROGRAM_CONFIG_PATH
    if program_file.is_file():
        program_doc: Mapping[str, Any] = json.loads(
            program_file.read_text(encoding="utf-8")
        )
        program_list = program_doc.get("programList") or ()
        if program_list:
            name = str(program_list[0].get("name") or "").strip().lower()
            if name:
                return name
    return repo_root.parent.name.strip().lower()


def check_boxster_pinned_firmware(input_api: Any, output_api: Any) -> list[Any]:
    """Checks modified Boxster config.jsonproto pins against Spanner."""
    affected_paths = {
        pathlib.Path(affected.LocalPath())
        for affected in input_api.AffectedFiles(include_deletes=False)
    }
    if _GENERATED_CONFIG_PATH not in affected_paths:
        return []
    repo_root = pathlib.Path(input_api.PresubmitLocalPath())
    current_file = repo_root / _GENERATED_CONFIG_PATH
    if not current_file.is_file():
        return []

    after_text = current_file.read_text(encoding="utf-8")
    before_text = bad_firmware_eval.read_git_base_file(
        repo_root, _GENERATED_CONFIG_PATH
    )
    if before_text == after_text:
        return []
    platform = _resolve_boxster_platform(repo_root)
    after_slots = boxster_config_parser.parse_boxster_config_json(
        platform,
        _GENERATED_CONFIG_PATH,
        after_text,
    )
    before_slots = (
        boxster_config_parser.parse_boxster_config_json(
            platform, _GENERATED_CONFIG_PATH, before_text
        )
        if before_text is not None
        else ()
    )
    changed_slots = bad_firmware_eval.diff_pinned_slots(
        before_slots, after_slots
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

    try:
        bad_records = bad_firmware_spanner.query_bad_firmware_records(platform)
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
