#!/usr/bin/env python3
"""Refresh the static MA monitor JSON, preserving last good results on failures."""
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "data.json"
HORIZONS = [5, 10, 20, 40, 60, 120]
CONFIG = [
    ("沪深300", "sh.000300", "baostock", "2009-01-01"),
    ("中证500", "sh.000905", "baostock", "2009-01-01"),
    ("创业板指", "sz.399006", "baostock", "2009-01-01"),
    ("标普500", "^GSPC", "yfinance", "1997-01-01"),
    ("QQQ", "QQQ", "yfinance", "1997-01-01"),
    ("中概互联ETF", "513050", "akshare", "2017-01-01"),
]

def clean(df):
    d = df[["date", "close"]].copy()
    d["date"] = pd.to_datetime(d["date"], errors="coerce")
    if getattr(d["date"].dt, "tz", None) is not None:
        d["date"] = d["date"].dt.tz_localize(None)
    d["close"] = pd.to_numeric(d["close"], errors="coerce")
    d = d.dropna().loc[lambda z: z.close > 0]
    return d.sort_values("date").drop_duplicates("date").reset_index(drop=True)

def fetch_bs(bs, ticker, start, end):
    rs = bs.query_history_k_data_plus(
        ticker, "date,close", start_date=start, end_date=end,
        frequency="d", adjustflag="3"
    )
    if rs.error_code != "0":
        raise RuntimeError(f"Baostock: {rs.error_msg}")
    rows = []
    while rs.next():
        rows.append(rs.get_row_data())
    if not rows:
        raise RuntimeError("Baostock returned no data")
    return clean(pd.DataFrame(rows, columns=rs.fields))

def fetch_yf(ticker, start, end):
    import yfinance as yf
    raw = yf.download(
        ticker, start=start, end=end, auto_adjust=True,
        progress=False, threads=False
    )
    if raw is None or raw.empty:
        raise RuntimeError("Yahoo Finance returned no data")
    if isinstance(raw.columns, pd.MultiIndex):
        close = raw["Close"]
        if isinstance(close, pd.DataFrame):
            close = close.iloc[:, 0]
    else:
        close = raw["Close"]
    dates = pd.DatetimeIndex(raw.index)
    if dates.tz is not None:
        dates = dates.tz_localize(None)
    return clean(pd.DataFrame({
        "date": dates, "close": np.asarray(close).reshape(-1)
    }))

def fetch_etf(ticker, start, end, previous=None):
    """Use independent Sina / Yahoo sources; never hit rate-limited Eastmoney push2.

    Accept only complete trading-price history and prices agreeing with the
    last successfully stored Eastmoney snapshot on the overlapping date.
    Do not silently mix an ETF's net asset value with market close prices.
    """
    import akshare as ak

    attempts = []
    min_history = max(1500, int((previous or {}).get("history_count", 0) * 0.90))
    check_day = (previous or {}).get("asof")
    check_close = (previous or {}).get("close")

    def validate(df, source):
        df = clean(df)
        if len(df) < min_history:
            raise RuntimeError(f"short history: {len(df)} rows; need >= {min_history}")
        if check_day and check_close:
            overlap = df.loc[df.date.eq(pd.Timestamp(check_day)), "close"]
            if overlap.empty:
                raise RuntimeError(f"missing prior comparison date {check_day}")
            diff = abs(float(overlap.iloc[-1]) / float(check_close) - 1)
            if diff > 0.008:
                raise RuntimeError(
                    f"historical price differs from prior adjusted close "
                    f"on {check_day} by {diff:.2%}; reject mixed adjustment basis"
                )
            if df.date.iloc[-1] < pd.Timestamp(check_day):
                raise RuntimeError("new source is older than stored snapshot")
        df.attrs["price_source"] = source
        return df

    # Sina ETF daily closes do not call the Eastmoney push2 endpoint.
    try:
        sina = ak.fund_etf_hist_sina(symbol="sh" + ticker)
        if sina is None or sina.empty or not {"date", "close"}.issubset(sina.columns):
            raise RuntimeError("Sina returned empty/unexpected columns")
        return validate(sina[["date", "close"]], "新浪财经ETF日线")
    except Exception as exc:
        attempts.append(f"Sina: {exc}")
        print(f"  ETF Sina unavailable: {exc}")

    # Independent second source, still no Eastmoney API calls.
    try:
        yahoo = fetch_yf(ticker + ".SS", start, (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d"))
        return validate(yahoo, "Yahoo Finance ETF复权")
    except Exception as exc:
        attempts.append(f"Yahoo: {exc}")
        print(f"  ETF Yahoo unavailable: {exc}")

    raise RuntimeError("All independent ETF sources failed: " + " | ".join(attempts))

def year_bucket(p):
    for bound, hi, label in [
        (95, 101, "≥95"), (90, 95, "≥90"),
        (85, 90, "≥85"), (80, 85, "≥80")
    ]:
        if p >= bound:
            return bound, hi, label
    return 0, 80, "<80"

def ma60_bucket(p):
    for bound, hi, label in [
        (95, 101, "≥95"), (90, 95, "90–95"),
        (80, 90, "80–90"), (50, 80, "50–80")
    ]:
        if p >= bound:
            return bound, hi, label
    return 0, 50, "<50"

def dca(name, p):
    if name == "QQQ":
        return ("超常危机·待定" if p < 5 else
                "日定投" if p < 10 else
                "周定投" if p < 20 else
                "双周定投" if p < 25 else
                "月定投" if p < 50 else "未触发")
    if name == "沪深300":
        return ("罕见低位·待定" if p < 5 else
                "周定投" if p < 10 else
                "双周定投" if p < 15 else
                "月定投" if p < 20 else "未触发")
    if name == "创业板指":
        return ("每周双份" if p < 1 else
                "周定投" if p < 3 else
                "双周定投" if p < 5 else
                "月定投" if p < 15 else "未触发")
    return "未设定"

def number(value):
    if value is None or not np.isfinite(value):
        return None
    return round(float(value), 4)

def calculate(name, ticker, df):
    if len(df) < 250:
        raise ValueError(f"{name}: fewer than 250 prices")
    df = df.copy()
    for window in (20, 60, 250):
        ma = df.close.rolling(window, min_periods=window).mean()
        deviation = (df.close / ma - 1) * 100
        df[f"dev{window}"] = deviation
        # Full-sample ranks, retained for comparability with the prior Colab version.
        df[f"pct{window}"] = deviation.rank(pct=True) * 100
    for horizon in HORIZONS:
        df[f"fwd{horizon}"] = (df.close.shift(-horizon) / df.close - 1) * 100
    eligible = df.dropna(subset=["pct20", "pct60", "pct250"])
    if eligible.empty:
        raise ValueError("No complete MA observations")
    latest = eligible.iloc[-1]
    ylo, yhi, ylabel = year_bucket(latest.pct250)
    slo, shi, slabel = ma60_bucket(latest.pct60)
    # Same MA250 and MA60 percentile bands, all days (not independent events).
    matched = df[
        df.pct250.ge(ylo) & df.pct250.lt(yhi)
        & df.pct60.ge(slo) & df.pct60.lt(shi)
    ]
    returns = {}
    counts = {}
    for h in HORIZONS:
        valid = matched[f"fwd{h}"].dropna()
        returns[str(h)] = number(valid.median()) if len(valid) else None
        counts[str(h)] = int(len(valid))
    return {
        "name": name, "ticker": ticker,
        "asof": latest.date.strftime("%Y-%m-%d"),
        "close": number(latest.close),
        "deviations": {str(n): number(latest[f"dev{n}"]) for n in (20, 60, 250)},
        "percentiles": {str(n): number(latest[f"pct{n}"]) for n in (20, 60, 250)},
        "year_threshold": ylabel, "ma60_band": slabel,
        "dca": dca(name, float(latest.pct250)),
        "medians": returns, "counts": counts,
        "history_start": df.date.iloc[0].strftime("%Y-%m-%d"),
        "history_count": len(df)
    }

def main():
    import baostock as bs
    old = {}
    if OUT.exists():
        try:
            old = {r["name"]: r for r in json.loads(OUT.read_text("utf-8")).get("rows", [])}
        except Exception:
            pass
    now = datetime.now(timezone.utc)
    beijing = now.astimezone(ZoneInfo("Asia/Shanghai"))
    bs_login = bs.login()
    bs_ok = bs_login.error_code == "0"
    errors = []
    rows = []
    updated = []
    try:
        for name, ticker, source, start in CONFIG:
            print(f"Fetching {name}...")
            last_error = None
            for attempt in range(3):
                try:
                    if source == "baostock":
                        if not bs_ok:
                            raise RuntimeError(f"Baostock login: {bs_login.error_msg}")
                        df = fetch_bs(bs, ticker, start, now.strftime("%Y-%m-%d"))
                    elif source == "yfinance":
                        df = fetch_yf(ticker, start, (now + timedelta(days=1)).strftime("%Y-%m-%d"))
                    else:
                        df = fetch_etf(ticker, start, now.strftime("%Y-%m-%d"), old.get(name))
                    result = calculate(name, ticker, df)
                    result["price_source"] = df.attrs.get("price_source", source)
                    rows.append(result)
                    updated.append(name)
                    last_error = None
                    print(f"  OK: {result['asof']}")
                    break
                except Exception as exc:
                    last_error = str(exc)
                    print(f"  Attempt {attempt+1} failed: {last_error}")
                    if attempt < 2:
                        time.sleep(3 * (attempt+1))
            if last_error:
                errors.append({"name": name, "message": last_error})
                if name in old:
                    rows.append(old[name])
                    print("  Using last successful snapshot")
    finally:
        if bs_ok:
            bs.logout()
    if not rows:
        raise RuntimeError("All sources failed, retaining the existing data.json")
    rows.sort(key=lambda r: (r["percentiles"]["250"] or -1, r["percentiles"]["60"] or -1), reverse=True)
    payload = {
        "generated_at_utc": now.isoformat(timespec="seconds"),
        "generated_at_beijing": beijing.isoformat(timespec="seconds"),
        "updated": updated,
        "errors": errors,
        "rows": rows,
        "method": "Full-sample percentile ranks. Same MA250 + MA60 percentile bands; overlapping daily observations. Not lookahead-free backtest.",
    }
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", "utf-8")
    print(f"Saved {OUT} with {len(rows)} rows; {len(errors)} errors")
    if errors:
        print("Source errors:", errors)
        # Keep the last good rows displayed but flag failures in the JSON.

if __name__ == "__main__":
    main()
