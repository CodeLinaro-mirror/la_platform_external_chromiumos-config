# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Spanner BadFirmwareRecords REST client for firmware presubmits."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
import subprocess
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from presubmit.firmware import bad_firmware_models


_SPANNER_PROJECT = "firmware-bigquery"
_SPANNER_DATABASE_PATH = (
    "projects/firmware-bigquery/instances/firmware-metadata/"
    "databases/build_metadata"
)
_SPANNER_API_BASE = "https://spanner.googleapis.com/v1"
_SKIP_NETWORK_ENV = "PRESUBMIT_SKIP_NETWORK"

# Presubmit hooks run interactively during repo upload; 10s bounds hung token
# helpers without failing cold LUCI local_auth exchanges.
_TOKEN_TIMEOUT_SECONDS = 10

# BadFirmwareRecords scans a small indexed view (<1,000 rows); 20s accommodates
# cold Spanner session creation without stalling developer uploads.
_SPANNER_HTTP_TIMEOUT_SECONDS = 20

# Two attempts allow one retry on USER_PROJECT_DENIED without the quota header.
_MAX_QUOTA_HEADER_ATTEMPTS = 2

_QUERY_BAD_FIRMWARE_SQL = (
    "SELECT RegressionId, PrimaryIssueId, ImpactSummary, Enforcement, "
    "Platform, Target, Kind, Branch, "
    "FirstMajor, FirstMinor, FirstPatch, LastMajor, LastMinor, LastPatch "
    "FROM BadFirmwareRecords "
    "WHERE (@platform = '' OR Platform IN ('', @platform)) "
    "ORDER BY RegressionId, Branch, Platform, Target, Kind, "
    "FirstMajor, FirstMinor, FirstPatch"
)


class SpannerAccessUnavailableError(OSError):
    """Raised when Spanner credentials, permissions, or network fail."""


def _fetch_access_token() -> str:
    """Mints a Google Cloud OAuth2 access token via luci-auth."""
    try:
        completed = subprocess.run(
            [
                "luci-auth",
                "token",
                "-scopes-cloud",
                "-application-default-credentials",
                "allow",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=_TOKEN_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SpannerAccessUnavailableError(str(error)) from error
    access_token = completed.stdout.strip()
    if not access_token:
        raise SpannerAccessUnavailableError("luci-auth returned an empty token")
    return access_token


def _post_spanner_json(
    endpoint_url: str, access_token: str, payload_by_field: Mapping[str, Any]
) -> dict[str, Any]:
    """Posts JSON to the Spanner REST API with quota-project fallback."""
    encoded_body = json.dumps(dict(payload_by_field)).encode("utf-8")
    request_header_by_name = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "X-Goog-User-Project": _SPANNER_PROJECT,
    }
    for _ in range(_MAX_QUOTA_HEADER_ATTEMPTS):
        http_request = urllib_request.Request(
            endpoint_url,
            data=encoded_body,
            headers=request_header_by_name,
            method="POST",
        )
        try:
            with urllib_request.urlopen(
                http_request, timeout=_SPANNER_HTTP_TIMEOUT_SECONDS
            ) as response:
                parsed_by_key: dict[str, Any] = json.loads(
                    response.read().decode("utf-8")
                )
                return parsed_by_key
        except urllib_error.HTTPError as http_error:
            error_body = http_error.read().decode("utf-8", errors="replace")
            if (
                http_error.code == 403
                and "USER_PROJECT_DENIED" in error_body
                and "X-Goog-User-Project" in request_header_by_name
            ):
                request_header_by_name.pop("X-Goog-User-Project", None)
                continue
            raise SpannerAccessUnavailableError(
                f"Spanner HTTP {http_error.code}: {error_body}"
            ) from http_error
        except (OSError, ValueError) as network_error:
            raise SpannerAccessUnavailableError(
                f"Spanner request failed: {network_error}"
            ) from network_error
    raise SpannerAccessUnavailableError("Spanner quota-project retry exhausted")


def _delete_spanner_session(session_name: str, access_token: str) -> None:
    """Deletes a temporary Spanner REST session on a best-effort basis."""
    http_request = urllib_request.Request(
        f"{_SPANNER_API_BASE}/{session_name}",
        headers={
            "Authorization": f"Bearer {access_token}",
            "X-Goog-User-Project": _SPANNER_PROJECT,
        },
        method="DELETE",
    )
    try:
        with urllib_request.urlopen(
            http_request, timeout=_SPANNER_HTTP_TIMEOUT_SECONDS
        ):
            pass
    except OSError:
        pass


def _decode_record_row(
    value_by_column: Mapping[str, Any],
) -> bad_firmware_models.BadFirmwareRecord:
    """Decodes a Spanner row mapping into a BadFirmwareRecord."""
    first_version = bad_firmware_models.FirmwareVersion(
        int(value_by_column["FirstMajor"]),
        int(value_by_column["FirstMinor"]),
        int(value_by_column["FirstPatch"]),
    )
    last_version: bad_firmware_models.FirmwareVersion | None = None
    if (
        value_by_column.get("LastMajor") is not None
        and value_by_column.get("LastMinor") is not None
        and value_by_column.get("LastPatch") is not None
    ):
        last_version = bad_firmware_models.FirmwareVersion(
            int(value_by_column["LastMajor"]),
            int(value_by_column["LastMinor"]),
            int(value_by_column["LastPatch"]),
        )
    return bad_firmware_models.BadFirmwareRecord(
        regression_id=int(value_by_column["RegressionId"]),
        primary_issue_id=int(value_by_column["PrimaryIssueId"]),
        impact_summary=str(value_by_column.get("ImpactSummary") or ""),
        enforcement=str(value_by_column.get("Enforcement") or "")
        .strip()
        .upper(),
        platform=str(value_by_column.get("Platform") or "").strip().lower(),
        target=str(value_by_column.get("Target") or "").strip().lower(),
        kind=str(value_by_column.get("Kind") or "").strip().lower(),
        branch=str(value_by_column.get("Branch") or "").strip(),
        first_version=first_version,
        last_version=last_version,
    )


def query_bad_firmware_records(
    platform: str = "",
) -> tuple[bad_firmware_models.BadFirmwareRecord, ...]:
    """Queries Spanner BadFirmwareRecords for platform (or all platforms).

    Args:
        platform: Optional board name filter; empty fetches all platforms.

    Returns:
        Tuple of BadFirmwareRecord entries matching platform.

    Raises:
        SpannerAccessUnavailableError: When credentials, Spanner IAM, or
            network access to build_metadata are unavailable.
    """
    if os.environ.get(_SKIP_NETWORK_ENV):
        raise SpannerAccessUnavailableError(f"{_SKIP_NETWORK_ENV} is set")
    access_token = _fetch_access_token()
    session_by_key = _post_spanner_json(
        f"{_SPANNER_API_BASE}/{_SPANNER_DATABASE_PATH}/sessions",
        access_token,
        {},
    )
    session_name = str(session_by_key.get("name") or "")
    if not session_name:
        raise SpannerAccessUnavailableError(
            "Spanner session response did not include a session name"
        )
    clean_platform = platform.strip().removesuffix("-kernelnext").lower()
    try:
        query_by_key = _post_spanner_json(
            f"{_SPANNER_API_BASE}/{session_name}:executeSql",
            access_token,
            {
                "sql": _QUERY_BAD_FIRMWARE_SQL,
                "params": {"platform": clean_platform},
                "paramTypes": {"platform": {"code": "STRING"}},
            },
        )
    finally:
        _delete_spanner_session(session_name, access_token)
    fields = (
        query_by_key.get("metadata", {}).get("rowType", {}).get("fields", [])
    )
    column_names = [
        str(field_by_key.get("name", "")) for field_by_key in fields
    ]
    return tuple(
        _decode_record_row(dict(zip(column_names, raw_row)))
        for raw_row in query_by_key.get("rows", [])
    )
