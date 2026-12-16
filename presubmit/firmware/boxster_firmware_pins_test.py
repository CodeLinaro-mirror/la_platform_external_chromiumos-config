# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for boxster_firmware_pins."""

from __future__ import annotations

import dataclasses
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from presubmit.firmware import bad_firmware_eval
from presubmit.firmware import bad_firmware_gerrit
from presubmit.firmware import bad_firmware_models
from presubmit.firmware import bad_firmware_spanner
from presubmit.firmware import boxster_firmware_pins


@dataclasses.dataclass(frozen=True)
class FakeAffectedFile:
    """Minimal depot_tools AffectedFile test double."""

    local_path: str

    def LocalPath(self) -> str:  # pylint: disable=invalid-name
        """Returns repository-relative path."""
        return self.local_path


@dataclasses.dataclass(frozen=True)
class FakeChange:
    """Minimal depot_tools Change test double."""

    footers_by_key: dict[str, list[str]]

    def GitFootersFromDescription(  # pylint: disable=invalid-name
        self,
    ) -> dict[str, list[str]]:
        """Returns parsed git footers."""
        return self.footers_by_key


class FakeInputApi:
    """Minimal depot_tools InputApi test double."""

    def __init__(
        self,
        repo_root: pathlib.Path,
        local_paths: tuple[str, ...],
        footers_by_key: dict[str, list[str]] | None = None,
        is_committing: bool = True,
    ) -> None:
        """Initializes the instance."""
        self._repo_root = repo_root
        self._affected = tuple(
            FakeAffectedFile(local_path) for local_path in local_paths
        )
        self.change = FakeChange(footers_by_key or {})
        self.is_committing = is_committing

    def AffectedFiles(  # pylint: disable=invalid-name
        self, include_deletes: bool = True
    ) -> tuple[FakeAffectedFile, ...]:
        """Returns affected files in the change."""
        del include_deletes
        return self._affected

    def PresubmitLocalPath(self) -> str:  # pylint: disable=invalid-name
        """Returns repository root path."""
        return str(self._repo_root)


class FakeOutputApi:
    """Minimal depot_tools OutputApi test double."""

    @staticmethod
    def PresubmitError(  # pylint: disable=invalid-name
        message: str,
    ) -> tuple[str, str]:
        """Creates an error tuple."""
        return ("ERROR", message)

    @staticmethod
    def PresubmitPromptWarning(  # pylint: disable=invalid-name
        message: str,
    ) -> tuple[str, str]:
        """Creates a warning tuple."""
        return ("WARN", message)

    @staticmethod
    def PresubmitNotifyResult(  # pylint: disable=invalid-name
        message: str,
    ) -> tuple[str, str]:
        """Creates a notify tuple."""
        return ("NOTIFY", message)


_TRULO_BOXSTER_DOC = {
    "designList": [
        {
            "id": {
                "value": "Trulo_TI_PDC",
                "modelNameDesignIdOverride": {"value": "Trulo"},
            }
        }
    ],
    "softwareConfigs": [
        {
            "designConfigId": {"value": "Trulo_TI_PDC:1"},
            "firmware": {
                "mainRoPayload": {
                    "firmwareImagePath": {
                        "path": (
                            "gs://firmware-image-archive/nissa/"
                            "firmware-trulo-15217.771.B/15217.771.148/"
                            "trulo.15217.771.148.tar.bz2"
                        )
                    }
                }
            },
        }
    ],
}

_IMPLICIT_BCS_BOXSTER_DOC = {
    "designList": [{"id": {"value": "Lotso"}}],
    "softwareConfigs": [
        {
            "designConfigId": {"value": "Lotso:1"},
            "firmware": {
                "mainRoPayload": {
                    "firmwareImageName": "Lotso",
                    "version": {"major": 16080, "minor": 709, "patch": 0},
                }
            },
        }
    ],
}


class BoxsterFirmwarePinsTest(unittest.TestCase):
    """Tests Boxster config parsing and presubmit BLOCK/force handling."""

    def test_given_bad_boxster_pin_when_checked_then_requires_override_label(
        self,
    ) -> None:
        """Verifies BLOCK warns on upload and needs Gerrit label on CQ."""
        mock_read_base = self.enterContext(
            mock.patch.object(
                bad_firmware_eval, "read_git_base_file", autospec=True
            )
        )
        mock_query_records = self.enterContext(
            mock.patch.object(
                bad_firmware_spanner,
                "query_bad_firmware_records",
                autospec=True,
            )
        )
        mock_check_label = self.enterContext(
            mock.patch.object(
                bad_firmware_gerrit, "check_override_label", autospec=True
            )
        )
        mock_read_base.return_value = json.dumps({"softwareConfigs": []})
        mock_query_records.return_value = (
            bad_firmware_models.BadFirmwareRecord(
                regression_id=1,
                primary_issue_id=549833726,
                impact_summary="Broken PDC update",
                enforcement="BLOCK",
                platform="nissa",
                target="trulo",
                kind="ap-rw",
                branch="firmware-trulo-15217.771.B",
                first_version=bad_firmware_models.FirmwareVersion(0, 0, 0),
            ),
        )
        mock_check_label.return_value = bad_firmware_gerrit.OverrideLabelCheck(
            approved=False
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root = pathlib.Path(temp_dir) / "nissa" / "trulo"
            (repo_root / "generated").mkdir(parents=True)
            (repo_root / "generated" / "config.jsonproto").write_text(
                json.dumps(_TRULO_BOXSTER_DOC), encoding="utf-8"
            )
            upload_results = (
                boxster_firmware_pins.check_boxster_pinned_firmware(
                    FakeInputApi(
                        repo_root,
                        ("generated/config.jsonproto",),
                        is_committing=False,
                    ),
                    FakeOutputApi(),
                )
            )
            self.assertEqual(upload_results[0][0], "WARN")
            mock_check_label.assert_not_called()

            # Force-Bad-Firmware footer alone does not bypass BLOCK on CQ.
            footer_results = (
                boxster_firmware_pins.check_boxster_pinned_firmware(
                    FakeInputApi(
                        repo_root,
                        ("generated/config.jsonproto",),
                        {"Force-Bad-Firmware": ["Emergency rollback"]},
                        is_committing=True,
                    ),
                    FakeOutputApi(),
                )
            )
            self.assertEqual(footer_results[0][0], "ERROR")

            mock_check_label.return_value = (
                bad_firmware_gerrit.OverrideLabelCheck(approved=True)
            )
            overridden_results = (
                boxster_firmware_pins.check_boxster_pinned_firmware(
                    FakeInputApi(
                        repo_root,
                        ("generated/config.jsonproto",),
                        is_committing=True,
                    ),
                    FakeOutputApi(),
                )
            )
            self.assertEqual(overridden_results[0][0], "WARN")

    @mock.patch.object(
        bad_firmware_spanner, "query_bad_firmware_records", autospec=True
    )
    @mock.patch.object(bad_firmware_eval, "read_git_base_file", autospec=True)
    def test_given_unchanged_config_when_all_files_then_skips_spanner(
        self,
        mock_read_base: mock.MagicMock,
        mock_query_records: mock.MagicMock,
    ) -> None:
        """Verifies untouched config.jsonproto skips Spanner."""
        raw_document = json.dumps(_TRULO_BOXSTER_DOC)
        mock_read_base.return_value = raw_document
        with tempfile.TemporaryDirectory() as temporary_dir:
            repo_root = pathlib.Path(temporary_dir) / "nissa" / "trulo"
            (repo_root / "generated").mkdir(parents=True)
            (repo_root / "generated" / "config.jsonproto").write_text(
                raw_document, encoding="utf-8"
            )
            results = boxster_firmware_pins.check_boxster_pinned_firmware(
                FakeInputApi(repo_root, ("generated/config.jsonproto",)),
                FakeOutputApi(),
            )
            self.assertEqual(results, [])
            mock_query_records.assert_not_called()

    @mock.patch.dict("os.environ", {"LUCI_CONTEXT": ""}, clear=False)
    @mock.patch.object(
        bad_firmware_spanner, "query_bad_firmware_records", autospec=True
    )
    @mock.patch.object(bad_firmware_eval, "read_git_base_file", autospec=True)
    def test_given_new_bcs_boxster_pin_when_offline_then_still_blocks(
        self,
        mock_read_base: mock.MagicMock,
        mock_query_records: mock.MagicMock,
    ) -> None:
        """Verifies implicit BCS pin blocks locally even without Spanner."""
        mock_read_base.return_value = json.dumps({"softwareConfigs": []})
        mock_query_records.side_effect = (
            bad_firmware_spanner.SpannerAccessUnavailableError("403")
        )
        with tempfile.TemporaryDirectory() as temporary_dir:
            repo_root = pathlib.Path(temporary_dir) / "brox" / "lotso"
            (repo_root / "generated").mkdir(parents=True)
            (repo_root / "generated" / "config.jsonproto").write_text(
                json.dumps(_IMPLICIT_BCS_BOXSTER_DOC), encoding="utf-8"
            )
            unforced_results = (
                boxster_firmware_pins.check_boxster_pinned_firmware(
                    FakeInputApi(repo_root, ("generated/config.jsonproto",)),
                    FakeOutputApi(),
                )
            )
            self.assertIn("ERROR", [kind for kind, _ in unforced_results])
            self.assertIn("NOTIFY", [kind for kind, _ in unforced_results])

            forced_results = (
                boxster_firmware_pins.check_boxster_pinned_firmware(
                    FakeInputApi(
                        repo_root,
                        ("generated/config.jsonproto",),
                        {"Force-Bcs-Pin": ["Legacy"]},
                    ),
                    FakeOutputApi(),
                )
            )
            self.assertNotIn("ERROR", [kind for kind, _ in forced_results])
            self.assertIn("WARN", [kind for kind, _ in forced_results])
            self.assertIn("NOTIFY", [kind for kind, _ in forced_results])


if __name__ == "__main__":
    unittest.main()
