# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for bad_firmware_models."""

from __future__ import annotations

import pathlib
import unittest

from presubmit.firmware import bad_firmware_models


class BadFirmwareModelsTest(unittest.TestCase):
    """Tests BadFirmwareRecord version, slot, and branch compatibility."""

    def test_given_subbranch_record_when_branch_empty_then_filters_minor(
        self,
    ) -> None:
        """Verifies sub-branch records reject other minor branch versions."""
        zero = bad_firmware_models.FirmwareVersion(0, 0, 0)
        record = bad_firmware_models.BadFirmwareRecord(
            1,
            549833726,
            "Broken PDC",
            "BLOCK",
            "nissa",
            "trulo",
            "ap-rw",
            "firmware-trulo-15217.771.B",
            zero,
        )
        config_path = pathlib.Path("generated/config.jsonproto")
        other_slot = bad_firmware_models.PinnedSlot(
            "trulo",
            "nissa",
            "ap-rw",
            bad_firmware_models.FirmwareVersion(15217, 630, 287),
            config_path,
        )
        matching_slot = bad_firmware_models.PinnedSlot(
            "trulo",
            "nissa",
            "ap-rw",
            bad_firmware_models.FirmwareVersion(15217, 771, 148),
            config_path,
        )
        self.assertFalse(record.matches_slot(other_slot, "trulo"))
        self.assertTrue(record.matches_slot(matching_slot, "trulo"))

    def test_given_whole_chip_ap_record_when_matched_then_covers_ap_rw(
        self,
    ) -> None:
        """Verifies whole-chip 'ap' record matches 'ap-rw' but not 'ec-rw'."""
        candidate_version = bad_firmware_models.FirmwareVersion(16850, 0, 0)
        record = bad_firmware_models.BadFirmwareRecord(
            2,
            571108605,
            "Boot hang",
            "BLOCK",
            "brya",
            "",
            "ap",
            "snapshot",
            bad_firmware_models.FirmwareVersion(16800, 0, 0),
        )
        config_path = pathlib.Path("brya/aviko.txtpb")
        ap_slot = bad_firmware_models.PinnedSlot(
            "aviko", "brya", "ap-rw", candidate_version, config_path
        )
        ec_slot = bad_firmware_models.PinnedSlot(
            "aviko", "brya", "ec-rw", candidate_version, config_path
        )
        self.assertTrue(record.matches_slot(ap_slot, "aviko"))
        self.assertFalse(record.matches_slot(ec_slot, "aviko"))

    def test_given_enforcement_levels_when_checked_then_follow_hierarchy(
        self,
    ) -> None:
        """Verifies canonicalization and release predicates for all 5 levels."""
        cases = (
            ("BLOCK_FLASH", "BLOCK_FLASH", True, False),
            (" block_flash ", "BLOCK_FLASH", True, False),
            ("BLOCK_TEST", "BLOCK_TEST", True, False),
            ("BLOCK", "BLOCK_TEST", True, False),
            ("BLOCK_RELEASE", "BLOCK_RELEASE", True, False),
            ("WARN_RELEASE", "WARN_RELEASE", False, True),
            ("WARN", "WARN_RELEASE", False, True),
            ("INFORM", "INFORM", False, False),
            ("UNKNOWN", "UNKNOWN", False, False),
        )
        for (
            raw_enforcement,
            expected_canonical,
            expected_blocks,
            expected_warns,
        ) in cases:
            with self.subTest(raw_enforcement=raw_enforcement):
                self.assertEqual(
                    bad_firmware_models.canonicalize_enforcement(
                        raw_enforcement
                    ),
                    expected_canonical,
                )
                self.assertEqual(
                    bad_firmware_models.blocks_release(raw_enforcement),
                    expected_blocks,
                )
                self.assertEqual(
                    bad_firmware_models.warns_release(raw_enforcement),
                    expected_warns,
                )


if __name__ == "__main__":
    unittest.main()
