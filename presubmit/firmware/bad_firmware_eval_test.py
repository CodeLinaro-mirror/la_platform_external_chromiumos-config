# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for bad_firmware_eval."""

from __future__ import annotations

import pathlib
import unittest
from unittest import mock

from presubmit.firmware import bad_firmware_eval
from presubmit.firmware import bad_firmware_gerrit
from presubmit.firmware import bad_firmware_git
from presubmit.firmware import bad_firmware_models
from presubmit.firmware import boxster_firmware_pins_test


class _FakeOutputApi:
    """Minimal OutputApi double capturing error, warning, and notify calls."""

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
        return ("WARNING", message)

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
            (pinned_slot,), records
        )
        self.assertEqual(len(unforced.blocked_messages), 2)
        self.assertIn(
            "https://issuetracker.google.com/issues/549841408 (#1, BLOCK_TEST)",
            unforced.blocked_messages[0],
        )
        self.assertIn(
            "Check: fw-bugs check -platform brya -target skolas -kind ap-rw "
            "-branch firmware-brya-14505.885.B -version 14505.885.157",
            unforced.blocked_messages[0],
        )
        self.assertIn("Firmware-Block-Override+1", unforced.blocked_messages[0])
        self.assertIn("Docs: go/cros-fw-blocking", unforced.blocked_messages[0])
        self.assertNotIn("Force-Bad-Firmware", unforced.blocked_messages[0])
        self.assertIn("(#2, WARN_RELEASE)", unforced.blocked_messages[1])
        self.assertIn("Force-Bad-Firmware", unforced.blocked_messages[1])
        self.assertIn("Docs: go/cros-fw-blocking", unforced.blocked_messages[1])
        self.assertEqual(unforced.warning_messages, ())

        footer_forced = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,), records, force_warn_release=True
        )
        self.assertEqual(len(footer_forced.blocked_messages), 1)
        self.assertIn("(#1, BLOCK_TEST)", footer_forced.blocked_messages[0])
        self.assertEqual(len(footer_forced.warning_messages), 1)
        self.assertIn("(#2, WARN_RELEASE)", footer_forced.warning_messages[0])

        label_overridden = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,), records, override_block_release=True
        )
        self.assertEqual(label_overridden.blocked_messages, ())
        self.assertEqual(len(label_overridden.warning_messages), 2)

    def test_given_five_level_enforcements_when_evaluated_then_gates_pins(
        self,
    ) -> None:
        """Verifies all 5 enforcement levels across upload, footer, label."""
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
        commit_unforced = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,), records, is_committing=True
        )
        self.assertEqual(len(commit_unforced.blocked_messages), 4)
        self.assertEqual(commit_unforced.warning_messages, ())

        upload_unforced = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,), records, is_committing=False
        )
        self.assertEqual(len(upload_unforced.blocked_messages), 1)
        self.assertIn(
            "(#13, WARN_RELEASE)", upload_unforced.blocked_messages[0]
        )
        self.assertEqual(len(upload_unforced.warning_messages), 3)

        footer_only = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,),
            records,
            force_warn_release=True,
            is_committing=True,
        )
        self.assertEqual(len(footer_only.blocked_messages), 3)
        self.assertEqual(len(footer_only.warning_messages), 1)

        label_override = bad_firmware_eval.evaluate_pinned_slots(
            (pinned_slot,),
            records,
            override_block_release=True,
            is_committing=True,
        )
        self.assertEqual(label_override.blocked_messages, ())
        self.assertEqual(len(label_override.warning_messages), 4)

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
            (pinned_slot,), (record,)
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

    def test_given_blocked_pin_when_overridden_or_error_then_queries_lazily(
        self,
    ) -> None:
        """Verifies lazy Gerrit override lookup across upload, pass, error."""
        self.enterContext(
            mock.patch.dict(
                "os.environ", {"LUCI_CONTEXT": "/tmp/luci.json"}, clear=False
            )
        )
        mock_check_override = self.enterContext(
            mock.patch.object(
                bad_firmware_gerrit, "check_override_label", autospec=True
            )
        )
        pinned_slot = _make_slot(
            "ap-rw",
            157,
            targets=("skolas",),
            branch="firmware-brya-14505.885.B",
        )
        record = bad_firmware_models.BadFirmwareRecord(
            12,
            595740212,
            "Release blocker",
            bad_firmware_models.ENFORCEMENT_BLOCK_RELEASE,
            "brya",
            "skolas",
            "ap-rw",
            "",
            bad_firmware_models.FirmwareVersion(14505, 885, 0),
        )
        output_api = _FakeOutputApi()

        # Upload mode does not query Gerrit.
        upload_input = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), (), is_committing=False
        )
        upload_results = bad_firmware_eval.evaluate_pins_with_overrides(
            upload_input,
            output_api,
            pathlib.Path("/tmp"),
            (pinned_slot,),
            (record,),
        )
        self.assertEqual([kind for kind, _ in upload_results], ["WARNING"])
        mock_check_override.assert_not_called()

        # CQ with Firmware-Block-Override+1 downgrades BLOCK_RELEASE to warning.
        commit_input = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), (), is_committing=True
        )
        mock_check_override.return_value = (
            bad_firmware_gerrit.OverrideLabelCheck(approved=True)
        )
        approved_results = bad_firmware_eval.evaluate_pins_with_overrides(
            commit_input,
            output_api,
            pathlib.Path("/tmp"),
            (pinned_slot,),
            (record,),
        )
        self.assertEqual([kind for kind, _ in approved_results], ["WARNING"])

        # CQ with Gerrit error fails closed and surfaces diagnostic error.
        mock_check_override.return_value = (
            bad_firmware_gerrit.OverrideLabelCheck(
                approved=False, error_message="Gerrit HTTP 500"
            )
        )
        error_results = bad_firmware_eval.evaluate_pins_with_overrides(
            commit_input,
            output_api,
            pathlib.Path("/tmp"),
            (pinned_slot,),
            (record,),
        )
        self.assertEqual(
            [kind for kind, _ in error_results], ["ERROR", "ERROR"]
        )
        self.assertIn("Gerrit HTTP 500", error_results[1][1])

    def test_given_local_commit_when_gerrit_error_then_notifies_diagnostic(
        self,
    ) -> None:
        """Verifies local commit-mode Gerrit errors emit a notify result."""
        self.enterContext(
            mock.patch.dict("os.environ", {"LUCI_CONTEXT": ""}, clear=False)
        )
        self.enterContext(
            mock.patch.object(
                bad_firmware_gerrit,
                "check_override_label",
                autospec=True,
                return_value=bad_firmware_gerrit.OverrideLabelCheck(
                    approved=False,
                    error_message="PRESUBMIT_SKIP_NETWORK is set",
                ),
            )
        )
        pinned_slot = _make_slot("ap-rw", 157, targets=("skolas",))
        record = bad_firmware_models.BadFirmwareRecord(
            12,
            595740212,
            "Release blocker",
            bad_firmware_models.ENFORCEMENT_BLOCK_RELEASE,
            "brya",
            "skolas",
            "ap-rw",
            "",
            bad_firmware_models.FirmwareVersion(14505, 885, 0),
        )
        results = bad_firmware_eval.evaluate_pins_with_overrides(
            boxster_firmware_pins_test.FakeInputApi(
                pathlib.Path("/tmp"), (), is_committing=True
            ),
            _FakeOutputApi(),
            pathlib.Path("/tmp"),
            (pinned_slot,),
            (record,),
        )
        self.assertEqual([kind for kind, _ in results], ["ERROR", "NOTIFY"])
        self.assertIn("PRESUBMIT_SKIP_NETWORK", results[1][1])

    @mock.patch.object(
        bad_firmware_git, "read_commit_messages_since_base", autospec=True
    )
    def test_given_footer_edge_cases_when_checked_then_handles_empty_and_stacks(
        self,
        mock_read_commits: mock.MagicMock,
    ) -> None:
        """Verifies empty footers fail and git log handles Boxster stacks."""
        mock_read_commits.return_value = None

        # Empty or whitespace-only Force-Bad-Firmware reason must not pass.
        for empty_values in ([""], ["   "]):
            empty_input = boxster_firmware_pins_test.FakeInputApi(
                pathlib.Path("/tmp"), (), {"Force-Bad-Firmware": empty_values}
            )
            self.assertFalse(
                bad_firmware_eval.has_force_bad_firmware_footer(
                    empty_input, repo_root=pathlib.Path("/tmp")
                )
            )

        # Boxster CQ passes empty description; git log fallback finds trailer
        # on any commit in the stack, ignoring body text and empty trailers.
        empty_description_input = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), (), {}
        )
        mock_read_commits.return_value = (
            "Pin newer FW\n\nForce-Bad-Firmware: Emergency security fix\n"
            "BUG=b:595740219\n",
            "Parent unrelated CL\n\nBUG=b:123\n",
        )
        self.assertTrue(
            bad_firmware_eval.has_force_bad_firmware_footer(
                empty_description_input, repo_root=pathlib.Path("/tmp")
            )
        )

        # Body mention or empty trailer value in git log must not pass.
        mock_read_commits.return_value = (
            "Pin newer FW\n\nForce-Bad-Firmware: mentioned in body\n\n"
            "Force-Bad-Firmware:\nBUG=b:595740219\n",
        )
        self.assertFalse(
            bad_firmware_eval.has_force_bad_firmware_footer(
                empty_description_input, repo_root=pathlib.Path("/tmp")
            )
        )

    @mock.patch.object(bad_firmware_git, "run_git_stdout", autospec=True)
    def test_given_base_file_when_read_then_preserves_unstripped_blob(
        self, mock_git_stdout: mock.MagicMock
    ) -> None:
        """Verifies read_git_base_file reads the merge-base blob verbatim."""
        mock_git_stdout.side_effect = ["base123", "line\n"]
        content = bad_firmware_eval.read_git_base_file(
            pathlib.Path("/tmp"), pathlib.Path("brya/aviko.txtpb")
        )
        self.assertEqual(content, "line\n")
        self.assertEqual(
            mock_git_stdout.call_args,
            mock.call(
                pathlib.Path("/tmp"),
                ("cat-file", "blob", "base123:brya/aviko.txtpb"),
                strip=False,
            ),
        )


if __name__ == "__main__":
    unittest.main()
