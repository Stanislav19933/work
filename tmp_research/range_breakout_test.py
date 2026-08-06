#!/usr/bin/env python3
"""Three-month, 100-symbol test of an immediate narrow-range breakout.

The test is intentionally mechanical and parameter-fixed before results:
- 5-minute Binance USD-M perpetual candles, May-July 2026.
- A narrow range is the rolling high/low range whose width is in a low
  percentile versus the symbol's preceding seven days.
- Two stop orders are considered active from the next candle: buy above the
  upper boundary and sell below the lower boundary. The other order is
  cancelled after one triggers.
- No close confirmation is required.
- Two stop placements are tested: 10% inside the range and the range midpoint.
- The target preserves 2:1 net reward/risk after the configured round-trip cost.
- Intrabar ambiguity is treated conservatively: stop before target.
"""

from __future__ import annotations

import io
import json
import math
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd
import requests

MONTHS = ("2026-05", "2026-06", "2026-07")
INTERVAL = "5m"
TARGET_SYMBOLS = 100
ENTRY_BUFFER = 0.0005  # 0.05% beyond the detected range boundary
MAX_HOLD_BARS = 72  # 6 hours
QUANTILE_LOOKBACK_BARS = 7 * 24 * 12
QUANTILE_MIN_BARS = 2 * 24 * 12
OUT = Path("results")
OUT.mkdir(exist_ok=True)

# Base cost deliberately exceeds a typical 0.10% taker round trip. The stress
# case leaves another 0.04% for slippage and other execution loss.
COSTS = {"cost_12bps": 0.0012, "stress_16bps": 0.0016}
STOP_MODES = {"near_10pct": 0.10, "mid_50pct": 0.50}

# Primary setup: 60-minute range, bottom 20% of its own recent widths.
# Additional setups are a pre-declared robustness check, not an optimization.
SETUPS = (
    ("range_30m_q20", 6, 0.20),
    ("range_60m_q10", 12, 0.10),
    ("range_60m_q20", 12, 0.20),
    ("range_60m_q30", 12, 0.30),
    ("range_120m_q20", 24, 0.20),
)
PRIMARY_SETUP = "range_60m_q20"
FORWARD_HORIZONS = (15, 30, 60, 120)

CANDIDATES = """
BTCUSDT ETHUSDT SOLUSDT XRPUSDT DOGEUSDT BNBUSDT ADAUSDT TRXUSDT AVAXUSDT LINKUSDT
BCHUSDT HYPEUSDT SUIUSDT LTCUSDT XLMUSDT AAVEUSDT UNIUSDT DOTUSDT NEARUSDT FILUSDT
ETCUSDT ATOMUSDT APTUSDT ARBUSDT OPUSDT INJUSDT TIAUSDT ONDOUSDT ENAUSDT WLDUSDT
TAOUSDT FETUSDT RENDERUSDT PENDLEUSDT ETHFIUSDT LDOUSDT JUPUSDT JTOUSDT CRVUSDT SANDUSDT
APEUSDT AXSUSDT GALAUSDT 1000PEPEUSDT 1000BONKUSDT 1000SHIBUSDT WIFUSDT PENGUUSDT FARTCOINUSDT TRUMPUSDT
KAITOUSDT PUMPUSDT SPXUSDT PNUTUSDT TURBOUSDT NOTUSDT SEIUSDT PYTHUSDT STRKUSDT DYDXUSDT
ZROUSDT KASUSDT POLUSDT RUNEUSDT ARUSDT ZECUSDT DASHUSDT XMRUSDT BOMEUSDT HMSTRUSDT
VIRTUALUSDT EIGENUSDT JASMYUSDT MANAUSDT GRTUSDT ALGOUSDT HBARUSDT VETUSDT THETAUSDT IOTAUSDT
KAVAUSDT QNTUSDT IMXUSDT AEROUSDT ORDIUSDT TRBUSDT COMPUSDT SNXUSDT RSRUSDT STXUSDT
ICPUSDT CAKEUSDT EGLDUSDT RLCUSDT KSMUSDT ZENUSDT NEOUSDT ENJUSDT QTUMUSDT CHZUSDT
MKRUSDT GMXUSDT LPTUSDT ENSUSDT FLOWUSDT MINAUSDT ROSEUSDT ZILUSDT ONEUSDT IOTXUSDT
KNCUSDT BANDUSDT WOOUSDT 1000LUNCUSDT USTCUSDT SUSHIUSDT 1INCHUSDT CELOUSDT ANKRUSDT ZRXUSDT
RVNUSDT CKBUSDT HOTUSDT IOSTUSDT CELRUSDT 1000FLOKIUSDT 1000SATSUSDT BEAMXUSDT TLMUSDT GMTUSDT
PEOPLEUSDT MAGICUSDT BLURUSDT BIGTIMEUSDT ARKMUSDT CYBERUSDT WAXPUSDT IDUSDT MANTAUSDT ALTUSDT PIXELUSDT
LRCUSDT BATUSDT XTZUSDT SXPUSDT ICXUSDT BALUSDT ALPHAUSDT COTIUSDT DENTUSDT GTCUSDT
SKLUSDT STORJUSDT MASKUSDT API3USDT C98USDT LINAUSDT LITUSDT BELUSDT FLMUSDT ATAUSDT
BAKEUSDT DODOUSDT NKNUSDT HFTUSDT HOOKUSDT FXSUSDT OGNUSDT YGGUSDT ACHUSDT DARUSDT
""".split()

COLUMNS = [
    "open_time", "open", "high", "low", "close", "volume", "close_time",
    "quote_volume", "trades", "taker_buy_base", "taker_buy_quote", "ignore",
]
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "narrow-range-breakout-research/1.0"


@dataclass(frozen=True)
class Breakout:
    symbol: str
    setup: str
    detection_index: int
    entry_index: int
    direction: int
    entry_price: float
    upper: float
    lower: float
    range_width_pct: float
    threshold_width_pct: float
    age_bars: int
    gap_entry: bool


def download_month(symbol: str, month: str) -> pd.DataFrame:
    url = (
        "https://data.binance.vision/data/futures/um/monthly/klines/"
        f"{symbol}/{INTERVAL}/{symbol}-{INTERVAL}-{month}.zip"
    )
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            response = SESSION.get(url, timeout=45)
            if response.status_code == 404:
                raise FileNotFoundError(f"archive missing for {month}")
            response.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                csv_name = next(name for name in archive.namelist() if name.lower().endswith(".csv"))
                with archive.open(csv_name) as handle:
                    frame = pd.read_csv(handle, header=None, dtype=str)
            break
        except FileNotFoundError:
            raise
        except Exception as exc:
            last_error = exc
            time.sleep(2**attempt)
    else:
        raise RuntimeError(f"download failed: {last_error}")

    frame = frame.iloc[:, : len(COLUMNS)].copy()
    if frame.shape[1] != len(COLUMNS):
        raise RuntimeError(f"unexpected columns: {frame.shape[1]}")
    frame.columns = COLUMNS
    if not str(frame.iloc[0, 0]).replace(".", "", 1).isdigit():
        frame = frame.iloc[1:].copy()
    for column in ["open_time", "open", "high", "low", "close", "close_time"]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna(subset=["open_time", "open", "high", "low", "close", "close_time"])
    if frame.empty:
        raise RuntimeError("empty archive")
    if float(frame["open_time"].median()) > 100_000_000_000_000:
        frame["open_time"] /= 1000
        frame["close_time"] /= 1000
    frame["open_time"] = frame["open_time"].astype("int64")
    frame["close_time"] = frame["close_time"].astype("int64")
    for column in ["open", "high", "low", "close"]:
        frame[column] = frame[column].astype(float)
    frame = frame.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    if len(frame) < 8_300:
        raise RuntimeError(f"incomplete month {month}: {len(frame)} bars")
    return frame


def download_symbol(symbol: str) -> pd.DataFrame:
    parts = [download_month(symbol, month) for month in MONTHS]
    frame = pd.concat(parts, ignore_index=True)
    frame = frame.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    if len(frame) < 26_000:
        raise RuntimeError(f"incomplete three-month history: {len(frame)} bars")
    return frame


def find_breakouts(symbol: str, frame: pd.DataFrame, setup: str, window: int, quantile: float) -> list[Breakout]:
    upper_series = frame["high"].rolling(window, min_periods=window).max()
    lower_series = frame["low"].rolling(window, min_periods=window).min()
    width_series = upper_series / lower_series - 1.0
    threshold_series = width_series.shift(1).rolling(
        QUANTILE_LOOKBACK_BARS,
        min_periods=QUANTILE_MIN_BARS,
    ).quantile(quantile)
    narrow = width_series.le(threshold_series) & threshold_series.notna()

    active: dict[str, float | int] | None = None
    breakouts: list[Breakout] = []
    max_age = window * 2

    for index in range(len(frame)):
        if active is not None:
            detection_index = int(active["detection_index"])
            age = index - detection_index
            if age > max_age:
                active = None
            elif index > detection_index:
                upper = float(active["upper"])
                lower = float(active["lower"])
                buy_trigger = upper * (1.0 + ENTRY_BUFFER)
                sell_trigger = lower * (1.0 - ENTRY_BUFFER)
                open_price = float(frame.at[index, "open"])
                high_price = float(frame.at[index, "high"])
                low_price = float(frame.at[index, "low"])

                direction = 0
                entry_price = float("nan")
                gap_entry = False
                if open_price >= buy_trigger:
                    direction = 1
                    entry_price = open_price
                    gap_entry = True
                elif open_price <= sell_trigger:
                    direction = -1
                    entry_price = open_price
                    gap_entry = True
                else:
                    buy_hit = high_price >= buy_trigger
                    sell_hit = low_price <= sell_trigger
                    if buy_hit and sell_hit:
                        # The candle path is unknown. Skipping is safer than
                        # choosing the profitable side after seeing the bar.
                        active = None
                        continue
                    if buy_hit:
                        direction = 1
                        entry_price = buy_trigger
                    elif sell_hit:
                        direction = -1
                        entry_price = sell_trigger

                if direction:
                    range_width_pct = upper / lower - 1.0
                    breakouts.append(
                        Breakout(
                            symbol=symbol,
                            setup=setup,
                            detection_index=detection_index,
                            entry_index=index,
                            direction=direction,
                            entry_price=entry_price,
                            upper=upper,
                            lower=lower,
                            range_width_pct=range_width_pct,
                            threshold_width_pct=float(active["threshold"]),
                            age_bars=age,
                            gap_entry=gap_entry,
                        )
                    )
                    active = None
                    continue

        if active is None and bool(narrow.iat[index]):
            active = {
                "detection_index": index,
                "upper": float(upper_series.iat[index]),
                "lower": float(lower_series.iat[index]),
                "threshold": float(threshold_series.iat[index]),
            }

    return breakouts


def forward_rows(event: Breakout, frame: pd.DataFrame) -> list[dict]:
    rows: list[dict] = []
    for horizon in FORWARD_HORIZONS:
        exit_index = event.entry_index + horizon // 5
        if exit_index >= len(frame):
            continue
        exit_price = float(frame.at[exit_index, "open"])
        gross = event.direction * (exit_price / event.entry_price - 1.0)
        rows.append(
            {
                "symbol": event.symbol,
                "setup": event.setup,
                "direction": "long" if event.direction > 0 else "short",
                "entry_index": event.entry_index,
                "entry_time": pd.to_datetime(
                    int(frame.at[event.entry_index, "open_time"]), unit="ms", utc=True
                ).isoformat(),
                "horizon_minutes": horizon,
                "gross_return": gross,
                "net_return_12bps": gross - COSTS["cost_12bps"],
                "range_width_pct": event.range_width_pct,
                "age_bars": event.age_bars,
                "gap_entry": event.gap_entry,
            }
        )
    return rows


def simulate_trade(
    event: Breakout,
    frame: pd.DataFrame,
    stop_mode: str,
    stop_fraction: float,
    cost_name: str,
    cost: float,
) -> dict | None:
    width_absolute = event.upper - event.lower
    if width_absolute <= 0 or event.entry_price <= 0:
        return None

    if event.direction > 0:
        stop_price = event.upper - stop_fraction * width_absolute
    else:
        stop_price = event.lower + stop_fraction * width_absolute

    stop_distance = abs(event.entry_price - stop_price) / event.entry_price
    if stop_distance <= 0:
        return None

    # Net loss at stop = stop_distance + cost.
    # For a true 2:1 net ratio, target gross distance must satisfy:
    # target_distance - cost = 2 * (stop_distance + cost).
    target_distance = 2.0 * stop_distance + 3.0 * cost
    if event.direction > 0:
        target_price = event.entry_price * (1.0 + target_distance)
    else:
        target_price = event.entry_price * (1.0 - target_distance)
        if target_price <= 0:
            return None

    last_index = min(event.entry_index + MAX_HOLD_BARS, len(frame) - 1)
    exit_index = last_index
    exit_price = float(frame.at[last_index, "close"])
    exit_reason = "timeout"
    ambiguous_entry_bar = False

    for index in range(event.entry_index, last_index + 1):
        high_price = float(frame.at[index, "high"])
        low_price = float(frame.at[index, "low"])
        if event.direction > 0:
            stop_hit = low_price <= stop_price
            target_hit = high_price >= target_price
        else:
            stop_hit = high_price >= stop_price
            target_hit = low_price <= target_price

        if stop_hit:
            # On the entry candle the adverse extreme may have occurred before
            # the breakout trigger. Counting it as a stop is deliberately
            # conservative and is explicitly marked for later diagnosis.
            ambiguous_entry_bar = index == event.entry_index and not event.gap_entry
            exit_index = index
            exit_price = stop_price
            exit_reason = "stop"
            break
        if target_hit:
            exit_index = index
            exit_price = target_price
            exit_reason = "target"
            break

    gross_return = event.direction * (exit_price / event.entry_price - 1.0)
    net_return = gross_return - cost
    entry_time = pd.to_datetime(
        int(frame.at[event.entry_index, "open_time"]), unit="ms", utc=True
    )
    exit_time = pd.to_datetime(int(frame.at[exit_index, "close_time"]), unit="ms", utc=True)

    return {
        "symbol": event.symbol,
        "setup": event.setup,
        "stop_mode": stop_mode,
        "cost_name": cost_name,
        "cost": cost,
        "direction": "long" if event.direction > 0 else "short",
        "entry_index": event.entry_index,
        "exit_index": exit_index,
        "entry_time": entry_time.isoformat(),
        "exit_time": exit_time.isoformat(),
        "entry_date": entry_time.date().isoformat(),
        "entry_month": entry_time.strftime("%Y-%m"),
        "entry_price": event.entry_price,
        "stop_price": stop_price,
        "target_price": target_price,
        "stop_distance_pct": stop_distance * 100.0,
        "target_distance_pct": target_distance * 100.0,
        "gross_return": gross_return,
        "net_return": net_return,
        "exit_reason": exit_reason,
        "hold_minutes": (exit_index - event.entry_index + 1) * 5,
        "range_width_pct": event.range_width_pct * 100.0,
        "threshold_width_pct": event.threshold_width_pct * 100.0,
        "range_age_minutes": event.age_bars * 5,
        "gap_entry": event.gap_entry,
        "ambiguous_entry_bar_stop": ambiguous_entry_bar,
    }


def remove_overlaps(trades: pd.DataFrame) -> pd.DataFrame:
    if trades.empty:
        return trades
    kept_indices: list[int] = []
    group_columns = ["symbol", "setup", "stop_mode", "cost_name"]
    for _, group in trades.sort_values("entry_index").groupby(group_columns, sort=False):
        last_exit = -1
        for row_index, row in group.iterrows():
            if int(row["entry_index"]) > last_exit:
                kept_indices.append(row_index)
                last_exit = int(row["exit_index"])
    return trades.loc[kept_indices].sort_values(
        ["entry_time", "symbol", "setup", "stop_mode", "cost_name"]
    ).reset_index(drop=True)


def profit_factor(values: pd.Series) -> float:
    gains = float(values[values > 0].sum())
    losses = float(-values[values < 0].sum())
    if losses == 0:
        return float("nan")
    return gains / losses


def trade_stats(group: pd.DataFrame) -> dict:
    net = group["net_return"].dropna()
    day_means = group.groupby("entry_date")["net_return"].mean()
    day_count = len(day_means)
    daily_se = float(day_means.std(ddof=1) / math.sqrt(day_count)) if day_count > 1 else float("nan")
    daily_mean = float(day_means.mean()) if day_count else float("nan")
    return {
        "trades": int(len(net)),
        "symbols": int(group["symbol"].nunique()),
        "days": day_count,
        "net_mean_pct": float(net.mean() * 100.0),
        "net_median_pct": float(net.median() * 100.0),
        "win_rate_pct": float((net > 0).mean() * 100.0),
        "profit_factor": profit_factor(net),
        "target_rate_pct": float((group["exit_reason"] == "target").mean() * 100.0),
        "stop_rate_pct": float((group["exit_reason"] == "stop").mean() * 100.0),
        "timeout_rate_pct": float((group["exit_reason"] == "timeout").mean() * 100.0),
        "mean_hold_minutes": float(group["hold_minutes"].mean()),
        "mean_range_width_pct": float(group["range_width_pct"].mean()),
        "ambiguous_entry_stop_pct": float(group["ambiguous_entry_bar_stop"].mean() * 100.0),
        "daily_cluster_mean_pct": daily_mean * 100.0,
        "daily_ci95_low_pct": (daily_mean - 1.96 * daily_se) * 100.0,
        "daily_ci95_high_pct": (daily_mean + 1.96 * daily_se) * 100.0,
    }


def summarize_trades(trades: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    overall_rows: list[dict] = []
    for keys, group in trades.groupby(["setup", "stop_mode", "cost_name"], sort=True):
        setup, stop_mode, cost_name = keys
        row = {"setup": setup, "stop_mode": stop_mode, "cost_name": cost_name}
        row.update(trade_stats(group))
        overall_rows.append(row)

    direction_rows: list[dict] = []
    for keys, group in trades.groupby(
        ["setup", "stop_mode", "cost_name", "direction"], sort=True
    ):
        setup, stop_mode, cost_name, direction = keys
        row = {
            "setup": setup,
            "stop_mode": stop_mode,
            "cost_name": cost_name,
            "direction": direction,
        }
        row.update(trade_stats(group))
        direction_rows.append(row)

    month_rows: list[dict] = []
    for keys, group in trades.groupby(
        ["setup", "stop_mode", "cost_name", "entry_month"], sort=True
    ):
        setup, stop_mode, cost_name, month = keys
        row = {
            "setup": setup,
            "stop_mode": stop_mode,
            "cost_name": cost_name,
            "month": month,
        }
        row.update(trade_stats(group))
        month_rows.append(row)

    return pd.DataFrame(overall_rows), pd.DataFrame(direction_rows), pd.DataFrame(month_rows)


def summarize_forward(forward: pd.DataFrame) -> pd.DataFrame:
    rows: list[dict] = []
    for keys, group in forward.groupby(["setup", "horizon_minutes", "direction"], sort=True):
        setup, horizon, direction = keys
        values = group["net_return_12bps"]
        rows.append(
            {
                "setup": setup,
                "horizon_minutes": horizon,
                "direction": direction,
                "events": len(group),
                "symbols": group["symbol"].nunique(),
                "net_mean_pct": values.mean() * 100.0,
                "net_median_pct": values.median() * 100.0,
                "win_rate_pct": (values > 0).mean() * 100.0,
                "profit_factor": profit_factor(values),
            }
        )
    return pd.DataFrame(rows)


def make_report(
    overall: pd.DataFrame,
    direction: pd.DataFrame,
    monthly: pd.DataFrame,
    forward_summary: pd.DataFrame,
    accepted: list[dict],
    failures: list[dict],
) -> str:
    primary = overall[
        (overall["setup"] == PRIMARY_SETUP)
        & (overall["cost_name"] == "cost_12bps")
    ].sort_values("stop_mode")

    lines = [
        "# Narrow-range breakout test",
        "",
        "Period: May-July 2026; Binance USD-M perpetual 5-minute candles.",
        f"Successfully processed symbols: {len(accepted)}; skipped candidates: {len(failures)}.",
        "Orders are active from the candle after detection, 0.05% beyond both boundaries, with no close confirmation.",
        "The opposite order is cancelled after entry. Maximum holding time is six hours.",
        "The target is calculated to preserve 2:1 net reward/risk after costs.",
        "Base round-trip cost is 0.12%; the stress case is 0.16%.",
        "When stop and target are both possible inside one candle, stop is counted first.",
        "",
        "## Primary setup: 60-minute range, narrowest 20%",
        "",
        "| Stop | Trades | Net mean | Median | Win rate | PF | Target | Stop | Timeout | Daily 95% CI |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, row in primary.iterrows():
        lines.append(
            f"| {row.stop_mode} | {int(row.trades)} | {row.net_mean_pct:.4f}% | "
            f"{row.net_median_pct:.4f}% | {row.win_rate_pct:.2f}% | "
            f"{row.profit_factor:.3f} | {row.target_rate_pct:.2f}% | "
            f"{row.stop_rate_pct:.2f}% | {row.timeout_rate_pct:.2f}% | "
            f"[{row.daily_ci95_low_pct:.4f}%, {row.daily_ci95_high_pct:.4f}%] |"
        )

    lines += [
        "",
        "## Parameter robustness, base cost",
        "",
        "| Setup | Stop | Trades | Net mean | Win rate | PF |",
        "|---|---|---:|---:|---:|---:|",
    ]
    robustness = overall[overall["cost_name"] == "cost_12bps"].sort_values(
        ["setup", "stop_mode"]
    )
    for _, row in robustness.iterrows():
        lines.append(
            f"| {row.setup} | {row.stop_mode} | {int(row.trades)} | "
            f"{row.net_mean_pct:.4f}% | {row.win_rate_pct:.2f}% | {row.profit_factor:.3f} |"
        )

    lines += [
        "",
        "## Primary setup by direction",
        "",
        "| Stop | Direction | Trades | Net mean | Win rate | PF |",
        "|---|---|---:|---:|---:|---:|",
    ]
    primary_direction = direction[
        (direction["setup"] == PRIMARY_SETUP)
        & (direction["cost_name"] == "cost_12bps")
    ].sort_values(["stop_mode", "direction"])
    for _, row in primary_direction.iterrows():
        lines.append(
            f"| {row.stop_mode} | {row.direction} | {int(row.trades)} | "
            f"{row.net_mean_pct:.4f}% | {row.win_rate_pct:.2f}% | {row.profit_factor:.3f} |"
        )

    lines += [
        "",
        "## Primary setup by month",
        "",
        "| Stop | Month | Trades | Net mean | Win rate | PF |",
        "|---|---|---:|---:|---:|---:|",
    ]
    primary_month = monthly[
        (monthly["setup"] == PRIMARY_SETUP)
        & (monthly["cost_name"] == "cost_12bps")
    ].sort_values(["stop_mode", "month"])
    for _, row in primary_month.iterrows():
        lines.append(
            f"| {row.stop_mode} | {row.month} | {int(row.trades)} | "
            f"{row.net_mean_pct:.4f}% | {row.win_rate_pct:.2f}% | {row.profit_factor:.3f} |"
        )

    lines += [
        "",
        "## Raw directional edge after breakout",
        "",
        "These fixed-horizon returns ignore stop/target management and subtract 0.12% cost.",
        "",
        "| Setup | Direction | Horizon | Events | Net mean | Win rate | PF |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    forward_primary = forward_summary[forward_summary["setup"] == PRIMARY_SETUP].sort_values(
        ["direction", "horizon_minutes"]
    )
    for _, row in forward_primary.iterrows():
        lines.append(
            f"| {row.setup} | {row.direction} | {int(row.horizon_minutes)}m | "
            f"{int(row.events)} | {row.net_mean_pct:.4f}% | "
            f"{row.win_rate_pct:.2f}% | {row.profit_factor:.3f} |"
        )

    lines += [
        "",
        "## Important limitations",
        "",
        "- This is a per-symbol simulation. It does not assume unlimited simultaneous capital, because overlapping trades on the same symbol are removed, but it does not yet enforce a portfolio-wide position limit.",
        "- Monthly archive candles cannot reveal the exact order of high and low inside a five-minute candle. Ambiguous cases are handled against the strategy.",
        "- The candidate list was fixed before results, but requiring complete May-July history excludes later listings.",
        "- A positive result still requires a later portfolio simulation with exchange quantity rules, real spreads, order latency and rejected orders.",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    all_trades: list[dict] = []
    all_forward: list[dict] = []
    accepted: list[dict] = []
    failures: list[dict] = []

    for symbol in CANDIDATES:
        if len(accepted) >= TARGET_SYMBOLS:
            break
        try:
            print(f"[{len(accepted) + 1}/{TARGET_SYMBOLS}] downloading {symbol}", flush=True)
            frame = download_symbol(symbol)
            symbol_breakouts = 0
            symbol_trade_rows = 0

            for setup_name, window, quantile in SETUPS:
                events = find_breakouts(symbol, frame, setup_name, window, quantile)
                symbol_breakouts += len(events)
                for event in events:
                    all_forward.extend(forward_rows(event, frame))
                    for stop_mode, stop_fraction in STOP_MODES.items():
                        for cost_name, cost in COSTS.items():
                            trade = simulate_trade(
                                event,
                                frame,
                                stop_mode,
                                stop_fraction,
                                cost_name,
                                cost,
                            )
                            if trade is not None:
                                all_trades.append(trade)
                                symbol_trade_rows += 1

            accepted.append(
                {
                    "symbol": symbol,
                    "bars": len(frame),
                    "breakout_events": symbol_breakouts,
                    "raw_trade_rows": symbol_trade_rows,
                }
            )
            print(
                f"accepted {symbol}: {len(frame)} bars, {symbol_breakouts} breakouts",
                flush=True,
            )
        except Exception as exc:
            failures.append({"symbol": symbol, "error": f"{type(exc).__name__}: {exc}"})
            print(f"skipped {symbol}: {exc}", flush=True)

    pd.DataFrame(accepted).to_csv(OUT / "universe.csv", index=False)
    pd.DataFrame(failures, columns=["symbol", "error"]).to_csv(OUT / "failures.csv", index=False)

    if len(accepted) < TARGET_SYMBOLS:
        print(f"Only {len(accepted)} symbols were accepted", flush=True)
        return 2

    trades = pd.DataFrame(all_trades)
    forward = pd.DataFrame(all_forward)
    if trades.empty or forward.empty:
        print("No trades or forward events were generated", flush=True)
        return 3

    raw_count = len(trades)
    trades = remove_overlaps(trades)
    trades.to_csv(OUT / "trades.csv", index=False)
    forward.to_csv(OUT / "forward_events.csv", index=False)

    overall, direction, monthly = summarize_trades(trades)
    forward_summary = summarize_forward(forward)
    overall.to_csv(OUT / "overall_summary.csv", index=False)
    direction.to_csv(OUT / "direction_summary.csv", index=False)
    monthly.to_csv(OUT / "monthly_summary.csv", index=False)
    forward_summary.to_csv(OUT / "forward_summary.csv", index=False)

    config = {
        "months": MONTHS,
        "interval": INTERVAL,
        "target_symbols": TARGET_SYMBOLS,
        "entry_buffer": ENTRY_BUFFER,
        "costs": COSTS,
        "stop_modes": STOP_MODES,
        "setups": SETUPS,
        "primary_setup": PRIMARY_SETUP,
        "max_hold_bars": MAX_HOLD_BARS,
        "quantile_lookback_bars": QUANTILE_LOOKBACK_BARS,
        "raw_trade_rows": raw_count,
        "non_overlapping_trade_rows": len(trades),
    }
    (OUT / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    report = make_report(overall, direction, monthly, forward_summary, accepted, failures)
    (OUT / "report.md").write_text(report, encoding="utf-8")
    print(report, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
