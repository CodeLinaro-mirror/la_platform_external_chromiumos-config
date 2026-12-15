# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for bad_firmware_eval."""

from __future__ import annotations

import pathlib
import unittest
from unittest import mock

from presubmit.firmware import bad_firmware_eval
from presubmit.firmware import bad_firmware_models


class _FakeOutputApi:
    """Minimal OutputApi double capturing error and notify calls."""

    @staticmethod
    def PresubmitError(  # pylint: disable=invalid-name
        message: str,
    ) -> tuple[str, str]:
        """Creates an error tuple."""
        return ("ERROR", message)

    @staticmethod
    def PresubmitNotifyResult(  # pylint: disable=invalid-name
        message: str,
    ) -> tuple[str, str]:
        """Creates a notify tuple."""
        return ("NOTIFY", message)


def _make_slot(
    slot_kind: str,
    patch: int,
    targets: tuple[str, ...] = (),
    branch: str = "",
) -> bad_firmware_models.PinnedSlot:
    """Constructs a test PinnedSlot for brya/aviko."""
    version = bad_firmware_models.FirmwareVersion(14505, 885, patch)
    return bad_firmware_models.PinnedSlot(
        "aviko",
        "brya",
        slot_kind,
        version,
        pathlib.Path("a.txtpb"),
        targets,
        branch=branch,
    )


class BadFirmwareEvalTest(unittest.TestCase):
    """Tests slot diffing and BLOCK/WARN evaluation."""

    def test_given_unchanged_and_changed_slots_when_diffed_then_keeps_changed(
        self,
    ) -> None:
        """Verifies diff_pinned_slots omits unchanged slots and SKUs."""
        ro_slot = _make_slot("ap-ro", 0)
        sku1_rw = _make_slot("ap-rw", 10)
        sku2_old_rw = _make_slot("ap-rw", 20)
        sku2_new_rw = _make_slot("ap-rw", 30)
        self.assertEqual(
            bad_firmware_eval.diff_pinned_slots(
                (ro_slot, sku1_rw, sku2_old_rw),
                (ro_slot, sku1_rw, sku2_new_rw),
            ),
            (sku2_new_rw,),
        )

    def test_given_block_and_warn_records_when_evaluated_then_formats_messages(
        self,
    ) -> None:
        """Verifies BLOCK and WARN formatting with force override."""
        pinned_slot = _make_slot(
            "ap-rw",
            157,
            targets=("skolas", "aviko"),
            branch="firmware-brya-14505.885.B",
        )
        first_version = bad_firmware_models.FirmwareVersion(14505, 885, 0)
        last_version = bad_firmware_models.FirmwareVersion(14505, 885, 200)
        records = (
            bad_firmware_models.BadFirmwareRecord(
                1,
                549841408,
                "Broken PDC",
                "BLOCK",
                "brya",
                "skolas",
                "ap-rw",
                "",
                first_version,
                last_version,
            ),
            bad_firmware_models.BadFirmwareRecord(
                2,
                571108605,
                "Minor warning",
                "WARN",
                "brya",
                "",
                "ap",
                "",
                first_version,
            ),
        )
        unforced = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,), records, force=False
        )
        self.assertEqual(len(unforced.blocked_messages), 1)
        self.assertIn(
            "https://issuetracker.google.com/issues/549841408 (#1, BLOCK_TEST)",
            unforced.blocked_messages[0],
        )
        self.assertIn(
            "Check: fw-bugs check -platform brya -target skolas -kind ap-rw "
            "-branch firmware-brya-14505.885.B -version 14505.885.157",
            unforced.blocked_messages[0],
        )
        self.assertIn("Docs: go/cros-fw-blocking", unforced.blocked_messages[0])
        self.assertNotIn("Force-Bad-Firmware", unforced.blocked_messages[0])
        self.assertEqual(len(unforced.warning_messages), 1)
        self.assertIn("(#2, WARN_RELEASE)", unforced.warning_messages[0])
        self.assertIn(
            "Check: fw-bugs check -platform brya -target skolas -kind ap-rw "
            "-branch firmware-brya-14505.885.B -version 14505.885.157",
            unforced.warning_messages[0],
        )
        self.assertIn("Docs: go/cros-fw-blocking", unforced.warning_messages[0])
        self.assertNotIn("Force-Bad-Firmware", unforced.warning_messages[0])

        forced = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,), records, force=True
        )
        self.assertEqual(forced.blocked_messages, ())
        self.assertEqual(len(forced.warning_messages), 2)

    def test_given_five_level_enforcements_when_evaluated_then_gates_pins(
        self,
    ) -> None:
        """Verifies all 5 enforcement levels across unforced and forced runs."""
        pinned_slot = _make_slot(
            "ap-rw",
            157,
            targets=("skolas",),
            branch="firmware-brya-14505.885.B",
        )
        first_version = bad_firmware_models.FirmwareVersion(14505, 885, 0)
        level_specs = (
            (
                10,
                595740210,
                "Bricks",
                bad_firmware_models.ENFORCEMENT_BLOCK_FLASH,
            ),
            (11, 595740211, "Hang", bad_firmware_models.ENFORCEMENT_BLOCK_TEST),
            (
                12,
                595740212,
                "Unlock",
                bad_firmware_models.ENFORCEMENT_BLOCK_RELEASE,
            ),
            (
                13,
                595740213,
                "Glitch",
                bad_firmware_models.ENFORCEMENT_WARN_RELEASE,
            ),
            (14, 595740214, "Info", bad_firmware_models.ENFORCEMENT_INFORM),
        )
        records = tuple(
            bad_firmware_models.BadFirmwareRecord(
                regression_id,
                issue_id,
                summary,
                enforcement,
                "brya",
                "skolas",
                "ap-rw",
                "",
                first_version,
            )
            for regression_id, issue_id, summary, enforcement in level_specs
        )
        unforced = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,), records, force=False
        )
        self.assertEqual(len(unforced.blocked_messages), 3)
        self.assertIn("(#10, BLOCK_FLASH)", unforced.blocked_messages[0])
        self.assertIn("(#11, BLOCK_TEST)", unforced.blocked_messages[1])
        self.assertIn("(#12, BLOCK_RELEASE)", unforced.blocked_messages[2])
        self.assertEqual(len(unforced.warning_messages), 1)
        self.assertIn("(#13, WARN_RELEASE)", unforced.warning_messages[0])

        forced = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,), records, force=True
        )
        self.assertEqual(forced.blocked_messages, ())
        self.assertEqual(len(forced.warning_messages), 4)

    def test_given_branchless_slot_when_record_has_branch_then_includes_branch(
        self,
    ) -> None:
        """Verifies branchless slot uses matched record branch in check hint."""
        pinned_slot = _make_slot(
            "ec-ro", 157, targets=("hekla", "hekla_dantehorus")
        )
        record = bad_firmware_models.BadFirmwareRecord(
            22,
            593595941,
            "RO EFS2 race",
            "BLOCK",
            "brya",
            "hekla",
            "ec-ro",
            "firmware-brya-14505.885.B",
            bad_firmware_models.FirmwareVersion(14505, 885, 0),
        )
        outcome = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,), (record,), force=False
        )
        self.assertEqual(len(outcome.blocked_messages), 1)
        self.assertIn(
            "Check: fw-bugs check -platform brya -target hekla -kind ec-ro "
            "-branch firmware-brya-14505.885.B -version 14505.885.157",
            outcome.blocked_messages[0],
        )

    @mock.patch.dict("os.environ", {"LUCI_CONTEXT": ""}, clear=False)
    def test_given_local_env_when_spanner_unavailable_then_returns_notify(
        self,
    ) -> None:
        """Verifies local Spanner failure returns non-prompting notify."""
        results = bad_firmware_eval.format_spanner_unavailable_results(
            _FakeOutputApi(), OSError("403")
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0], "NOTIFY")

    @mock.patch.dict(
        "os.environ", {"LUCI_CONTEXT": "/tmp/luci.json"}, clear=False
    )
    def test_given_luci_env_when_spanner_unavailable_then_returns_error(
        self,
    ) -> None:
        """Verifies CQ Spanner failure fails closed with PresubmitError."""
        results = bad_firmware_eval.format_spanner_unavailable_results(
            _FakeOutputApi(), OSError("500")
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0], "ERROR")

    def test_given_bcs_and_archive_slots_when_checked_then_blocks_only_bcs(
        self,
    ) -> None:
        """Verifies explicit and implicit BCS pins block without footer hint."""
        version = bad_firmware_models.FirmwareVersion(14505, 885, 157)
        explicit_bcs_slot = bad_firmware_models.PinnedSlot(
            "aviko",
            "brya",
            "ap-ro",
            version,
            pathlib.Path("brya/aviko.txtpb"),
            archive_uri=(
                "gs://chromeos-binaries/HOME/bcs-brya-private/"
                "Skolas.14505.885.157.tbz2"
            ),
        )
        implicit_bcs_slot = bad_firmware_models.PinnedSlot(
            "trulo",
            "nissa",
            "ap-rw",
            version,
            pathlib.Path("generated/config.jsonproto"),
            archive_uri="",
        )
        archive_slot = bad_firmware_models.PinnedSlot(
            "aviko",
            "brya",
            "ec-rw",
            version,
            pathlib.Path("brya/aviko.txtpb"),
            archive_uri=(
                "gs://firmware-image-archive/brya/firmware-brya-14505.B/"
                "14505.885.157/skolas.EC.14505.885.157.tar.bz2"
            ),
        )
        unforced = bad_firmware_eval.evaluate_bcs_pins(
            (explicit_bcs_slot, implicit_bcs_slot, archive_slot), force=False
        )
        self.assertEqual(len(unforced.blocked_messages), 2)
        self.assertEqual(unforced.warning_messages, ())
        for message in unforced.blocked_messages:
            self.assertNotIn("Force-Bcs-Pin", message)

        forced = bad_firmware_eval.evaluate_bcs_pins(
            (explicit_bcs_slot, implicit_bcs_slot, archive_slot), force=True
        )
        self.assertEqual(forced.blocked_messages, ())
        self.assertEqual(len(forced.warning_messages), 2)


if __name__ == "__main__":
    unittest.main()
