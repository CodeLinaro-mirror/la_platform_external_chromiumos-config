# Copyright 2020 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Shared PRESUBMIT entrypoint symlinked by ChromeOS Boxster project repos."""

# pylint: disable=invalid-name,wrong-import-position

import sys


sys.path.insert(1, "config/presubmit")
import presubmits  # pylint: disable=import-error


USE_PYTHON3 = True


def CheckChangeOnUpload(input_api, output_api):
    """Runs Boxster project checks during repo upload."""
    results = []
    results.extend(presubmits.CheckGenConfig(input_api, output_api))
    # Note that we only run this on upload. On the commit side in CQ there is a
    # separate builder that executes this check.
    results.extend(presubmits.CheckChecker(input_api, output_api))
    results.extend(presubmits.CheckPinnedFirmware(input_api, output_api))
    return results


def CheckChangeOnCommit(input_api, output_api):
    """Runs Boxster project checks during CQ submission."""
    results = []
    results.extend(presubmits.CheckGenConfig(input_api, output_api))
    results.extend(presubmits.CheckPinnedFirmware(input_api, output_api))
    return results
