# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for firmware_config_pins."""

from __future__ import annotations

import pathlib
import tempfile
import unittest
from unittest import mock

from presubmit.firmware import bad_firmware_eval
from presubmit.firmware import bad_firmware_models
from presubmit.firmware import bad_firmware_spanner
from presubmit.firmware import boxster_firmware_pins_test
from presubmit.firmware import firmware_config_pins


class FirmwareConfigPinsTest(unittest.TestCase):
    """Tests firmware-config .txtpb presubmit BLOCK and force override."""

    @mock.patch.object(
        bad_firmware_spanner, "query_bad_firmware_records", autospec=True
    )
    @mock.patch.object(bad_firmware_eval, "read_git_base_file", autospec=True)
    def test_given_bad_txtpb_pin_when_checked_then_blocks_until_forced(
        self,
        mock_read_base: mock.MagicMock,
        mock_query_records: mock.MagicMock,
    ) -> None:
        """Verifies bad .txtpb pin blocks until Force-Bad-Firmware is set."""
        mock_read_base.return_value = ""
        mock_query_records.return_value = (
            bad_firmware_models.BadFirmwareRecord(
                regression_id=1,
                primary_issue_id=549841408,
                impact_summary="Broken PDC update",
                enforcement="BLOCK",
                platform="brya",
                target="skolas",
                kind="ap-rw",
                branch="",
                first_version=bad_firmware_models.FirmwareVersion(
                    14505, 885, 0
                ),
            ),
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root = pathlib.Path(temp_dir)
            (repo_root / "brya").mkdir()
            (repo_root / "brya" / "aviko.txtpb").write_text(
                'model: "aviko"\n'
                "ap_firmware { rw_firmware { "
                'uri: "gs://firmware-image-archive/brya/'
                "firmware-brya-14505.885.B/14505.885.157/"
                'skolas.14505.885.157.tar.bz2" } }\n',
                encoding="utf-8",
            )
            unforced_results = firmware_config_pins.check_firmware_config_pins(
                boxster_firmware_pins_test.FakeInputApi(
                    repo_root, ("brya/aviko.txtpb",)
                ),
                boxster_firmware_pins_test.FakeOutputApi(),
            )
            self.assertEqual(unforced_results[0][0], "ERROR")

            forced_results = firmware_config_pins.check_firmware_config_pins(
                boxster_firmware_pins_test.FakeInputApi(
                    repo_root,
                    ("brya/aviko.txtpb",),
                    {"Force-Bad-Firmware": ["Rollback"]},
                ),
                boxster_firmware_pins_test.FakeOutputApi(),
            )
            self.assertEqual(forced_results[0][0], "WARN")

    @mock.patch.object(
        bad_firmware_spanner, "query_bad_firmware_records", autospec=True
    )
    @mock.patch.object(bad_firmware_eval, "read_git_base_file", autospec=True)
    def test_given_new_bcs_txtpb_pin_when_checked_then_blocks_until_forced(
        self,
        mock_read_base: mock.MagicMock,
        mock_query_records: mock.MagicMock,
    ) -> None:
        """Verifies new BCS .txtpb pin blocks unless Force-Bcs-Pin is set."""
        mock_read_base.return_value = ""
        mock_query_records.return_value = ()
        with tempfile.TemporaryDirectory() as temporary_dir:
            repo_root = pathlib.Path(temporary_dir)
            (repo_root / "brya").mkdir()
            (repo_root / "brya" / "aviko.txtpb").write_text(
                'model: "aviko"\n'
                "ap_firmware { rw_firmware { "
                'uri: "gs://chromeos-binaries/HOME/bcs-brya-private/'
                "overlay-brya-private/chromeos-base/chromeos-firmware-brya/"
                'Skolas.14505.885.157.tbz2" } }\n',
                encoding="utf-8",
            )
            unforced_results = firmware_config_pins.check_firmware_config_pins(
                boxster_firmware_pins_test.FakeInputApi(
                    repo_root, ("brya/aviko.txtpb",)
                ),
                boxster_firmware_pins_test.FakeOutputApi(),
            )
            self.assertEqual(unforced_results[0][0], "ERROR")
            self.assertNotIn("Force-Bcs-Pin", unforced_results[0][1])

            forced_results = firmware_config_pins.check_firmware_config_pins(
                boxster_firmware_pins_test.FakeInputApi(
                    repo_root,
                    ("brya/aviko.txtpb",),
                    {"Force-Bcs-Pin": ["Legacy RO"]},
                ),
                boxster_firmware_pins_test.FakeOutputApi(),
            )
            self.assertEqual(forced_results[0][0], "WARN")

    @mock.patch.object(
        bad_firmware_spanner, "query_bad_firmware_records", autospec=True
    )
    @mock.patch.object(bad_firmware_eval, "read_git_base_file", autospec=True)
    def test_given_unchanged_bcs_ro_when_rw_changes_then_allows_legacy_bcs(
        self,
        mock_read_base: mock.MagicMock,
        mock_query_records: mock.MagicMock,
    ) -> None:
        """Verifies untouched legacy BCS RO stays allowed on RW-only update."""
        legacy_ro = (
            'model: "aviko"\n'
            "ap_firmware {\n"
            "  ro_firmware { "
            'uri: "gs://chromeos-binaries/HOME/bcs-brya-private/'
            'overlay-brya-private/Skolas.14505.885.100.tbz2" }\n'
        )
        mock_read_base.return_value = legacy_ro + "}\n"
        mock_query_records.return_value = ()
        with tempfile.TemporaryDirectory() as temporary_dir:
            repo_root = pathlib.Path(temporary_dir)
            (repo_root / "brya").mkdir()
            (repo_root / "brya" / "aviko.txtpb").write_text(
                legacy_ro + "  rw_firmware { "
                'uri: "gs://firmware-image-archive/brya/'
                "firmware-brya-14505.885.B/14505.885.157/"
                'skolas.14505.885.157.tar.bz2" }\n}\n',
                encoding="utf-8",
            )
            results = firmware_config_pins.check_firmware_config_pins(
                boxster_firmware_pins_test.FakeInputApi(
                    repo_root, ("brya/aviko.txtpb",)
                ),
                boxster_firmware_pins_test.FakeOutputApi(),
            )
            self.assertEqual(results, [])


if __name__ == "__main__":
    unittest.main()
