# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for bad_firmware_spanner."""

from __future__ import annotations

import io
import unittest
from unittest import mock
from urllib import error as urllib_error
from urllib import request as urllib_request

from presubmit.firmware import bad_firmware_models
from presubmit.firmware import bad_firmware_spanner


_COLUMNS = (
    "RegressionId,PrimaryIssueId,ImpactSummary,Enforcement,"
    "Platform,Target,Kind,Branch,FirstMajor,FirstMinor,FirstPatch,"
    "LastMajor,LastMinor,LastPatch"
).split(",")
_SAMPLE_ROW = (
    "1,549833726,PDC broken,BLOCK,nissa,trulo,ap-rw,"
    "firmware-trulo-15217.771.B,0,0,0,15217,771,520"
).split(",")


class BadFirmwareSpannerTest(unittest.TestCase):
    """Tests Spanner BadFirmwareRecords REST querying and auth fallback."""

    @mock.patch.object(
        bad_firmware_spanner, "_delete_spanner_session", autospec=True
    )
    @mock.patch.object(
        bad_firmware_spanner, "_post_spanner_json", autospec=True
    )
    @mock.patch.object(
        bad_firmware_spanner, "_fetch_access_token", autospec=True
    )
    def test_given_spanner_rows_when_queried_then_decodes_records(
        self,
        mock_fetch_token: mock.MagicMock,
        mock_post_json: mock.MagicMock,
        mock_delete_session: mock.MagicMock,
    ) -> None:
        """Verifies Spanner executeSql JSON rows decode into records."""
        mock_fetch_token.return_value = "fake-token"
        fields = [{"name": column} for column in _COLUMNS]
        open_ended_row = [*_SAMPLE_ROW[:-3], None, None, None]
        mock_post_json.side_effect = [
            {"name": "projects/p/instances/i/databases/d/sessions/s1"},
            {
                "metadata": {"rowType": {"fields": fields}},
                "rows": [_SAMPLE_ROW, open_ended_row],
            },
        ]
        records = bad_firmware_spanner.query_bad_firmware_records("nissa")
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0].primary_issue_id, 549833726)
        self.assertEqual(
            records[0].last_version,
            bad_firmware_models.FirmwareVersion(15217, 771, 520),
        )
        self.assertIsNone(records[1].last_version)
        mock_delete_session.assert_called_once_with(
            "projects/p/instances/i/databases/d/sessions/s1", "fake-token"
        )

    @mock.patch.object(urllib_request, "urlopen", autospec=True)
    @mock.patch.object(
        bad_firmware_spanner, "_fetch_access_token", autospec=True
    )
    def test_given_403_permission_error_when_queried_then_raises_unavailable(
        self,
        mock_fetch_token: mock.MagicMock,
        mock_urlopen: mock.MagicMock,
    ) -> None:
        """Verifies HTTP 403 raises SpannerAccessUnavailableError."""
        mock_fetch_token.return_value = "fake-token"
        mock_urlopen.side_effect = urllib_error.HTTPError(
            url="https://spanner.googleapis.com/v1/sessions",
            code=403,
            msg="Forbidden",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"PERMISSION_DENIED"),
        )
        with self.assertRaises(
            bad_firmware_spanner.SpannerAccessUnavailableError
        ):
            bad_firmware_spanner.query_bad_firmware_records("nissa")

    @mock.patch.object(urllib_request, "urlopen", autospec=True)
    @mock.patch.object(
        bad_firmware_spanner, "_fetch_access_token", autospec=True
    )
    def test_given_network_error_when_queried_then_raises_unavailable(
        self,
        mock_fetch_token: mock.MagicMock,
        mock_urlopen: mock.MagicMock,
    ) -> None:
        """Verifies URLError raises SpannerAccessUnavailableError."""
        mock_fetch_token.return_value = "fake-token"
        mock_urlopen.side_effect = urllib_error.URLError("DNS lookup failed")
        with self.assertRaises(
            bad_firmware_spanner.SpannerAccessUnavailableError
        ):
            bad_firmware_spanner.query_bad_firmware_records("nissa")

    @mock.patch.object(urllib_request, "urlopen", autospec=True)
    @mock.patch.object(
        bad_firmware_spanner, "_fetch_access_token", autospec=True
    )
    def test_given_non_json_response_when_queried_then_raises_unavailable(
        self,
        mock_fetch_token: mock.MagicMock,
        mock_urlopen: mock.MagicMock,
    ) -> None:
        """Verifies non-JSON HTTP 200 raises SpannerAccessUnavailableError."""
        mock_fetch_token.return_value = "fake-token"
        mock_urlopen.return_value.__enter__.return_value.read.return_value = (
            b"<html>captive portal</html>"
        )
        with self.assertRaises(
            bad_firmware_spanner.SpannerAccessUnavailableError
        ):
            bad_firmware_spanner.query_bad_firmware_records("nissa")

    @mock.patch.dict("os.environ", {"PRESUBMIT_SKIP_NETWORK": "1"}, clear=False)
    @mock.patch.object(
        bad_firmware_spanner, "_fetch_access_token", autospec=True
    )
    def test_given_skip_network_env_when_queried_then_raises_unavailable(
        self,
        mock_fetch_token: mock.MagicMock,
    ) -> None:
        """Verifies PRESUBMIT_SKIP_NETWORK skips luci-auth and network I/O."""
        with self.assertRaises(
            bad_firmware_spanner.SpannerAccessUnavailableError
        ):
            bad_firmware_spanner.query_bad_firmware_records("nissa")
        mock_fetch_token.assert_not_called()


if __name__ == "__main__":
    unittest.main()
