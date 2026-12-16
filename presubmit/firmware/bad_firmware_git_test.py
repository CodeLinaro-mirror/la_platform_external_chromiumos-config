# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for bad_firmware_git."""

from __future__ import annotations

import pathlib
import subprocess
import unittest
from unittest import mock

from presubmit.firmware import bad_firmware_git


class BadFirmwareGitTest(unittest.TestCase):
    """Tests shared git command execution, base resolution, and trailers."""

    @mock.patch.object(subprocess, "run", autospec=True)
    def test_given_git_output_when_run_then_handles_strip_and_errors(
        self, mock_run: mock.MagicMock
    ) -> None:
        """Verifies run_git_stdout handles strip=True/False and git errors."""
        mock_run.return_value = subprocess.CompletedProcess(
            args=["git", "status"],
            returncode=0,
            stdout="  line one\n",
            stderr="",
        )
        self.assertEqual(
            bad_firmware_git.run_git_stdout(pathlib.Path("/tmp"), ("status",)),
            "line one",
        )
        self.assertEqual(
            bad_firmware_git.run_git_stdout(
                pathlib.Path("/tmp"), ("status",), strip=False
            ),
            "  line one\n",
        )

        mock_run.side_effect = subprocess.CalledProcessError(128, ["git"])
        self.assertIsNone(
            bad_firmware_git.run_git_stdout(pathlib.Path("/tmp"), ("status",))
        )

    @mock.patch.object(bad_firmware_git, "run_git_stdout", autospec=True)
    def test_given_upstream_when_resolving_base_then_falls_back_to_parent(
        self, mock_git_stdout: mock.MagicMock
    ) -> None:
        """Verifies resolve_git_base_revision uses merge-base or HEAD~1."""
        mock_git_stdout.return_value = "deadbeef"
        self.assertEqual(
            bad_firmware_git.resolve_git_base_revision(
                pathlib.Path("/tmp"), upstream_ref="refs/remotes/cros/main"
            ),
            "deadbeef",
        )
        mock_git_stdout.assert_called_once_with(
            pathlib.Path("/tmp"),
            ("merge-base", "HEAD", "refs/remotes/cros/main"),
        )

        mock_git_stdout.return_value = None
        self.assertEqual(
            bad_firmware_git.resolve_git_base_revision(pathlib.Path("/tmp")),
            "HEAD~1",
        )

    @mock.patch.object(bad_firmware_git, "run_git_stdout", autospec=True)
    def test_given_git_log_when_reading_commits_then_splits_messages(
        self, mock_git_stdout: mock.MagicMock
    ) -> None:
        """Verifies read_commit_messages_since_base splits NUL-delimited log."""
        mock_git_stdout.side_effect = [
            "base123",
            "Top commit\n\nBUG=b:1\n\x00Parent commit\n\nBUG=b:2\n\x00",
        ]
        self.assertEqual(
            bad_firmware_git.read_commit_messages_since_base(
                pathlib.Path("/tmp"), exclude_merges=True
            ),
            ("Top commit\n\nBUG=b:1", "Parent commit\n\nBUG=b:2"),
        )
        self.assertEqual(
            mock_git_stdout.call_args,
            mock.call(
                pathlib.Path("/tmp"),
                ["log", "--format=%B%x00", "--no-merges", "base123..HEAD"],
                strip=False,
            ),
        )

        mock_git_stdout.side_effect = [
            "base123",
            "\n\x00\nParent commit\n\nBUG=b:2\n\x00\n",
        ]
        self.assertEqual(
            bad_firmware_git.read_commit_messages_since_base(
                pathlib.Path("/tmp")
            ),
            ("", "Parent commit\n\nBUG=b:2"),
        )

        mock_git_stdout.side_effect = ["base123", None]
        self.assertIsNone(
            bad_firmware_git.read_commit_messages_since_base(
                pathlib.Path("/tmp")
            )
        )

    def test_given_commit_message_when_extracting_footers_then_reads_trailers(
        self,
    ) -> None:
        """Verifies trailer parsing ignores body text and blank values."""
        message = (
            "Subject line\n\n"
            "Force-Bad-Firmware: mentioned in body\n\n"
            "force-bad-firmware: Security rollback\n"
            "Force-Bad-Firmware:   \n"
            "BUG=b:595740219\n"
        )
        self.assertEqual(
            bad_firmware_git.extract_commit_footer_values(
                message, "Force-Bad-Firmware"
            ),
            ("Security rollback",),
        )
        self.assertEqual(
            bad_firmware_git.extract_commit_footer_values(
                "Single paragraph without trailers", "Force-Bad-Firmware"
            ),
            (),
        )

    @mock.patch.object(bad_firmware_git, "run_git_stdout", autospec=True)
    def test_given_upstream_refs_when_resolved_then_accepts_only_remotes(
        self, mock_git_stdout: mock.MagicMock
    ) -> None:
        """Verifies local branches with '/' and manifest refs are rejected."""
        mock_git_stdout.return_value = "refs/remotes/cros/main"
        self.assertEqual(
            bad_firmware_git.resolve_upstream_remote_branch(
                pathlib.Path("/tmp")
            ),
            bad_firmware_git.RemoteBranch(
                remote_name="cros", branch_name="main"
            ),
        )
        mock_git_stdout.assert_called_with(
            pathlib.Path("/tmp"),
            ("rev-parse", "--symbolic-full-name", "@{u}"),
        )

        for rejected_ref in (
            "refs/heads/cros/topic",
            "refs/remotes/m/stable",
            "refs/remotes/cros/HEAD",
            None,
        ):
            with self.subTest(rejected_ref=rejected_ref):
                mock_git_stdout.return_value = rejected_ref
                self.assertIsNone(
                    bad_firmware_git.resolve_upstream_remote_branch(
                        pathlib.Path("/tmp")
                    )
                )

    @mock.patch.object(bad_firmware_git, "run_git_stdout", autospec=True)
    def test_given_detached_refs_when_resolving_then_checks_uniqueness(
        self, mock_git_stdout: mock.MagicMock
    ) -> None:
        """Verifies detached-HEAD inference requires unique ancestor refs."""
        # Two distinct remote branches at HEAD~1 are ambiguous; falls back to
        # refs/remotes/m/ symref and rejects non-ancestor symrefs.
        mock_git_stdout.side_effect = [
            None,
            "refs/remotes/cros/main\nrefs/remotes/cros/release-R130\n",
            "refs/remotes/cros/main\n",
            None,
        ]
        self.assertIsNone(
            bad_firmware_git.resolve_tracking_remote_and_branch(
                pathlib.Path("/tmp")
            )
        )

        # Remote URL reading handles multiple remotes and empty configs.
        mock_git_stdout.side_effect = [
            "cros\n\nother\n",
            "https://chromium.googlesource.com/chromiumos/config",
            None,
        ]
        self.assertEqual(
            bad_firmware_git.read_all_remote_urls(pathlib.Path("/tmp")),
            ("https://chromium.googlesource.com/chromiumos/config",),
        )


if __name__ == "__main__":
    unittest.main()
