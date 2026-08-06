#!/usr/bin/env python3
"""Run the fixed smooth-vs-shock screen on May-July 2026 archives."""

from __future__ import annotations

import pandas as pd

import smooth_shock_run as base

MONTHS = ("2026-05", "2026-06", "2026-07")
PERIOD_LABEL = "2026-05..2026-07"
_original_download = base.download


def download_three_months(symbol: str) -> pd.DataFrame:
    pieces: list[pd.DataFrame] = []
    try:
        for month in MONTHS:
            base.YEAR_MONTH = month
            pieces.append(_original_download(symbol))
    finally:
        base.YEAR_MONTH = PERIOD_LABEL
    frame = pd.concat(pieces, ignore_index=True)
    frame = frame.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    if len(frame) < 26_000:
        raise RuntimeError(f"incomplete three-month history: {len(frame)} bars")
    return frame


base.YEAR_MONTH = PERIOD_LABEL
base.download = download_three_months

if __name__ == "__main__":
    raise SystemExit(base.main())

# Control commit to trigger the registered GitHub Actions workflow.
