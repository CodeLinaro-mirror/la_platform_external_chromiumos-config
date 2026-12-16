# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for bad_firmware_gerrit."""

from __future__ import annotations

from http import client as http_client
import io
import json
import pathlib
import subprocess
import unittest
from unittest import mock
from urllib import error as urllib_error
from urllib import request as urllib_request

from presubmit.firmware import bad_firmware_eval
from presubmit.firmware import bad_firmware_gerrit
from presubmit.firmware import bad_firmware_git
from presubmit.firmware import bad_firmware_models
from presubmit.firmware import boxster_firmware_pins_test


class _FakeHttpResponse:
    """Minimal urllib response context manager test double."""

    def __init__(self, body: str | bytes) -> None:
        """Initializes the response with a UTF-8 string or raw bytes."""
        self._body = body.encode("utf-8") if isinstance(body, str) else body

    def read(self) -> bytes:
        """Returns encoded body bytes."""
        return self._body

    def __enter__(self) -> _FakeHttpResponse:
        """Returns self when entering the context manager."""
        return self

    def __exit__(self, *_: object) -> None:
        """Exits the context manager without suppressing exceptions."""


def _json_response(payload: object) -> _FakeHttpResponse:
    """Builds a Gerrit XSSI-prefixed JSON HTTP response test double."""
    return _FakeHttpResponse(")]}'\n" + json.dumps(payload))


_REMOTE_NORMALIZATION_CASES = (
    (
        "https://chrome-internal.googlesource.com/a/chromeos/firmware-config",
        "chrome-internal-review.googlesource.com",
        "chromeos%2Ffirmware-config",
    ),
    (
        "https://chrome-internal.git.corp.google.com/chromeos/firmware-config",
        "chrome-internal-review.googlesource.com",
        "chromeos%2Ffirmware-config",
    ),
    (
        "https://chrome-internal-review.git.corp.google.com/"
        "chromeos/firmware-config",
        "chrome-internal-review.googlesource.com",
        "chromeos%2Ffirmware-config",
    ),
    (
        "sso://chrome-internal/chromeos/firmware-config",
        "chrome-internal-review.googlesource.com",
        "chromeos%2Ffirmware-config",
    ),
    (
        "https://chromium.git.corp.google.com/a/chromiumos/config.git",
        "chromium-review.googlesource.com",
        "chromiumos%2Fconfig",
    ),
    (
        "https://chromium-review.git.corp.google.com/chromiumos/config",
        "chromium-review.googlesource.com",
        "chromiumos%2Fconfig",
    ),
    (
        "rpc://chromium/chromiumos/config",
        "chromium-review.googlesource.com",
        "chromiumos%2Fconfig",
    ),
)


class BadFirmwareGerritTest(unittest.TestCase):
    """Tests Gerrit override label parsing, HTTP lookup, and fail-closed."""

    def setUp(self) -> None:
        """Initializes shared test doubles."""
        super().setUp()
        self._input_api = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), ()
        )

    def _patch_gerrit_env(
        self,
        changes_env: str = "",
        *,
        skip_network: str = "",
        luci_context: str | None = None,
    ) -> None:
        """Patches Gerrit presubmit environment variables for the test."""
        value_by_env_name = {
            "PRESUBMIT_SKIP_NETWORK": skip_network,
            bad_firmware_gerrit.GERRIT_CHANGES_ENV: changes_env,
        }
        if luci_context is not None:
            value_by_env_name["LUCI_CONTEXT"] = luci_context
        self.enterContext(
            mock.patch.dict("os.environ", value_by_env_name, clear=False)
        )

    def _patch_repo_context(self) -> None:
        """Patches inferred git context to chromeos/firmware-config on main."""
        repo_context_cls = getattr(bad_firmware_gerrit, "_RepoGerritContext")
        self.enterContext(
            mock.patch.object(
                bad_firmware_gerrit,
                "_infer_repo_gerrit_context",
                autospec=True,
                return_value=repo_context_cls(
                    host="chrome-internal-review.googlesource.com",
                    project="chromeos/firmware-config",
                    branch="main",
                    upstream_ref="refs/remotes/cros-internal/main",
                ),
            )
        )

    def _patch_no_repo_remote(self) -> None:
        """Disables git remote inference for isolated env-target tests."""
        self.enterContext(
            mock.patch.object(
                bad_firmware_gerrit,
                "_infer_repo_gerrit_remote",
                autospec=True,
                return_value=None,
            )
        )

    def _patch_gerrit_open(self) -> mock.MagicMock:
        """Patches the no-redirect URL opener used for Gerrit REST requests."""
        opener = getattr(bad_firmware_gerrit, "_NO_REDIRECT_OPENER")
        return self.enterContext(
            mock.patch.object(opener, "open", autospec=True)
        )

    def _patch_gerrit_token(self, token: str = "token") -> mock.MagicMock:
        """Patches luci-auth token minting for Gerrit REST requests."""
        return self.enterContext(
            mock.patch.object(
                bad_firmware_gerrit,
                "_fetch_gerrit_access_token",
                autospec=True,
                return_value=token,
            )
        )

    def test_given_change_specs_when_parsed_then_normalizes_corp_and_gob_hosts(
        self,
    ) -> None:
        """Verifies *.git.corp.google.com and GoB hosts normalize cleanly."""
        targets = bad_firmware_gerrit.parse_gerrit_changes_env(
            "chrome-internal-review.googlesource.com/10200579/3,"
            "chromium.googlesource.com/8992812,"
            "chrome-internal.git.corp.google.com/101/1,"
            "chrome-internal-review.git.corp.google.com/102/2,"
            "chromium.git.corp.google.com/103/3,"
            "chromium-review.git.corp.google.com/104/4"
        )
        self.assertEqual(
            targets,
            (
                bad_firmware_gerrit.GerritChangeTarget(
                    host="chrome-internal-review.googlesource.com",
                    change_number=10200579,
                    patchset=3,
                ),
                bad_firmware_gerrit.GerritChangeTarget(
                    host="chromium-review.googlesource.com",
                    change_number=8992812,
                    patchset=None,
                ),
                bad_firmware_gerrit.GerritChangeTarget(
                    host="chrome-internal-review.googlesource.com",
                    change_number=101,
                    patchset=1,
                ),
                bad_firmware_gerrit.GerritChangeTarget(
                    host="chrome-internal-review.googlesource.com",
                    change_number=102,
                    patchset=2,
                ),
                bad_firmware_gerrit.GerritChangeTarget(
                    host="chromium-review.googlesource.com",
                    change_number=103,
                    patchset=3,
                ),
                bad_firmware_gerrit.GerritChangeTarget(
                    host="chromium-review.googlesource.com",
                    change_number=104,
                    patchset=4,
                ),
            ),
        )
        for bad_spec in (
            "",
            "evil.example.com/123/1",
            "other-review.git.corp.google.com/123/1",
            "chrome-internal-review.googlesource.com/0/1",
            "chrome-internal-review.googlesource.com/123/0",
            "not-a-spec",
        ):
            with self.subTest(bad_spec=bad_spec):
                with self.assertRaises(ValueError):
                    bad_firmware_gerrit.parse_gerrit_changes_env(bad_spec)

    def test_given_skip_network_when_checked_then_fails_closed_without_rpc(
        self,
    ) -> None:
        """Verifies PRESUBMIT_SKIP_NETWORK fails closed with zero RPCs."""
        self._patch_gerrit_env(
            "chrome-internal-review.googlesource.com/10200579/1",
            skip_network="1",
        )
        mock_token = self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        result = bad_firmware_gerrit.check_override_label(
            self._input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(result.approved)
        self.assertIn("PRESUBMIT_SKIP_NETWORK", result.error_message)
        mock_token.assert_not_called()
        mock_open.assert_not_called()

    def test_given_env_target_when_label_approved_then_verifies_patchset(
        self,
    ) -> None:
        """Verifies +1 passes on matching patchset and fails on vetoes."""
        self._patch_gerrit_env(
            "chrome-internal-review.googlesource.com/10200579/2"
        )
        self._patch_no_repo_remote()
        self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        approved_payload = {
            "current_revision": "abc123",
            "revisions": {"abc123": {"_number": 2}},
            "labels": {
                bad_firmware_gerrit.OVERRIDE_LABEL: {
                    "approved": {"email": "manager@google.com"},
                    "all": [{"value": 1}],
                }
            },
        }
        mock_open.return_value = _json_response(approved_payload)
        approved_result = bad_firmware_gerrit.check_override_label(
            self._input_api, pathlib.Path("/tmp")
        )
        self.assertTrue(approved_result.approved)
        self.assertEqual(approved_result.error_message, "")
        sent_request = mock_open.call_args.args[0]
        self.assertEqual(
            sent_request.full_url,
            "https://chrome-internal-review.googlesource.com/"
            "a/changes/10200579/detail"
            "?o=CURRENT_REVISION&o=DETAILED_LABELS",
        )
        self.assertEqual(
            sent_request.get_header("Authorization"), "Bearer token"
        )
        self.assertEqual(sent_request.get_header("Accept"), "application/json")

        # Patchset mismatch must fail closed with a diagnostic message.
        stale_payload = dict(approved_payload)
        stale_payload["revisions"] = {"abc123": {"_number": 1}}
        mock_open.return_value = _json_response(stale_payload)
        stale_result = bad_firmware_gerrit.check_override_label(
            self._input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(stale_result.approved)
        self.assertIn("patchset 2", stale_result.error_message)

        # Malformed non-mapping response must fail closed with a diagnostic.
        mock_open.return_value = _json_response(["unexpected"])
        malformed_result = bad_firmware_gerrit.check_override_label(
            self._input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(malformed_result.approved)
        self.assertIn(
            "Malformed Gerrit ChangeInfo", malformed_result.error_message
        )

        # Negative veto, rejected, disliked, bool value, or malformed 'all'.
        for bad_label in (
            {
                "approved": {"email": "manager@google.com"},
                "all": [{"value": 1}, {"value": -1}],
            },
            {
                "approved": {"email": "manager@google.com"},
                "rejected": {"email": "reviewer@google.com"},
            },
            {
                "approved": {"email": "manager@google.com"},
                "disliked": {"email": "reviewer@google.com"},
            },
            {"all": [{"value": True}]},
            {
                "approved": {"email": "manager@google.com"},
                "all": ["not-a-mapping"],
            },
            {
                "approved": {"email": "manager@google.com"},
                "all": "not-a-list",
            },
        ):
            vetoed_payload = dict(approved_payload)
            vetoed_payload["labels"] = {
                bad_firmware_gerrit.OVERRIDE_LABEL: bad_label
            }
            mock_open.return_value = _json_response(vetoed_payload)
            self.assertFalse(
                bad_firmware_gerrit.check_override_label(
                    self._input_api, pathlib.Path("/tmp")
                ).approved
            )

        # Boolean patchset number True must not match patchset 1.
        bool_payload = dict(approved_payload)
        bool_payload["revisions"] = {"abc123": {"_number": True}}
        label_is_approved = getattr(bad_firmware_gerrit, "_label_is_approved")
        self.assertFalse(
            label_is_approved(
                bool_payload, bad_firmware_gerrit.OVERRIDE_LABEL, 1
            )
        )

    def test_given_patchsetless_env_target_when_approved_then_passes(
        self,
    ) -> None:
        """Verifies '<host>/<change>' without patchset approves cleanly."""
        self._patch_gerrit_env(
            "chrome-internal-review.googlesource.com/10200579"
        )
        self._patch_no_repo_remote()
        self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        mock_open.return_value = _json_response(
            {
                "labels": {
                    bad_firmware_gerrit.OVERRIDE_LABEL: {"all": [{"value": 1}]}
                }
            }
        )
        result = bad_firmware_gerrit.check_override_label(
            self._input_api, pathlib.Path("/tmp")
        )
        self.assertTrue(result.approved)

    def test_given_stacked_env_targets_when_one_unapproved_then_fails(
        self,
    ) -> None:
        """Verifies every CL in a same-repo CQ stack requires +1."""
        self._patch_gerrit_env(
            "chrome-internal-review.googlesource.com/101/1,"
            "chrome-internal-review.googlesource.com/102/1"
        )
        self._patch_no_repo_remote()
        self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        approved = {
            "current_revision": "r1",
            "revisions": {"r1": {"_number": 1}},
            "labels": {
                bad_firmware_gerrit.OVERRIDE_LABEL: {"all": [{"value": 1}]}
            },
        }
        unapproved = {
            "current_revision": "r2",
            "revisions": {"r2": {"_number": 1}},
            "labels": {bad_firmware_gerrit.OVERRIDE_LABEL: {"all": []}},
        }
        mock_open.side_effect = [
            _json_response(approved),
            _json_response(unapproved),
        ]
        result = bad_firmware_gerrit.check_override_label(
            self._input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(result.approved)
        self.assertEqual(result.error_message, "")

    def test_given_cross_repo_env_targets_when_checked_then_filters_to_repo(
        self,
    ) -> None:
        """Verifies Cq-Depend CLs from other repos are skipped safely."""
        self._patch_gerrit_env(
            "chromium-review.googlesource.com/9001/1,"
            "chrome-internal-review.googlesource.com/10001/1,"
            "chrome-internal-review.googlesource.com/10002/2"
        )
        mock_git_stdout = self.enterContext(
            mock.patch.object(bad_firmware_git, "run_git_stdout", autospec=True)
        )
        self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        input_api = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), ()
        )

        # Non-GoB upstream falls through to configured GoB corp remote URL.
        corp_remote = (
            "https://chrome-internal.git.corp.google.com/"
            "chromeos/firmware-config"
        )
        gob_remote = (
            "https://chrome-internal.googlesource.com/"
            "chromeos/firmware-config"
        )
        mock_git_stdout.side_effect = [
            "refs/remotes/localmirror/main",
            "/var/cache/localmirror",
            "localmirror\ncros-internal\n",
            "/var/cache/localmirror",
            corp_remote,
        ]
        other_repo_cl = {
            "project": "chromeos/overlays/board-overlays",
            "current_revision": "r1",
            "revisions": {"r1": {"_number": 1}},
            "labels": {},
        }
        matching_repo_cl = {
            "project": "chromeos/firmware-config",
            "current_revision": "r2",
            "revisions": {"r2": {"_number": 2}},
            "labels": {
                bad_firmware_gerrit.OVERRIDE_LABEL: {"all": [{"value": 1}]}
            },
        }
        mock_open.side_effect = [
            _json_response(other_repo_cl),
            _json_response(matching_repo_cl),
        ]
        result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertTrue(result.approved)
        self.assertEqual(mock_open.call_count, 2)

        # If every CL belongs to another repo, verification must fail closed.
        mock_git_stdout.side_effect = [
            "refs/remotes/cros-internal/main",
            gob_remote,
        ]
        mock_open.side_effect = [
            _json_response(other_repo_cl),
            _json_response(other_repo_cl),
        ]
        no_match_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(no_match_result.approved)
        self.assertIn("chromeos/firmware-config", no_match_result.error_message)

        # Missing project field in ChangeInfo fails closed when filtering.
        mock_git_stdout.side_effect = [
            "refs/remotes/cros-internal/main",
            gob_remote,
        ]
        missing_project_cl = dict(matching_repo_cl)
        missing_project_cl.pop("project")
        mock_open.side_effect = [_json_response(missing_project_cl)]
        missing_project_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(missing_project_result.approved)
        self.assertIn("missing project", missing_project_result.error_message)

    def test_given_other_host_env_targets_when_checked_then_fails_without_rpc(
        self,
    ) -> None:
        """Verifies zero host-matching targets fail closed before luci-auth."""
        self._patch_gerrit_env("chromium-review.googlesource.com/9001/1")
        mock_git_stdout = self.enterContext(
            mock.patch.object(bad_firmware_git, "run_git_stdout", autospec=True)
        )
        mock_token = self._patch_gerrit_token()
        mock_git_stdout.side_effect = [
            "refs/remotes/cros-internal/main",
            "https://chrome-internal.googlesource.com/chromeos/firmware-config",
        ]
        other_host_result = bad_firmware_gerrit.check_override_label(
            self._input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(other_host_result.approved)
        self.assertIn(
            "chromeos/firmware-config", other_host_result.error_message
        )
        mock_token.assert_not_called()

    def test_given_change_id_fallback_when_checked_then_verifies_every_commit(
        self,
    ) -> None:
        """Verifies /a/, corp/sso/rpc remotes, and stacked commits."""
        self._patch_gerrit_env()
        mock_git_stdout = self.enterContext(
            mock.patch.object(bad_firmware_git, "run_git_stdout", autospec=True)
        )
        self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        change_id_one = "I" + "a" * 40
        change_id_two = "I" + "b" * 40
        input_api = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), (), {}
        )
        approved_entry = {
            "labels": {
                bad_firmware_gerrit.OVERRIDE_LABEL: {
                    "approved": {"email": "lead@google.com"}
                }
            }
        }
        unapproved_entry = {
            "labels": {bad_firmware_gerrit.OVERRIDE_LABEL: {"all": []}}
        }

        for (
            remote_url,
            expected_host,
            expected_project,
        ) in _REMOTE_NORMALIZATION_CASES:
            with self.subTest(remote_url=remote_url):
                mock_git_stdout.side_effect = [
                    "refs/remotes/cros-internal/main",
                    remote_url,
                    "deadbeef",
                    f"Pin firmware\n\nChange-Id: {change_id_one}\n\x00",
                ]
                mock_open.return_value = _json_response([approved_entry])
                result = bad_firmware_gerrit.check_override_label(
                    input_api, pathlib.Path("/tmp")
                )
                self.assertTrue(result.approved)
                requested_url = mock_open.call_args.args[0].full_url
                self.assertIn(expected_host, requested_url)
                self.assertNotIn("git.corp.google.com", requested_url)
                self.assertIn(f"project%3A{expected_project}", requested_url)
                self.assertNotIn("project%3Aa%2F", requested_url)
                self.assertIn(change_id_one, requested_url)

        # Stacked 2-CL fallback must fail closed if the newer commit lacks +1.
        mock_git_stdout.side_effect = [
            "refs/remotes/cros-internal/main",
            "https://chrome-internal-review.googlesource.com/"
            "chromeos/firmware-config",
            "deadbeef",
            f"Top CL\n\nChange-Id: {change_id_two}\n\x00"
            f"Parent CL\n\nChange-Id: {change_id_one}\n\x00",
        ]
        mock_open.side_effect = [
            _json_response([unapproved_entry]),
            _json_response([approved_entry]),
        ]
        stacked_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(stacked_result.approved)
        self.assertEqual(stacked_result.error_message, "")

    def test_given_merge_commit_when_fallback_checked_then_handles_merges(
        self,
    ) -> None:
        """Verifies fallback skips synthetic merges and handles real merges."""
        self._patch_gerrit_env()
        self._patch_repo_context()
        mock_read_commits = self.enterContext(
            mock.patch.object(
                bad_firmware_git,
                "read_commit_messages_since_base",
                autospec=True,
            )
        )
        self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        change_id = "I" + "9" * 40
        input_api = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), (), {}
        )
        approved_entry = {
            "labels": {
                bad_firmware_gerrit.OVERRIDE_LABEL: {"all": [{"value": 1}]}
            }
        }

        # Genuine merge-commit CL: --no-merges is empty, falls back to all.
        mock_read_commits.side_effect = [
            (),
            (f"Merge branch\n\nChange-Id: {change_id}\n",),
        ]
        mock_open.return_value = _json_response([approved_entry])
        result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertTrue(result.approved)
        self.assertEqual(
            mock_read_commits.call_args_list,
            [
                mock.call(
                    pathlib.Path("/tmp"),
                    upstream_ref="refs/remotes/cros-internal/main",
                    exclude_merges=True,
                ),
                mock.call(
                    pathlib.Path("/tmp"),
                    upstream_ref="refs/remotes/cros-internal/main",
                    exclude_merges=False,
                ),
            ],
        )

    def test_given_detached_head_when_fallback_checked_then_infers_or_errors(
        self,
    ) -> None:
        """Verifies detached-HEAD inference and fail-closed diagnostic."""
        self._patch_gerrit_env(luci_context="/tmp/luci.json")
        mock_git_stdout = self.enterContext(
            mock.patch.object(bad_firmware_git, "run_git_stdout", autospec=True)
        )
        self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        change_id = "I" + "c" * 40
        input_api = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), (), {}
        )
        approved_entry = {
            "labels": {
                bad_firmware_gerrit.OVERRIDE_LABEL: {"all": [{"value": 1}]}
            }
        }
        gob_remote = (
            "https://chrome-internal.googlesource.com/"
            "chromeos/firmware-config"
        )

        # Detached HEAD resolves uniquely via remote-tracking ref at HEAD~1.
        mock_git_stdout.side_effect = [
            None,
            "refs/remotes/m/main\n"
            "refs/remotes/cros-internal/HEAD\n"
            "refs/remotes/cros-internal/main\n",
            gob_remote,
            "deadbeef",
            f"Pin firmware\n\nChange-Id: {change_id}\n\x00",
        ]
        mock_open.return_value = _json_response([approved_entry])
        parent_ref_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertTrue(parent_ref_result.approved)
        self.assertIn("branch%3Amain", mock_open.call_args.args[0].full_url)

        # Detached HEAD resolves uniquely via ancestor refs/remotes/m/ symref.
        mock_git_stdout.side_effect = [
            None,
            "",
            "refs/remotes/cros-internal/release-R130\n",
            "",
            gob_remote,
            "deadbeef",
            f"Pin firmware\n\nChange-Id: {change_id}\n\x00",
        ]
        mock_open.return_value = _json_response([approved_entry])
        manifest_ref_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertTrue(manifest_ref_result.approved)
        self.assertIn(
            "branch%3Arelease-R130", mock_open.call_args.args[0].full_url
        )

        # Unresolvable detached HEAD fails closed with a CQ diagnostic.
        mock_git_stdout.side_effect = [None, "", ""]
        detached_error = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(detached_error.approved)
        self.assertIn("detached HEAD", detached_error.error_message)
        self.assertIn(
            bad_firmware_gerrit.GERRIT_CHANGES_ENV,
            detached_error.error_message,
        )

        # Verify evaluate_pins_with_overrides surfaces the detached-HEAD error.
        mock_git_stdout.side_effect = [None, None, None, "", ""]
        pinned_slot = bad_firmware_models.PinnedSlot(
            "aviko",
            "brya",
            "ap-rw",
            bad_firmware_models.FirmwareVersion(14505, 885, 157),
            pathlib.Path("brya/aviko.txtpb"),
            ("skolas",),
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
        cq_results = bad_firmware_eval.evaluate_pins_with_overrides(
            input_api,
            boxster_firmware_pins_test.FakeOutputApi(),
            pathlib.Path("/tmp"),
            (pinned_slot,),
            (record,),
        )
        self.assertEqual([kind for kind, _ in cq_results], ["ERROR", "ERROR"])
        self.assertIn("Unable to verify Gerrit", cq_results[1][1])
        self.assertIn("detached HEAD", cq_results[1][1])

    def test_given_unavailable_git_log_when_fallback_then_uses_input_api(
        self,
    ) -> None:
        """Verifies _extract_change_id fallback when git history is missing."""
        self._patch_gerrit_env()
        self._patch_repo_context()
        self.enterContext(
            mock.patch.object(
                bad_firmware_git,
                "read_commit_messages_since_base",
                autospec=True,
                return_value=None,
            )
        )
        mock_token = self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        change_id_one = "I" + "d" * 40
        change_id_two = "I" + "e" * 40

        # Single valid Change-Id in input_api footers succeeds.
        valid_input = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"),
            (),
            {"Bug": ["b:123"], "Change-Id": [change_id_one]},
        )
        mock_open.return_value = _json_response(
            [
                {
                    "labels": {
                        bad_firmware_gerrit.OVERRIDE_LABEL: {
                            "all": [{"value": 1}]
                        }
                    }
                }
            ]
        )
        valid_result = bad_firmware_gerrit.check_override_label(
            valid_input, pathlib.Path("/tmp")
        )
        self.assertTrue(valid_result.approved)
        self.assertIn(change_id_one, mock_open.call_args.args[0].full_url)

        # Absent, malformed, or multiple distinct Change-Id footers fail closed
        # with a diagnostic error and no Gerrit RPCs.
        mock_token.reset_mock()
        mock_open.reset_mock()
        for footers_by_key in (
            {},
            {"Change-Id": ["not-a-valid-change-id"]},
            {"Change-Id": [change_id_one, change_id_two]},
        ):
            with self.subTest(footers_by_key=footers_by_key):
                bad_input = boxster_firmware_pins_test.FakeInputApi(
                    pathlib.Path("/tmp"), (), footers_by_key
                )
                result = bad_firmware_gerrit.check_override_label(
                    bad_input, pathlib.Path("/tmp")
                )
                self.assertFalse(result.approved)
                self.assertIn("Change-Id", result.error_message)
        mock_token.assert_not_called()
        mock_open.assert_not_called()

    def test_given_fallback_anomalies_when_checked_then_returns_diagnostic(
        self,
    ) -> None:
        """Verifies fallback returns diagnostics on missing/ambiguous CLs."""
        self._patch_gerrit_env()
        self._patch_repo_context()
        mock_read_commits = self.enterContext(
            mock.patch.object(
                bad_firmware_git,
                "read_commit_messages_since_base",
                autospec=True,
            )
        )
        self._patch_gerrit_token()
        mock_open = self._patch_gerrit_open()
        input_api = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), (), {}
        )
        change_id = "I" + "f" * 40

        # Empty local commit list and commit without Change-Id fail with error.
        mock_read_commits.return_value = ()
        no_commits_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(no_commits_result.approved)
        self.assertIn("No local commits", no_commits_result.error_message)

        mock_read_commits.return_value = ("Pin firmware\n\nBUG=b:123\n",)
        no_change_id_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(no_change_id_result.approved)
        self.assertIn("Change-Id", no_change_id_result.error_message)

        # Gerrit returning 0, >1, non-list, or malformed matches returns error.
        mock_read_commits.return_value = (
            f"Pin firmware\n\nChange-Id: {change_id}\n",
        )
        for payload, expected_substring in (
            ([], "No open Gerrit CL found"),
            ([{}, {}], "Ambiguous Gerrit query"),
            ({"not": "a list"}, "Unexpected Gerrit query response"),
            (["not-a-mapping"], "Malformed Gerrit ChangeInfo"),
        ):
            with self.subTest(expected_substring=expected_substring):
                mock_open.return_value = _json_response(payload)
                result = bad_firmware_gerrit.check_override_label(
                    input_api, pathlib.Path("/tmp")
                )
                self.assertFalse(result.approved)
                self.assertIn(expected_substring, result.error_message)

        # Network error in fallback path surfaces error_message.
        mock_open.side_effect = OSError("connection reset")
        network_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(network_result.approved)
        self.assertIn("connection reset", network_result.error_message)

    def test_given_invalid_env_spec_when_checked_then_returns_parse_error(
        self,
    ) -> None:
        """Verifies invalid CROS_PRESUBMIT_GERRIT_CHANGES fails closed."""
        self._patch_gerrit_env("evil.example.com/1/1")
        mock_token = self._patch_gerrit_token()
        bad_env_result = bad_firmware_gerrit.check_override_label(
            self._input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(bad_env_result.approved)
        self.assertIn("Disallowed Gerrit host", bad_env_result.error_message)
        mock_token.assert_not_called()

    def test_given_http_or_token_errors_when_checked_then_fails_closed(
        self,
    ) -> None:
        """Verifies HTTP, HTTPException, UTF-8, JSON, token, and redirects."""
        self._patch_gerrit_env(
            "chrome-internal-review.googlesource.com/10200579/1"
        )
        self._patch_no_repo_remote()
        mock_run = self.enterContext(
            mock.patch.object(subprocess, "run", autospec=True)
        )
        mock_open = self._patch_gerrit_open()
        input_api = boxster_firmware_pins_test.FakeInputApi(
            pathlib.Path("/tmp"), ()
        )
        detail_url = (
            "https://chrome-internal-review.googlesource.com/"
            "a/changes/1/detail"
        )

        # luci-auth failure (including stderr) or empty token fails closed.
        mock_run.side_effect = subprocess.CalledProcessError(
            1, ["luci-auth"], stderr="Not logged in.\n"
        )
        token_error = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(token_error.approved)
        self.assertIn("Not logged in.", token_error.error_message)

        mock_run.side_effect = None
        mock_run.return_value = subprocess.CompletedProcess(
            args=["luci-auth"], returncode=0, stdout="   \n", stderr=""
        )
        empty_token = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(empty_token.approved)
        self.assertIn("empty token", empty_token.error_message)

        mock_run.return_value = subprocess.CompletedProcess(
            args=["luci-auth"], returncode=0, stdout="tok1\ntok2\n", stderr=""
        )
        malformed_token = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(malformed_token.approved)
        self.assertIn("malformed token", malformed_token.error_message)
        self.assertNotIn("tok1", malformed_token.error_message)

        # HTTP 403, HTTPException, invalid UTF-8, and invalid JSON fail closed.
        mock_run.return_value = subprocess.CompletedProcess(
            args=["luci-auth"], returncode=0, stdout="tok123\n", stderr=""
        )
        mock_open.side_effect = urllib_error.HTTPError(
            detail_url, 403, "Forbidden", {}, io.BytesIO(b"denied")
        )
        http_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(http_result.approved)
        self.assertIn("403", http_result.error_message)

        # Truncated HTTPError body still fails closed cleanly with HTTP reason.
        broken_body = mock.MagicMock()
        broken_body.read.side_effect = http_client.IncompleteRead(b"")
        mock_open.side_effect = urllib_error.HTTPError(
            detail_url, 502, "Bad Gateway", {}, broken_body
        )
        truncated_http = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(truncated_http.approved)
        self.assertIn("502", truncated_http.error_message)
        self.assertIn("Bad Gateway", truncated_http.error_message)
        broken_body.close.assert_called_once()

        mock_open.side_effect = http_client.IncompleteRead(b"partial")
        incomplete_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(incomplete_result.approved)
        self.assertIn("Gerrit request failed", incomplete_result.error_message)

        mock_open.side_effect = None
        mock_open.return_value = _FakeHttpResponse(b"\xff\xfe")
        utf8_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(utf8_result.approved)
        self.assertIn("Gerrit request failed", utf8_result.error_message)

        mock_open.return_value = _FakeHttpResponse(")]}'\n{not-json")
        json_result = bad_firmware_gerrit.check_override_label(
            input_api, pathlib.Path("/tmp")
        )
        self.assertFalse(json_result.approved)
        self.assertIn("invalid JSON", json_result.error_message)

    def test_given_redirect_when_handled_then_closes_stream_and_raises(
        self,
    ) -> None:
        """Verifies redirect handler closes fp even on malformed Location."""
        no_redirect_cls = getattr(bad_firmware_gerrit, "_NoRedirectHandler")
        handler = no_redirect_cls()
        request = urllib_request.Request(
            "https://chrome-internal-review.googlesource.com/"
            "a/changes/1/detail"
        )
        response_stream = io.BytesIO(b"redirect body")
        with self.assertRaises(urllib_error.HTTPError) as raised:
            handler.http_error_302(
                request,
                response_stream,
                302,
                "Found",
                {"Location": "https://[bad/"},
            )
        self.assertTrue(response_stream.closed)
        self.assertEqual(raised.exception.read(), b"")
        raised.exception.close()


if __name__ == "__main__":
    unittest.main()
