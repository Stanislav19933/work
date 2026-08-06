#!/usr/bin/env python3
from __future__ import annotations

import io
import json
import math
import time
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import requests

YEAR_MONTH = "2026-07"
INTERVAL = "5m"
TARGET_SYMBOLS = 100
ROUNDTRIP_COST = 0.001  # 0.10% full entry+exit cost
HORIZONS = (15, 30, 60)
OUT = Path("results")
OUT.mkdir(exist_ok=True)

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
""".split()

COLS = [
    "open_time", "open", "high", "low", "close", "volume", "close_time",
    "quote_volume", "trades", "taker_buy_base", "taker_buy_quote", "ignore",
]

session = requests.Session()
session.headers["User-Agent"] = "smooth-shock-research/1.0"


def download(symbol: str) -> pd.DataFrame:
    url = (
        "https://data.binance.vision/data/futures/um/monthly/klines/"
        f"{symbol}/{INTERVAL}/{symbol}-{INTERVAL}-{YEAR_MONTH}.zip"
    )
    last = None
    for attempt in range(5):
        try:
            r = session.get(url, timeout=45)
            if r.status_code == 404:
                raise FileNotFoundError("monthly archive not found")
            r.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                name = next(x for x in zf.namelist() if x.lower().endswith(".csv"))
                with zf.open(name) as fh:
                    df = pd.read_csv(fh, header=None, dtype=str)
            break
        except FileNotFoundError:
            raise
        except Exception as exc:
            last = exc
            time.sleep(2 ** attempt)
    else:
        raise RuntimeError(f"download failed: {last}")

    df = df.iloc[:, :12].copy()
    if df.shape[1] != 12:
        raise RuntimeError(f"unexpected columns: {df.shape[1]}")
    df.columns = COLS
    if not str(df.iloc[0, 0]).replace(".", "", 1).isdigit():
        df = df.iloc[1:].copy()
    for c in ["open_time", "open", "high", "low", "close", "close_time"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["open_time", "open", "high", "low", "close", "close_time"])
    if df.empty:
        raise RuntimeError("empty archive")
    if float(df["open_time"].median()) > 100_000_000_000_000:
        df["open_time"] /= 1000
        df["close_time"] /= 1000
    df["open_time"] = df["open_time"].astype("int64")
    df["close_time"] = df["close_time"].astype("int64")
    for c in ["open", "high", "low", "close"]:
        df[c] = df[c].astype(float)
    df = df.drop_duplicates("open_time").sort_values("open_time").reset_index(drop=True)
    if len(df) < 8500:
        raise RuntimeError(f"incomplete month: {len(df)} bars")
    return df


def cooldown(mask: pd.Series, bars: int = 12) -> pd.Series:
    out = np.zeros(len(mask), dtype=bool)
    prev = -10**9
    for i in np.flatnonzero(mask.fillna(False).to_numpy(bool)):
        if i - prev >= bars:
            out[i] = True
            prev = i
    return pd.Series(out, index=mask.index)


def signals(df: pd.DataFrame) -> pd.DataFrame:
    ret = df.close.pct_change()
    absret = ret.abs()
    vol = ret.shift(1).rolling(48, min_periods=48).std()

    move = df.close / df.close.shift(6) - 1
    pos = (ret > 0).rolling(6, min_periods=6).sum()
    neg = (ret < 0).rolling(6, min_periods=6).sum()
    same = pd.Series(np.where(move >= 0, pos, neg), index=df.index)
    one_share = absret.rolling(6, min_periods=6).max() / move.abs().replace(0, np.nan)
    smooth_thr = np.maximum(0.006, 2.5 * vol * math.sqrt(6))
    smooth_raw = (
        vol.notna() & move.abs().ge(smooth_thr) & same.ge(5) & one_share.le(0.55)
    )

    prev_abs = absret.shift(1).rolling(6, min_periods=6).sum()
    isolation = absret / (absret + prev_abs).replace(0, np.nan)
    prev_move = df.close.shift(1) / df.close.shift(7) - 1
    shock_thr = np.maximum(0.008, 4.0 * vol)
    quiet = np.maximum(absret * 0.5, 0.004)
    shock_raw = (
        vol.notna() & absret.ge(shock_thr) & isolation.ge(0.55) & prev_move.abs().le(quiet)
    )
    smooth_raw &= ~shock_raw

    return pd.DataFrame({
        "smooth": cooldown(smooth_raw),
        "smooth_dir": np.sign(move),
        "smooth_move": move,
        "smooth_shape": one_share,
        "shock": cooldown(shock_raw),
        "shock_dir": -np.sign(ret),
        "shock_move": ret,
        "shock_shape": isolation,
        "vol": vol,
    })


def evaluate(symbol: str, df: pd.DataFrame) -> list[dict]:
    sig = signals(df)
    rows = []
    for strategy in ("smooth", "shock"):
        for i in np.flatnonzero(sig[strategy].to_numpy(bool)):
            entry_i = i + 1
            if entry_i >= len(df):
                continue
            direction = int(sig.at[i, f"{strategy}_dir"])
            if direction not in (-1, 1):
                continue
            entry = float(df.at[entry_i, "open"])
            for horizon in HORIZONS:
                exit_i = entry_i + horizon // 5
                if exit_i >= len(df):
                    continue
                exit_price = float(df.at[exit_i, "open"])
                gross = direction * (exit_price / entry - 1)
                path = df.iloc[entry_i:exit_i]
                if direction > 0:
                    mfe = float(path.high.max() / entry - 1)
                    mae = float(path.low.min() / entry - 1)
                else:
                    mfe = float(1 - path.low.min() / entry)
                    mae = float(1 - path.high.max() / entry)
                rows.append({
                    "symbol": symbol,
                    "strategy": strategy,
                    "direction": "long" if direction > 0 else "short",
                    "signal_time": pd.to_datetime(int(df.at[i, "close_time"]), unit="ms", utc=True).isoformat(),
                    "entry_time": pd.to_datetime(int(df.at[entry_i, "open_time"]), unit="ms", utc=True).isoformat(),
                    "horizon_minutes": horizon,
                    "entry_price": entry,
                    "exit_price": exit_price,
                    "gross_return": gross,
                    "net_return": gross - ROUNDTRIP_COST,
                    "mfe": mfe,
                    "mae": mae,
                    "signal_move": float(sig.at[i, f"{strategy}_move"]),
                    "shape_metric": float(sig.at[i, f"{strategy}_shape"]),
                    "prior_vol": float(sig.at[i, "vol"]),
                })
    return rows


def stats(group: pd.DataFrame) -> dict:
    x = group.net_return.dropna()
    n = len(x)
    mean = float(x.mean()) if n else np.nan
    se = float(x.std(ddof=1) / math.sqrt(n)) if n > 1 else np.nan
    gains = float(x[x > 0].sum())
    losses = float(-x[x < 0].sum())
    return {
        "events": n,
        "symbols": group.symbol.nunique(),
        "gross_mean_pct": group.gross_return.mean() * 100,
        "net_mean_pct": mean * 100,
        "net_median_pct": x.median() * 100,
        "win_rate_pct": (x > 0).mean() * 100,
        "profit_factor": gains / losses if losses else np.nan,
        "mean_mfe_pct": group.mfe.mean() * 100,
        "mean_mae_pct": group.mae.mean() * 100,
        "ci95_low_pct": (mean - 1.96 * se) * 100,
        "ci95_high_pct": (mean + 1.96 * se) * 100,
    }


def summaries(events: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    dt = pd.to_datetime(events.entry_time, utc=True)
    midpoint = dt.min() + (dt.max() - dt.min()) / 2
    work = events.copy()
    work["sample"] = np.where(dt <= midpoint, "first_half", "second_half")
    rows = []
    for sample, part in [("all", work), *list(work.groupby("sample"))]:
        for (strategy, horizon), group in part.groupby(["strategy", "horizon_minutes"]):
            row = {"sample": sample, "strategy": strategy, "horizon_minutes": horizon}
            row.update(stats(group))
            rows.append(row)
    summary = pd.DataFrame(rows).sort_values(["sample", "strategy", "horizon_minutes"])

    symbol_rows = []
    for (symbol, strategy, horizon), group in events.groupby(["symbol", "strategy", "horizon_minutes"]):
        row = {"symbol": symbol, "strategy": strategy, "horizon_minutes": horizon}
        row.update(stats(group))
        symbol_rows.append(row)
    return summary, pd.DataFrame(symbol_rows)


def report(summary: pd.DataFrame, accepted: list[dict], failed: list[dict], event_count: int) -> str:
    lines = [
        "# Smooth continuation vs isolated shock reversion",
        "",
        f"Period: {YEAR_MONTH}; Binance USD-M perpetual 5m archives.",
        f"Symbols accepted: {len(accepted)}; skipped: {len(failed)}.",
        "Entry: next candle open. Exits: 15/30/60 minutes. No stop.",
        "Net result subtracts 0.10% round-trip cost. Funding and extra slippage are not included.",
        "",
        "| Strategy | Horizon | Events | Net mean | Median | Win rate | PF | 95% CI |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in summary[summary.sample == "all"].iterrows():
        lines.append(
            f"| {r.strategy} | {int(r.horizon_minutes)}m | {int(r.events)} | "
            f"{r.net_mean_pct:.4f}% | {r.net_median_pct:.4f}% | {r.win_rate_pct:.2f}% | "
            f"{r.profit_factor:.3f} | [{r.ci95_low_pct:.4f}%, {r.ci95_high_pct:.4f}%] |"
        )
    lines += ["", "## Time split", "", "| Half | Strategy | Horizon | Events | Net mean | Win rate |", "|---|---|---:|---:|---:|---:|"]
    for _, r in summary[summary.sample != "all"].iterrows():
        lines.append(
            f"| {r['sample']} | {r.strategy} | {int(r.horizon_minutes)}m | {int(r.events)} | "
            f"{r.net_mean_pct:.4f}% | {r.win_rate_pct:.2f}% |"
        )
    lines += [
        "",
        "This is a signal screen, not a capital-constrained portfolio simulation. Crypto events are correlated, so the naive confidence interval is optimistic.",
        f"Event-horizon rows: {event_count}.",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    all_rows = []
    accepted = []
    failed = []
    for symbol in CANDIDATES:
        if len(accepted) >= TARGET_SYMBOLS:
            break
        try:
            print(f"[{len(accepted)+1}/{TARGET_SYMBOLS}] {symbol}", flush=True)
            df = download(symbol)
            rows = evaluate(symbol, df)
            all_rows.extend(rows)
            accepted.append({"symbol": symbol, "bars": len(df), "event_horizon_rows": len(rows)})
            print(f"accepted {symbol}: {len(df)} bars, {len(rows)} rows", flush=True)
        except Exception as exc:
            failed.append({"symbol": symbol, "error": f"{type(exc).__name__}: {exc}"})
            print(f"skipped {symbol}: {exc}", flush=True)

    pd.DataFrame(accepted).to_csv(OUT / "universe.csv", index=False)
    pd.DataFrame(failed).to_csv(OUT / "failures.csv", index=False)
    events = pd.DataFrame(all_rows)
    events.to_csv(OUT / "events.csv", index=False)
    if len(accepted) < TARGET_SYMBOLS or events.empty:
        print(f"insufficient result: accepted={len(accepted)}, events={len(events)}")
        return 2
    summary, symbol_summary = summaries(events)
    summary.to_csv(OUT / "summary.csv", index=False)
    symbol_summary.to_csv(OUT / "symbol_summary.csv", index=False)
    (OUT / "config.json").write_text(json.dumps({
        "period": YEAR_MONTH,
        "interval": INTERVAL,
        "symbols": TARGET_SYMBOLS,
        "horizons_minutes": HORIZONS,
        "roundtrip_cost": ROUNDTRIP_COST,
        "smooth": {"window_bars": 6, "min_move": 0.006, "sigma": 2.5, "same_direction_bars": 5, "max_single_share": 0.55},
        "shock": {"min_move": 0.008, "sigma": 4.0, "isolation": 0.55, "prior_bars": 6},
    }, indent=2), encoding="utf-8")
    text = report(summary, accepted, failed, len(events))
    (OUT / "report.md").write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
