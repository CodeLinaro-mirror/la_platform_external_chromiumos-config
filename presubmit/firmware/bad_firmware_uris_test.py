# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for bad_firmware_uris."""

from __future__ import annotations

import unittest

from presubmit.firmware import bad_firmware_models
from presubmit.firmware import bad_firmware_uris


class BadFirmwareUrisTest(unittest.TestCase):
    """Tests archive URI extraction and pack_firmware EC RW selection."""

    def test_given_bcs_and_archive_uris_when_parsed_then_extracts_metadata(
        self,
    ) -> None:
        """Verifies BCS and firmware-image-archive URI metadata extraction."""
        bcs_uri = (
            "gs://chromeos-binaries/HOME/bcs-brya-private/overlay-brya-private/"
            "chromeos-base/chromeos-firmware-brya/Skolas.14505.681.0.tbz2"
        )
        bcs_version = bad_firmware_models.FirmwareVersion(14505, 681, 0)
        self.assertEqual(
            bad_firmware_uris.parse_pinned_archive_uri(bcs_uri),
            bad_firmware_uris.ArchiveMetadata(
                "brya", "skolas", "", bcs_version, bcs_uri
            ),
        )
        short_bcs_uri = "bcs://Skolas.14505.681.0.tbz2"
        self.assertEqual(
            bad_firmware_uris.parse_pinned_archive_uri(short_bcs_uri),
            bad_firmware_uris.ArchiveMetadata(
                "", "skolas", "", bcs_version, short_bcs_uri
            ),
        )

        archive_uri = (
            "gs://firmware-image-archive/fatcat/firmware-fatcat-16650.B/"
            "16650.212.0/lapis.16650.212.0.tar.bz2"
        )
        archive_version = bad_firmware_models.FirmwareVersion(16650, 212, 0)
        self.assertEqual(
            bad_firmware_uris.parse_pinned_archive_uri(archive_uri),
            bad_firmware_uris.ArchiveMetadata(
                "fatcat",
                "lapis",
                "firmware-fatcat-16650.B",
                archive_version,
                archive_uri,
            ),
        )

    def test_given_zephyr_ec_major_mismatch_when_selected_then_keeps_ec_ro(
        self,
    ) -> None:
        """Verifies Zephyr EC major version mismatch keeps EC RO for EC RW."""
        ap_ro = bad_firmware_uris.ArchiveMetadata(
            "nissa",
            "trulo",
            "",
            bad_firmware_models.FirmwareVersion(15217, 771, 148),
        )
        ap_rw = bad_firmware_uris.ArchiveMetadata(
            "nissa",
            "trulo",
            "",
            bad_firmware_models.FirmwareVersion(15217, 771, 200),
        )
        ec_ro = bad_firmware_uris.ArchiveMetadata(
            "nissa",
            "trulo-ti",
            "",
            bad_firmware_models.FirmwareVersion(16285, 0, 0),
        )
        self.assertEqual(
            bad_firmware_uris.select_effective_ec_rw(ap_ro, ap_rw, ec_ro, None),
            ec_ro,
        )


if __name__ == "__main__":
    unittest.main()
