# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for firmware_config_parser."""

from __future__ import annotations

import pathlib
import unittest

from presubmit.firmware import firmware_config_parser


class FirmwareConfigParserTest(unittest.TestCase):
    """Tests firmware-config .txtpb custom-label and URI board extraction."""

    def test_given_custom_label_txtpb_when_parsed_then_groups_base_model(
        self,
    ) -> None:
        """Verifies custom-label .txtpb resolves base model and URI board."""
        archive_uri = (
            "gs://firmware-image-archive/fatcat/firmware-fatcat-16650.B/"
            "16650.212.0/lapis.16650.212.0.tar.bz2"
        )
        slots = firmware_config_parser.parse_firmware_config_textproto(
            pathlib.Path("lapis/lapis-cl1.txtpb"),
            f'model: "lapis-cl1"\n'
            f'ap_firmware {{ ro_firmware {{ uri: "{archive_uri}" }} }}\n',
        )
        self.assertEqual(len(slots), 2)
        self.assertEqual(slots[0].model, "lapis")
        self.assertEqual(slots[0].variant, "lapis-cl1")
        self.assertEqual(slots[0].platform, "fatcat")

    def test_given_wrapped_string_uri_when_parsed_then_concatenates(
        self,
    ) -> None:
        """Verifies adjacent textproto string literals concatenate."""
        slots = firmware_config_parser.parse_firmware_config_textproto(
            pathlib.Path("brya/aviko.txtpb"),
            'model: "aviko"\n'
            "ap_firmware { rw_firmware {\n"
            '  uri: "gs://chromeos-binaries/HOME/bcs-brya-private/"\n'
            '       "overlay-brya-private/chromeos-base/"\n'
            '       "chromeos-firmware-brya/Skolas.14505.885.157.tbz2"\n'
            "} }\n",
        )
        self.assertEqual(len(slots), 2)
        self.assertEqual(slots[0].slot_kind, "ap-rw")
        self.assertEqual(
            slots[0].archive_uri,
            "gs://chromeos-binaries/HOME/bcs-brya-private/"
            "overlay-brya-private/chromeos-base/"
            "chromeos-firmware-brya/Skolas.14505.885.157.tbz2",
        )


if __name__ == "__main__":
    unittest.main()
