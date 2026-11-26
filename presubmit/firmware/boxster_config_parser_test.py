# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for boxster_config_parser."""

from __future__ import annotations

import json
import pathlib
import unittest

from presubmit.firmware import bad_firmware_models
from presubmit.firmware import boxster_config_parser


class BoxsterConfigParserTest(unittest.TestCase):
    """Tests Boxster design overrides and zero-placeholder filtering."""

    def test_given_override_and_zero_placeholder_when_parsed_then_filters(
        self,
    ) -> None:
        """Verifies modelNameDesignIdOverride applies and 0.0.0 is skipped."""
        raw = json.dumps(
            {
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
                                "firmwareImageName": "Trulo",
                                "version": {
                                    "major": 15217,
                                    "minor": 771,
                                    "patch": 148,
                                },
                            },
                            "mainRwPayload": {
                                "version": {"major": 0, "minor": 0, "patch": 0}
                            },
                        },
                    }
                ],
            }
        )
        slots = boxster_config_parser.parse_boxster_config_json(
            "nissa", pathlib.Path("generated/config.jsonproto"), raw
        )
        self.assertEqual(len(slots), 2)
        self.assertEqual(slots[0].model, "trulo")
        self.assertEqual(slots[0].variant, "trulo_ti_pdc")
        self.assertEqual(
            slots[1].firmware_version,
            bad_firmware_models.FirmwareVersion(15217, 771, 148),
        )


if __name__ == "__main__":
    unittest.main()
