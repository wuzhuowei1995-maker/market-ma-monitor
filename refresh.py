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

def fetch_tencent_etf_tail(ticker, days=40):
    """Get recent, exchange-traded adjusted ETF closes from Tencent (not Eastmoney)."""
    import requests
    symbol = "sh" + ticker
    response = requests.get(
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
        params={"param": f"{symbol},day,,,{days},qfq"},
        timeout=(5, 15),
        headers={"User-Agent": "Mozilla/5.0"},
    )
    response.raise_for_status()
    payload = response.json()
    node = payload.get("data", {}).get(symbol, {})
    # Do NOT silently treat an unadjusted day series as QFQ:
    # overlay only if it matches known overlapping closes below.
    klines = node.get("qfqday") or node.get("day") or []
    if not klines:
        raise RuntimeError("Tencent K-line contains no rows")
    result = pd.DataFrame(
        [{"date": row[0], "close": row[2]} for row in klines if len(row) >= 3]
    )
    result = clean(result)
    if len(result) < 5:
        raise RuntimeError(f"Tencent returned too few rows: {len(result)}")
    return result


def fetch_etf(ticker, start, end, previous=None):
    """Independent ETF feeds: Sina history, Tencent recent close, Yahoo full fallback.

    No Eastmoney push2 requests. Historical depth and overlapping market prices
    are checked before adopting a replacement to avoid silent basis changes.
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

    def add_tencent_tail(base):
        """Overlay only *new* dates, after validating several common daily closes."""
        try:
            tail = fetch_tencent_etf_tail(ticker)
            common = base.merge(
                tail, on="date", suffixes=("_base", "_tencent")
            ).tail(10)
            if len(common) < 3:
                raise RuntimeError("not enough overlapping dates to verify Tencent prices")
            deviations = (common.close_tencent / common.close_base - 1).abs()
            if deviations.max() > 0.008:
                raise RuntimeError(
                    f"recent prices do not agree (max difference {deviations.max():.2%})"
                )
            newer = tail[tail.date > base.date.max()]
            if len(newer):
                print(
                    f"  Tencent K-line extends ETF: "
                    f"{base.date.iloc[-1].date()} -> {newer.date.iloc[-1].date()}"
                )
                base = clean(pd.concat([base, newer], ignore_index=True))
                return base, True
        except Exception as exc:
            print(f"  ETF Tencent tail not applied: {exc}")
        return base, False

    candidates = []
    try:
        sina = ak.fund_etf_hist_sina(symbol="sh" + ticker)
        if sina is None or sina.empty or not {"date", "close"}.issubset(sina.columns):
            raise RuntimeError("Sina returned empty/unexpected columns")
        base = validate(sina[["date", "close"]], "新浪财经ETF日线")
        base, extended = add_tencent_tail(base)
        base = validate(
            base, "新浪财经ETF日线 + 腾讯财经最新K线" if extended else "新浪财经ETF日线"
        )
        candidates.append(base)
    except Exception as exc:
        attempts.append(f"Sina: {exc}")
        print(f"  ETF Sina unavailable: {exc}")

    # If Sina is stale, try Yahoo's adjusted entire history as well.
    # Choose only a FULL history with equal or later latest close date.
    try:
        yahoo = fetch_yf(
            ticker + ".SS", start,
            (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
        )
        yahoo = validate(yahoo, "Yahoo Finance ETF复权")
        candidates.append(yahoo)
    except Exception as exc:
        attempts.append(f"Yahoo: {exc}")
        print(f"  ETF Yahoo unavailable: {exc}")

    if not candidates:
        raise RuntimeError("All independent ETF sources failed: " + " | ".join(attempts))

    # Prefer newest as-of; prefer Sina/Tencent if both have the same date.
    candidates.sort(key=lambda df: df.date.iloc[-1], reverse=True)
    chosen = candidates[0]
    print(
        f"  ETF chosen: {chosen.attrs.get('price_source')}; "
        f"{chosen.date.iloc[-1].date()}, {len(chosen)} days"
    )
    return chosen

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
