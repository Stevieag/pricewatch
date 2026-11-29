# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""Shared test helpers."""
from __future__ import annotations

import sys
import tempfile


def tmpdir(**kw) -> tempfile.TemporaryDirectory:
    """A temporary folder. On Windows an open SQLite file can't be deleted, so a test's
    database still open at clean-up mustn't fail the test (Python 3.10+ can skip it)."""
    if sys.version_info >= (3, 10):
        kw.setdefault("ignore_cleanup_errors", True)
    return tempfile.TemporaryDirectory(**kw)
