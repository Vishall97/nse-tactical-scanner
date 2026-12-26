#!/usr/bin/env python3
"""
NSE All-Stock Tactical Value & Sector Rotation Scanner — Weekend Edition v3
Implements the audited 9-Book Quantitative Engine + Z-Score Weekly RRG + Dual-Track Funnel.
"""

import io
import json
import math
import os
import random
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import xml.etree.ElementTree as ET
import numpy as np
import pandas as pd
import requests
import yfinance as yf

IST = timezone(timedelta(hours=5, minutes=30))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}

# Macro WACC Baseline (India 10Y G-Sec & Equity Risk Premium)
DEFAULT_RF = 0.0725   # 7.25% India 10Y G-Sec yield anchor
DEFAULT_ERP = 0.0600  # 6.00% India Equity Risk Premium
EFFECTIVE_TAX_DEFAULT = 0.2517
FRICTION_PCT = 0.30   # ~0.30% round-trip delivery friction (STT, stamp, exchange, GST)
STCG_RATE = 0.208     # 20% STCG + 4% health & education cess

# 12 Verified Nifty Sectoral Indices on Yahoo Finance
SECTOR_INDICES = {
    "Pharma & Healthcare": "^CNXPHARMA",
    "IT & Technology": "^CNXIT",
    "Auto & Mobility": "^CNXAUTO",
    "Metals & Mining": "^CNXMETAL",
    "Energy & Power": "^CNXENERGY",
    "Realty": "^CNXREALTY",
    "FMCG": "^CNXFMCG",
    "Private Banking": "^NSEBANK",
    "PSU Bank": "^CNXPSUBANK",
    "Financial Services": "NIFTY_FIN_SERVICE.NS",
    "Infra & Capital Goods": "^CNXINFRA",
    "Consumption": "^CNXCONSUM",
}

PSU_BANK_SYMBOLS = {
    "SBIN", "BANKBARODA", "PNB", "CANBK", "UNIONBANK", "INDIANB",
    "IOB", "UCOBANK", "MAHABANK", "CENTRALBK", "BANKINDIA", "PSB", "J&KBANK"
}

CYCLICAL_SECTORS = {
    "Metals & Mining", "Energy & Power", "Auto & Mobility", "Realty", "Infra & Capital Goods"
}

FINANCIAL_SECTORS = {"Private Banking", "PSU Bank", "Financial Services"}

# Ordered word-boundary regex rules (prevents "edible oil" -> Energy or "automation" -> Auto)
SECTOR_REGEX_RULES = [
    (r"\bpsu bank\b|\bpublic sector bank\b", "PSU Bank"),
    (r"\bpharma|\bhealthcare\b|\bhospital|\bdiagnostic|\bbiotech|\bdrug", "Pharma & Healthcare"),
    (r"\bedible oil|\bfood\b|\bbeverage|\bpersonal care|\bhousehold|\btobacco|\bfmcg\b|\bconsumer defensive\b|\bagri", "FMCG"),
    (r"\bsoftware\b|\bit enabled|\bit consulting|\binformation technology\b|\bsemiconductor|\bcloud\b", "IT & Technology"),
    (r"\bautomobile|\bauto manufacturers?\b|\bauto component|\bauto ancillar|\btwo wheeler|\bcommercial vehicle|\btractor|\btyre", "Auto & Mobility"),
    (r"\bsteel\b|\baluminium\b|\bcopper\b|\bzinc\b|\biron\b|\bmining\b|\bmetal|\bmineral|\bchemical|\bfertilizer", "Metals & Mining"),
    (r"\bcrude oil\b|\boil & gas\b|\boil exploration|\brefiner|\bpetroleum\b|\bnatural gas\b|\bpower\b|\belectric utilit|\brenewable energy|\bcoal\b", "Energy & Power"),
    (r"\brealty\b|\breal estate\b|\bresidential\b|\bcommercial project", "Realty"),
    (r"\bbanks?\b|\bbanking\b", "Private Banking"),
    (r"\bnbfc\b|\bfinancial|\binsurance\b|\basset management|\bbroking|\bcapital market|\bhousing finance|\bfintech", "Financial Services"),
    (r"\binfrastructure\b|\bconstruction\b|\bengineering\b|\bcapital goods\b|\bindustrial|\bcables\b|\bdefence\b|\baerospace\b|\bcement\b|\blogistics\b|\bshipping\b|\brailway", "Infra & Capital Goods"),
    (r"\bretail\b|\bapparel\b|\btextile|\bjewellery\b|\bhotel|\bhospitality\b|\bconsumer cyclical\b|\bconsumer durables\b|\bmedia\b|\btelecom", "Consumption"),
]

CATALYST_WORDS = [
    "order win", "bagged order", "usfda", "approval", "profit jumps",
    "profit surges", "revenue rises", "expansion", "demerger", "new contract",
    "buyback", "upgrade", "record high", "partnership", "capex", "beats estimates",
    "turnaround", "debt reduction", "pli"
]

RED_FLAG_WORDS = [
    "sebi", "fraud", "raid", "enforcement directorate", "default", "insolvency",
    "resigns", "auditor", "pledge", "penalty", "scam", "money laundering",
    "ban", "probe", "investigation", "whistleblower", "bankruptcy", "nclt", "show cause"
]


def safe_float(val, default=None):
    try:
        if val is None:
            return default
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except Exception:
        return default


def clamp(val, lo, hi):
    return max(lo, min(hi, val))


def load_previous_ranks(path="data/rankings.json"):
    """Load previous week's symbol -> rank mapping so Week-over-Week movers work automatically."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            prev = json.load(f)
        return {
            str(s.get("symbol")): int(s.get("rank"))
            for s in prev.get("stocks", [])
            if s.get("symbol") and s.get("rank")
        }
    except Exception:
        return {}


def map_sector_bucket(symbol, nse_ind="", yf_sector="", yf_industry=""):
    """Word-boundary sector mapper with explicit PSU Bank vs Private Banking separation."""
    if symbol.upper() in PSU_BANK_SYMBOLS:
        return "PSU Bank"
    combined = f"{nse_ind} | {yf_industry} | {yf_sector}".lower()
    for pattern, bucket in SECTOR_REGEX_RULES:
        if re.search(pattern, combined):
            return bucket
    return "Infra & Capital Goods" if "technology" not in combined else "IT & Technology"


def fetch_nse_universe():
    """Fetch ALL active EQ stocks from NSE official CSV + Nifty Total Market industry tags."""
    industry_lookup = {}
    try:
        r_tm = requests.get(
            "https://nsearchives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv",
            headers=HEADERS,
            timeout=25,
        )
        if r_tm.ok:
            df_tm = pd.read_csv(io.BytesIO(r_tm.content))
            df_tm.columns = [c.strip() for c in df_tm.columns]
            for _, row in df_tm.iterrows():
                sym = str(row.get("Symbol", "")).strip()
                ind = str(row.get("Industry", "")).strip()
                if sym:
                    industry_lookup[sym] = ind
    except Exception as e:
        print(f"Warning: Total Market CSV skipped ({e})")

    try:
        r_eq = requests.get(
            "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
            headers=HEADERS,
            timeout=30,
        )
        r_eq.raise_for_status()
        df = pd.read_csv(io.BytesIO(r_eq.content))
        df.columns = [c.strip() for c in df.columns]
        df = df[df["SERIES"].astype(str).str.strip() == "EQ"]
        stocks = []
        for _, row in df.iterrows():
            sym = str(row["SYMBOL"]).strip()
            name = str(row.get("NAME OF COMPANY", sym)).strip()
            if sym and sym.replace("&", "").replace("-", "").isalnum():
                stocks.append({
                    "symbol": sym,
                    "ticker": f"{sym}.NS",
                    "name": name,
                    "nse_industry": industry_lookup.get(sym, ""),
                })
        print(f"Loaded {len(stocks)} active NSE EQ stocks.")
        return stocks
    except Exception as e:
        print(f"Fallback to Nifty Total Market due to EQUITY_L error: {e}")
        return [
            {"symbol": sym, "ticker": f"{sym}.NS", "name": sym, "nse_industry": ind}
            for sym, ind in industry_lookup.items()
        ]


def compute_cycle_and_sector_rrg():
    """
    1. Computes Howard Marks Market-Cycle Pendulum (1.0 - 10.0) from Nifty 50 200-DMA extension & P/E.
    2. Computes Z-Score Normalized Weekly RRG (JdK-style) across all 12 Nifty Sector Indices.
    """
    bench_df = yf.download("^NSEI", period="2y", interval="1d", auto_adjust=True, progress=False)
    if bench_df.empty:
        raise RuntimeError("Failed to fetch Nifty 50 benchmark (^NSEI)")

    bench_close = bench_df["Close"].squeeze().dropna()
    bench_weekly = bench_close.resample("W-FRI").last().dropna()

    bench_ret_1w = float((bench_close.iloc[-1] / bench_close.iloc[-min(6, len(bench_close))] - 1) * 100)
    bench_ret_1m = float((bench_close.iloc[-1] / bench_close.iloc[-min(21, len(bench_close))] - 1) * 100)
    bench_ret_3m = float((bench_close.iloc[-1] / bench_close.iloc[-min(63, len(bench_close))] - 1) * 100)

    sma200 = float(bench_close.tail(200).mean())
    vs_200dma_pct = round(float((bench_close.iloc[-1] / sma200 - 1) * 100), 2)

    # Approximate Nifty P/E via NIFTYBEES.NS or fallback to verified NSE baseline (20.59)
    nifty_pe = 20.59
    nifty_pb = 3.10
    try:
        nb_info = yf.Ticker("NIFTYBEES.NS").info or {}
        if safe_float(nb_info.get("trailingPE")):
            nifty_pe = round(float(nb_info["trailingPE"]), 2)
    except Exception:
        pass

    # Howard Marks Cycle Pendulum (1 = Extreme Fear, 5 = Balanced, 10 = Euphoria)
    pe_component = clamp((nifty_pe - 17.5) / (27.5 - 17.5) * 10.0, 1.0, 10.0)
    dma_component = clamp((vs_200dma_pct + 12.0) / 28.0 * 10.0, 1.0, 10.0)
    pendulum = round(0.60 * pe_component + 0.40 * dma_component, 1)

    if pendulum >= 8.0:
        regime = "Euphoria / Caution (Tighten Caps)"
        max_cap_pct = 10.0
    elif pendulum >= 7.0:
        regime = "Late-Bull Optimism"
        max_cap_pct = 12.0
    elif pendulum <= 3.2:
        regime = "Fear / High Opportunity"
        max_cap_pct = 15.0
    else:
        regime = "Balanced / Mid-Cycle"
        max_cap_pct = 15.0

    cycle_info = {
        "pendulum_score": pendulum,
        "regime_label": regime,
        "nifty_pe": nifty_pe,
        "nifty_pb": nifty_pb,
        "nifty_vs_200dma_pct": vs_200dma_pct,
        "rf_10y_gsec_pct": round(DEFAULT_RF * 100, 2),
        "erp_pct": round(DEFAULT_ERP * 100, 2),
        "max_single_stock_pct": max_cap_pct,
    }

    sectors_out = {}
    tickers = list(SECTOR_INDICES.values())
    sec_data = yf.download(
        tickers, period="2y", interval="1d", group_by="ticker", auto_adjust=True, progress=False
    )

    for sec_name, ticker in SECTOR_INDICES.items():
        try:
            s_df = (
                sec_data[ticker]
                if isinstance(sec_data.columns, pd.MultiIndex) and ticker in sec_data.columns.get_level_values(0)
                else None
            )
            if s_df is None or s_df.empty:
                continue
            s_close = s_df["Close"].squeeze().dropna()
            if len(s_close) < 80:
                continue

            s_weekly = s_close.resample("W-FRI").last().dropna()
            aligned = pd.concat([s_weekly.rename("sec"), bench_weekly.rename("bench")], axis=1).dropna()
            if len(aligned) < 24:
                continue

            # Z-Score Normalized Weekly RRG
            rs = 100.0 * aligned["sec"] / aligned["bench"]
            rs_ema = rs.ewm(span=3, adjust=False).mean()
            mu_10 = rs_ema.rolling(10).mean()
            sd_10 = rs_ema.rolling(10).std().replace(0, np.nan)
            z_ratio_series = ((rs_ema - mu_10) / sd_10).dropna()
            if len(z_ratio_series) < 12:
                continue

            rs_ratio_series = 100.0 + z_ratio_series
            roc_4w = rs_ratio_series.diff(4)
            mu_m = roc_4w.rolling(10).mean()
            sd_m = roc_4w.rolling(10).std().replace(0, np.nan)
            z_mom_series = ((roc_4w - mu_m) / sd_m).dropna()
            if z_mom_series.empty:
                continue

            z_r = clamp(float(z_ratio_series.iloc[-1]), -3.0, 3.0)
            z_m = clamp(float(z_mom_series.iloc[-1]), -3.0, 3.0)
            curr_ratio = round(100.0 + z_r, 2)
            curr_mom = round(100.0 + z_m, 2)

            ret_1m = float((s_close.iloc[-1] / s_close.iloc[-min(21, len(s_close))] - 1) * 100)
            ret_3m = float((s_close.iloc[-1] / s_close.iloc[-min(63, len(s_close))] - 1) * 100)

            if curr_ratio >= 100.0 and curr_mom >= 100.0:
                quad = "Leading"
            elif curr_ratio < 100.0 and curr_mom >= 100.0:
                quad = "Improving"
            elif curr_ratio >= 100.0 and curr_mom < 100.0:
                quad = "Weakening"
            else:
                quad = "Lagging"

            sectors_out[sec_name] = {
                "name": sec_name,
                "ticker": ticker,
                "rs_ratio": curr_ratio,
                "rs_momentum": curr_mom,
                "z_ratio": round(z_r, 2),
                "z_momentum": round(z_m, 2),
                "quadrant": quad,
                "ret_1m": round(ret_1m, 2),
                "ret_3m": round(ret_3m, 2),
                "rel_3m": round(ret_3m - bench_ret_3m, 2),
            }
        except Exception:
            continue

    return cycle_info, sectors_out, {"ret_1w": round(bench_ret_1w, 2), "ret_1m": round(bench_ret_1m, 2), "ret_3m": round(bench_ret_3m, 2)}


def stage1_dual_track_screen(universe, bench_rets):
    """
    Scans all ~2,250 NSE stocks for liquidity (CMP >= ₹20, 20D Avg Turnover >= ₹1 Cr) and splits into:
      - Track A (Top 160 Momentum Leaders)
      - Track B (Top 90 Value Turnarounds: pulled back -15% to -45% from 6M high, reclaiming 20-DMA with volume/1M inflection)
    """
    chunk_size = 150
    candidates = []
    meta_by_ticker = {s["ticker"]: s for s in universe}
    tickers = [s["ticker"] for s in universe]

    for i in range(0, len(tickers), chunk_size):
        batch = tickers[i : i + chunk_size]
        try:
            df = yf.download(
                batch, period="6mo", interval="1d", group_by="ticker",
                auto_adjust=True, threads=True, progress=False
            )
            if df.empty:
                continue
            for t in batch:
                try:
                    sub = (
                        df[t]
                        if isinstance(df.columns, pd.MultiIndex) and t in df.columns.get_level_values(0)
                        else None
                    )
                    if sub is None or sub.empty:
                        continue
                    sub = sub.dropna(subset=["Close", "Volume"])
                    if len(sub) < 60:
                        continue

                    close = sub["Close"].squeeze()
                    high = sub["High"].squeeze() if "High" in sub else close
                    low = sub["Low"].squeeze() if "Low" in sub else close
                    vol = sub["Volume"].squeeze()

                    cmp_price = float(close.iloc[-1])
                    if cmp_price < 20.0:
                        continue

                    avg_turnover = float((close.tail(20) * vol.tail(20)).mean())
                    if avg_turnover < 1e7:  # ₹1 Crore minimum daily liquidity
                        continue

                    ret_1w = float((cmp_price / float(close.iloc[-min(6, len(close))]) - 1) * 100)
                    ret_1m = float((cmp_price / float(close.iloc[-min(21, len(close))]) - 1) * 100)
                    ret_3m = float((cmp_price / float(close.iloc[-min(63, len(close))]) - 1) * 100)
                    sma20 = float(close.tail(20).mean())
                    sma50 = float(close.tail(50).mean())
                    high_6m = float(close.max())
                    drawdown_6m = float((cmp_price / high_6m - 1) * 100)
                    ann_vol = float(close.pct_change().dropna().std() * math.sqrt(252) * 100)

                    # ATR-14 volatility stop
                    prev_close = close.shift(1)
                    tr = pd.concat([
                        (high - low).abs(),
                        (high - prev_close).abs(),
                        (low - prev_close).abs(),
                    ], axis=1).max(axis=1)
                    atr14 = float(tr.tail(14).mean())
                    atr_stop_pct = (2.2 * atr14 / cmp_price) * 100.0 if cmp_price > 0 else 10.0
                    stop_pct = round(clamp(atr_stop_pct, 7.5, 17.5), 1)

                    vol_ratio = float(vol.tail(5).mean() / max(1.0, vol.tail(20).mean()))
                    rs_3m = ret_3m - bench_rets["ret_3m"]
                    rs_1m = ret_1m - bench_rets["ret_1m"]

                    mom_rank_score = (0.65 * rs_3m) + (0.35 * rs_1m) + (7.0 if cmp_price > sma50 else -5.0)
                    turnaround_score = (0.60 * rs_1m) + (0.40 * ret_1w) + (4.0 * clamp(vol_ratio - 1.0, -0.5, 1.5))

                    candidates.append({
                        **meta_by_ticker[t],
                        "cmp": round(cmp_price, 2),
                        "avg_turnover_cr": round(avg_turnover / 1e7, 2),
                        "ret_1w": round(ret_1w, 2),
                        "ret_1m": round(ret_1m, 2),
                        "ret_3m": round(ret_3m, 2),
                        "rs_3m": round(rs_3m, 2),
                        "rs_1m": round(rs_1m, 2),
                        "sma20": round(sma20, 2),
                        "sma50": round(sma50, 2),
                        "above_20dma": cmp_price >= sma20,
                        "above_50dma": cmp_price >= sma50,
                        "atr14": round(atr14, 2),
                        "stop_pct": stop_pct,
                        "stop_price": round(cmp_price * (1.0 - stop_pct / 100.0), 2),
                        "drawdown_6m": round(drawdown_6m, 2),
                        "ann_vol": round(ann_vol, 1),
                        "vol_ratio": round(vol_ratio, 2),
                        "mom_rank_score": mom_rank_score,
                        "turnaround_score": turnaround_score,
                    })
                except Exception:
                    continue
        except Exception as e:
            print(f"Stage 1 batch {i} warning: {e}")
        time.sleep(0.4)

    # Track A: Top 160 Momentum Leaders
    track_a = sorted(candidates, key=lambda x: x["mom_rank_score"], reverse=True)[:160]
    for c in track_a:
        c["track"] = "Track A: Momentum Leader"
    seen = {c["symbol"] for c in track_a}

    # Track B: Top 90 Contrarian Value Turnarounds (-45% to -14% off 6M high, reclaiming 20-DMA)
    turnaround_pool = [
        c for c in candidates
        if c["symbol"] not in seen
        and -45.0 <= c["drawdown_6m"] <= -14.0
        and (c["above_20dma"] or c["rs_1m"] > 1.5)
    ]
    track_b = sorted(turnaround_pool, key=lambda x: x["turnaround_score"], reverse=True)[:90]
    for c in track_b:
        c["track"] = "Track B: Value Turnaround"

    shortlist = track_a + track_b
    print(f"Stage 1 passed {len(candidates)} liquid stocks -> Track A: {len(track_a)}, Track B: {len(track_b)}")
    return len(candidates), len(track_a), len(track_b), shortlist


def get_stmt_series(df, keys):
    """Return clean chronological (most-recent-first) numeric values for matching statement row."""
    if df is None or df.empty:
        return []
    for k in keys:
        if k in df.index:
            row = df.loc[k].dropna()
            vals = [safe_float(v) for v in row.values]
            vals = [v for v in vals if v is not None]
            if vals:
                return vals
    return []


def fetch_stock_fundamentals(item):
    """Fetch 4-year statements + compute full 9-Book forensics, ROIC-WACC, Graham, PEGY & 2-Stage DCF."""
    time.sleep(random.uniform(0.15, 0.35))
    try:
        tk = yf.Ticker(item["ticker"])
        info = tk.info or {}
        inc = None
        bs = None
        cf = None
        try:
            inc = tk.income_stmt
            bs = tk.balance_sheet
            cf = tk.cashflow
        except Exception:
            pass

        sector_bucket = map_sector_bucket(
            item["symbol"], item.get("nse_industry", ""), info.get("sector", ""), info.get("industry", "")
        )
        is_fin = sector_bucket in FINANCIAL_SECTORS
        is_cyc = sector_bucket in CYCLICAL_SECTORS

        shares = safe_float(info.get("sharesOutstanding"))
        mcap = safe_float(info.get("marketCap"))
        if not mcap and shares:
            mcap = shares * item["cmp"]
        mcap_cr = round(mcap / 1e7, 0) if mcap else None

        if mcap_cr is None:
            cap_bucket = "Small Cap"
        elif mcap_cr >= 20000:
            cap_bucket = "Large Cap"
        elif mcap_cr >= 5000:
            cap_bucket = "Mid Cap"
        else:
            cap_bucket = "Small Cap"

        pe = safe_float(info.get("trailingPE"))
        eps = safe_float(info.get("trailingEps"))
        bvps = safe_float(info.get("bookValue"))
        pb = safe_float(info.get("priceToBook"))
        ev_ebitda = safe_float(info.get("enterpriseToEbitda"))
        div_yield_raw = safe_float(info.get("dividendYield"), 0.0) or 0.0
        # Yahoo sometimes returns 0.012 or 1.2 depending on endpoint version
        div_yield_pct = round(div_yield_raw * 100.0 if div_yield_raw < 0.25 else div_yield_raw, 2)
        beta = clamp(safe_float(info.get("beta"), 1.0) or 1.0, 0.65, 1.80)

        roe_raw = safe_float(info.get("returnOnEquity"))
        roe_pct = round(roe_raw * 100.0, 1) if roe_raw is not None else None
        op_margin_raw = safe_float(info.get("operatingMargins"))
        op_margin_pct = round(op_margin_raw * 100.0, 1) if op_margin_raw is not None else None
        rev_growth_raw = safe_float(info.get("revenueGrowth"))
        rev_growth_pct = round(rev_growth_raw * 100.0, 1) if rev_growth_raw is not None else None
        earn_growth_raw = safe_float(info.get("earningsQuarterlyGrowth")) or safe_float(info.get("earningsGrowth"))
        earn_growth_pct = round(earn_growth_raw * 100.0, 1) if earn_growth_raw is not None else None

        # Multi-year statement series (most recent first)
        ni_series = get_stmt_series(inc, ["Net Income", "Net Income Common Stockholders"])
        rev_series = get_stmt_series(inc, ["Total Revenue", "Operating Revenue"])
        ebit_series = get_stmt_series(inc, ["EBIT", "Operating Income"])
        int_series = get_stmt_series(inc, ["Interest Expense", "Interest Expense Non Operating"])
        tax_series = get_stmt_series(inc, ["Tax Provision", "Income Tax Expense"])
        pretax_series = get_stmt_series(inc, ["Pretax Income"])

        assets_series = get_stmt_series(bs, ["Total Assets"])
        eq_series = get_stmt_series(bs, ["Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"])
        debt_series = get_stmt_series(bs, ["Total Debt", "Long Term Debt"])
        cash_series = get_stmt_series(bs, ["Cash And Cash Equivalents", "Cash Cash Equivalents And Short Term Investments"])
        ca_series = get_stmt_series(bs, ["Current Assets"])
        cl_series = get_stmt_series(bs, ["Current Liabilities"])
        recv_series = get_stmt_series(bs, ["Accounts Receivable", "Receivables"])

        ocf_series = get_stmt_series(cf, ["Operating Cash Flow", "Total Cash From Operating Activities"])
        capex_series = get_stmt_series(cf, ["Capital Expenditure", "Purchase Of PPE"])

        net_inc = ni_series[0] if ni_series else safe_float(info.get("netIncomeToCommon"))
        ocf = ocf_series[0] if ocf_series else safe_float(info.get("operatingCashflow"))
        book_eq = eq_series[0] if eq_series else (bvps * shares if bvps and shares else None)
        tot_debt = debt_series[0] if debt_series else safe_float(info.get("totalDebt"), 0.0)
        cash_val = cash_series[0] if cash_series else safe_float(info.get("totalCash"), 0.0)
        tot_assets = assets_series[0] if assets_series else None

        # Fix P/E if missing from info but Net Income > 0
        if (pe is None or pe <= 0) and mcap and net_inc and net_inc > 0:
            pe = mcap / net_inc
        if net_inc is not None and net_inc <= 0:
            pe = None  # Explicit loss-maker guard

        # Solvency & Debt/Equity (Bug Fix 2: negative equity stays flagged, never rewarded)
        if book_eq is not None and book_eq <= 0:
            d2e = -1.0
        elif book_eq and tot_debt is not None:
            d2e = round(tot_debt / book_eq, 2)
        else:
            d2e_raw = safe_float(info.get("debtToEquity"))
            d2e = round(d2e_raw / 100.0, 2) if d2e_raw is not None else None

        # Current Ratio & Interest Coverage (Graham & Security Analysis)
        current_ratio = (
            round(ca_series[0] / cl_series[0], 2)
            if ca_series and cl_series and cl_series[0] > 0
            else safe_float(info.get("currentRatio"))
        )
        if current_ratio is not None:
            current_ratio = round(current_ratio, 2)

        ebit = ebit_series[0] if ebit_series else None
        int_exp = abs(int_series[0]) if int_series and int_series[0] is not None else None
        interest_cov = round(ebit / int_exp, 1) if (ebit is not None and int_exp and int_exp > 0) else None

        # 4-Year Positive Earnings Streak & Cyclical Normalized P/E
        pos_eps_years = sum(1 for x in ni_series[:4] if x > 0) if ni_series else (1 if (net_inc and net_inc > 0) else 0)
        norm_cyclical_pe = None
        if is_cyc and len(ni_series) >= 3 and mcap:
            avg_ni = float(np.mean(ni_series[:4]))
            if avg_ni > 0:
                norm_cyclical_pe = round(mcap / avg_ni, 1)

        # Cash Conversion (OCF / Net Income) & Forensic Accruals (Bug Fix 3)
        ocf_ni = None
        if net_inc is not None and net_inc > 0 and ocf is not None:
            ocf_ni = round(ocf / net_inc, 2)

        sloan_accrual_pct = None
        if net_inc is not None and ocf is not None and tot_assets and tot_assets > 0 and not is_fin:
            sloan_accrual_pct = round(((net_inc - ocf) / tot_assets) * 100.0, 1)

        recv_vs_sales_flag = False
        if len(recv_series) >= 2 and len(rev_series) >= 2 and recv_series[1] > 0 and rev_series[1] > 0 and not is_fin:
            recv_g = (recv_series[0] / recv_series[1] - 1.0) * 100.0
            sales_g = (rev_series[0] / rev_series[1] - 1.0) * 100.0
            if recv_g - sales_g > 15.0 and recv_g > 20.0:
                recv_vs_sales_flag = True

        # McKinsey ROIC, CAPM WACC & Economic Spread
        eff_tax = EFFECTIVE_TAX_DEFAULT
        if tax_series and pretax_series and pretax_series[0] > 0:
            eff_tax = clamp(tax_series[0] / pretax_series[0], 0.12, 0.35)

        ke = DEFAULT_RF + beta * DEFAULT_ERP
        debt_val = max(0.0, tot_debt or 0.0)
        eq_mkt = mcap or 1.0
        kd = clamp((int_exp / debt_val) if (int_exp and debt_val > 0) else 0.09, 0.075, 0.14)
        wacc = (eq_mkt / (eq_mkt + debt_val)) * ke + (debt_val / (eq_mkt + debt_val)) * kd * (1.0 - eff_tax)
        wacc_pct = round((ke if is_fin else wacc) * 100.0, 1)

        roic_pct = None
        reinvest_rate_pct = None
        implied_growth_pct = None
        if not is_fin and ebit is not None and book_eq is not None and book_eq > 0:
            nopat = ebit * (1.0 - eff_tax)
            inv_cap = max(
                debt_val + book_eq - max(0.0, cash_val or 0.0),
                0.15 * (tot_assets or (debt_val + book_eq)),
            )
            if inv_cap > 0:
                roic = nopat / inv_cap
                roic_pct = round(roic * 100.0, 1)
                if nopat > 0 and ocf is not None:
                    capex_abs = abs(capex_series[0]) if capex_series else 0.0
                    fcff_est = ocf - capex_abs
                    reinv = clamp(1.0 - (fcff_est / nopat), 0.0, 0.85)
                    reinvest_rate_pct = round(reinv * 100.0, 1)
                    implied_growth_pct = round(roic * reinv * 100.0, 1)
        elif is_fin and roe_pct is not None:
            roic_pct = roe_pct  # For financials, ROE vs Ke represents equity economic spread

        econ_spread_pct = round(roic_pct - wacc_pct, 1) if roic_pct is not None else None

        # Graham Number (strictly positive EPS & BVPS)
        graham_number = None
        if eps and eps > 0 and bvps and bvps > 0:
            graham_number = round(math.sqrt(22.5 * eps * bvps), 2)

        # Peter Lynch Computed PEGY (Bug Fix 1: strictly positive growth & P/E, no elif fall-through)
        blended_growth = None
        g_candidates = [g for g in [earn_growth_pct, rev_growth_pct, implied_growth_pct] if g is not None]
        if g_candidates:
            blended_growth = clamp(float(np.median(g_candidates)), -25.0, 42.0)

        pe_for_val = norm_cyclical_pe if (is_cyc and norm_cyclical_pe) else pe
        pegy = None
        if pe_for_val and pe_for_val > 0 and blended_growth is not None and (blended_growth + div_yield_pct) > 1.0:
            pegy = round(pe_for_val / (blended_growth + div_yield_pct), 2)

        # Damodaran 2-Stage FCFF DCF (Non-Financials) / Justified P/B Excess Return (Financials)
        dcf_iv = None
        if is_fin and bvps and bvps > 0 and roe_pct and roe_pct > 0:
            gn = min(0.055, ke - 0.025)
            roe_dec = clamp(roe_pct / 100.0, 0.04, 0.30)
            just_pb = clamp((roe_dec - gn) / max(0.025, ke - gn), 0.5, 4.5)
            dcf_iv = round(just_pb * bvps, 2)
        elif not is_fin and shares and shares > 0:
            capex_abs = abs(capex_series[0]) if capex_series else 0.0
            fcff_base = None
            if ocf is not None and (ocf - capex_abs) > 0:
                fcff_base = ocf - capex_abs
            elif ebit and ebit > 0:
                fcff_base = ebit * (1.0 - eff_tax) * 0.60

            if fcff_base and fcff_base > 0:
                g1 = clamp((blended_growth or 10.0) / 100.0, 0.04, 0.22)
                gn = min(0.055, wacc - 0.025)
                pv_sum = 0.0
                cf_t = fcff_base
                for yr in range(1, 6):
                    g_yr = g1 - ((g1 - gn) * (yr - 1) / 4.0)
                    cf_t = cf_t * (1.0 + g_yr)
                    pv_sum += cf_t / ((1.0 + wacc) ** yr)
                term_cf = cf_t * (1.0 + gn)
                term_val = term_cf / max(0.025, wacc - gn)
                pv_term = term_val / ((1.0 + wacc) ** 5)
                eq_val = pv_sum + pv_term + max(0.0, cash_val or 0.0) - debt_val
                if eq_val > 0:
                    dcf_iv = round(eq_val / shares, 2)

        mos_pct = round(((dcf_iv - item["cmp"]) / dcf_iv) * 100.0, 1) if (dcf_iv and dcf_iv > 0) else None

        # Damodaran Life-Cycle & Peter Lynch 6-Category Auto-Tagger
        if item["track"].startswith("Track B") and (item["drawdown_6m"] <= -20 or (earn_growth_pct and earn_growth_pct > 25)):
            lynch_cat = "Turnaround"
            lifecycle = "Turnaround / Inflection"
        elif is_cyc:
            lynch_cat = "Cyclical"
            lifecycle = "Mature Cyclical"
        elif pb and 0 < pb < 1.1 and (d2e is None or 0 <= d2e <= 0.5):
            lynch_cat = "Asset Play"
            lifecycle = "Mature Value"
        elif (rev_growth_pct and rev_growth_pct >= 18) or (earn_growth_pct and earn_growth_pct >= 22):
            lynch_cat = "Fast Grower"
            lifecycle = "High Growth" if (mcap_cr and mcap_cr < 35000) else "Mature Growth"
        elif (roe_pct and roe_pct >= 14) and (mcap_cr and mcap_cr >= 20000):
            lynch_cat = "Stalwart"
            lifecycle = "Mature Compounder"
        else:
            lynch_cat = "Slow Grower"
            lifecycle = "Mature"

        return {
            **item,
            "sector_bucket": sector_bucket,
            "industry_detail": item.get("nse_industry") or info.get("industry") or sector_bucket,
            "mcap_cr": mcap_cr,
            "cap_bucket": cap_bucket,
            "lynch_category": lynch_cat,
            "lifecycle_stage": lifecycle,
            "pe": round(pe, 1) if pe and pe > 0 else None,
            "norm_cyclical_pe": norm_cyclical_pe,
            "pb": round(pb, 2) if pb else None,
            "ev_ebitda": round(ev_ebitda, 1) if ev_ebitda and ev_ebitda > 0 else None,
            "pegy": pegy,
            "div_yield_pct": div_yield_pct,
            "graham_number": graham_number,
            "dcf_iv": dcf_iv,
            "mos_pct": mos_pct,
            "roic_pct": roic_pct,
            "wacc_pct": wacc_pct,
            "econ_spread_pct": econ_spread_pct,
            "roe_pct": roe_pct,
            "op_margin_pct": op_margin_pct,
            "d2e": d2e,
            "current_ratio": current_ratio,
            "interest_cov": interest_cov,
            "ocf_ni": ocf_ni,
            "ocf_raw": ocf,
            "net_inc_raw": net_inc,
            "book_eq_raw": book_eq,
            "sloan_accrual_pct": sloan_accrual_pct,
            "recv_vs_sales_flag": recv_vs_sales_flag,
            "pos_eps_years": pos_eps_years,
            "reinvest_rate_pct": reinvest_rate_pct,
            "implied_growth_pct": implied_growth_pct,
            "rev_growth_pct": rev_growth_pct,
            "earn_growth_pct": earn_growth_pct,
            "blended_growth_pct": round(blended_growth, 1) if blended_growth is not None else None,
        }
    except Exception:
        return None


def scan_google_news_rss(company_name, symbol):
    """Fetch recent India stock news via Google News RSS (stdlib XML) & tag catalysts vs governance red flags."""
    q = urllib.parse.quote(f'"{symbol}" OR "{company_name}" NSE stock')
    url = f"https://news.google.com/rss/search?q={q}&hl=en-IN&gl=IN&ceid=IN:en"
    headlines = []
    catalyst_hits = 0
    red_flag_hits = 0
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12)
        if resp.ok:
            root = ET.fromstring(resp.content)
            for item in root.findall(".//item")[:5]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()[:16]
                low = title.lower()
                tag = "neutral"
                if any(w in low for w in RED_FLAG_WORDS):
                    tag = "red_flag"
                    red_flag_hits += 1
                elif any(w in low for w in CATALYST_WORDS):
                    tag = "catalyst"
                    catalyst_hits += 1
                headlines.append({
                    "title": title,
                    "link": link,
                    "published": pub,
                    "tag": tag,
                })
    except Exception:
        pass
    return headlines, catalyst_hits, red_flag_hits


def score_stocks(enriched, sectors_rrg, prev_ranks, run_rss=True):
    """Audited v3 100-Point 9-Book Scoring Engine + Circuit Breakers + Winsorized Target/Timeline."""
    sector_pes = {}
    for s in enriched:
        eff_pe = s["norm_cyclical_pe"] if s.get("norm_cyclical_pe") else s.get("pe")
        if eff_pe and 4.0 < eff_pe < 95.0:
            sector_pes.setdefault(s["sector_bucket"], []).append(eff_pe)
    sector_median_pe = {k: round(float(np.median(v)), 1) for k, v in sector_pes.items() if len(v) >= 2}

    scored = []
    for s in enriched:
        is_fin = s["sector_bucket"] in FINANCIAL_SECTORS
        is_cyc = s["sector_bucket"] in CYCLICAL_SECTORS
        sec_info = sectors_rrg.get(s["sector_bucket"])
        quad = sec_info["quadrant"] if sec_info else "Improving"
        peer_pe = sector_median_pe.get(s["sector_bucket"], 16.0 if is_cyc else (18.0 if is_fin else 28.0))

        vetoes = []

        # 1. Sector Rotation Tailwind (20 pts)
        quad_pts = {"Leading": 20, "Improving": 16, "Weakening": 6, "Lagging": 0}.get(quad, 10)
        if quad == "Lagging":
            vetoes.append("Lagging Sector Headwind")

        # 2. Valuation & Margin of Safety (25 pts — Graham, Damodaran, Lynch)
        val_pts = 0
        eff_pe = s["norm_cyclical_pe"] if (is_cyc and s.get("norm_cyclical_pe")) else s.get("pe")

        # Sub-block 2A: Relative P/E (or Cyclical 4Y Normalized P/E) [0..10 pts]
        if eff_pe and eff_pe > 0:
            ratio = eff_pe / peer_pe
            if ratio <= 0.70:
                val_pts += 10
            elif ratio <= 0.90:
                val_pts += 8
            elif ratio <= 1.10:
                val_pts += 6
            elif ratio <= 1.35:
                val_pts += 3
            if eff_pe > 80:
                vetoes.append(f"Extreme Valuation (P/E {eff_pe}x > 80)")
        else:
            # Loss-making firm gets 0 P/E points (Bug Fix 3)
            if s.get("net_inc_raw") is not None and s["net_inc_raw"] <= 0:
                vetoes.append("Loss-Making (Negative TTM Earnings)")

        # Sub-block 2B: Intrinsic DCF / Justified P/B + Graham Floor [0..9 pts]
        if s["mos_pct"] is not None:
            if s["mos_pct"] >= 20:
                val_pts += 8
            elif s["mos_pct"] >= 8:
                val_pts += 6
            elif s["mos_pct"] >= -5:
                val_pts += 3
        if s["graham_number"] and s["cmp"] <= s["graham_number"] * 1.15:
            val_pts += 2

        # Sub-block 2C: Independent PEGY & EV/EBITDA / P/B check [0..7 pts] (Bug Fix 1: NO elif fall-through!)
        if s["pegy"] is not None and s["pegy"] > 0:
            if s["pegy"] <= 1.0:
                val_pts += 5
            elif s["pegy"] <= 1.5:
                val_pts += 3
            elif s["pegy"] <= 2.0:
                val_pts += 1

        if not is_fin and s["ev_ebitda"] is not None and s["ev_ebitda"] > 0:
            if s["ev_ebitda"] <= 12.0:
                val_pts += 3
            elif s["ev_ebitda"] <= 18.0:
                val_pts += 2
        elif is_fin and s["pb"] is not None and s["pb"] > 0:
            if s["pb"] <= 2.2:
                val_pts += 3
            elif s["pb"] <= 3.5:
                val_pts += 2

        val_pts = min(25, val_pts)

        # 3. Quality, McKinsey Spread & Forensics (25 pts — McKinsey & Security Analysis)
        qual_pts = 0

        # Sub-block 3A: McKinsey Economic Spread (ROIC - WACC) [0..10 pts]
        if s["econ_spread_pct"] is not None:
            if s["econ_spread_pct"] >= 8.0:
                qual_pts += 10
            elif s["econ_spread_pct"] >= 3.0:
                qual_pts += 7
            elif s["econ_spread_pct"] > 0.0:
                qual_pts += 4
        elif s["roe_pct"] is not None and s["roe_pct"] >= 15.0:
            qual_pts += 6

        # Sub-block 3B: Balance Sheet Solvency, D/E, Current Ratio & Interest Coverage [0..8 pts] (Bug Fix 2)
        insolvent = (
            (s.get("book_eq_raw") is not None and s["book_eq_raw"] <= 0)
            or (s["pb"] is not None and s["pb"] <= 0)
            or (s["d2e"] is not None and s["d2e"] < 0)
        )
        if insolvent:
            vetoes.append("Negative Net Worth / Solvency Risk")
        elif is_fin:
            if s["op_margin_pct"] and s["op_margin_pct"] >= 20:
                qual_pts += 6
            elif s["op_margin_pct"] and s["op_margin_pct"] >= 12:
                qual_pts += 4
            if s["pos_eps_years"] >= 3:
                qual_pts += 2
        else:
            if s["d2e"] is not None and 0.0 <= s["d2e"] <= 0.35:
                qual_pts += 4
            elif s["d2e"] is not None and 0.35 < s["d2e"] <= 0.85:
                qual_pts += 3
            elif s["d2e"] is not None and s["d2e"] > 1.5:
                vetoes.append(f"High Leverage (D/E {s['d2e']}x > 1.5x)")

            if s["current_ratio"] and s["current_ratio"] >= 1.5:
                qual_pts += 2
            if s["interest_cov"] is None or s["interest_cov"] >= 4.0:
                qual_pts += 2
            elif s["interest_cov"] < 2.0 and (s["d2e"] and s["d2e"] > 0.5):
                vetoes.append(f"Weak Interest Coverage ({s['interest_cov']}x < 2.0x)")

        # Sub-block 3C: Cash Conversion & Forensic Accruals [0..7 pts] (Bug Fix 3)
        if is_fin:
            qual_pts += 5 if (s["roe_pct"] and s["roe_pct"] >= 14) else 3
        else:
            if s.get("ocf_raw") is not None and s["ocf_raw"] <= 0:
                vetoes.append("Operating Cash Burn (OCF <= 0)")
            elif s["ocf_ni"] is not None:
                if s["ocf_ni"] >= 0.95:
                    qual_pts += 5
                elif s["ocf_ni"] >= 0.75:
                    qual_pts += 3
                elif s["ocf_ni"] < 0.60:
                    vetoes.append(f"Weak Cash Conversion (OCF/NI {s['ocf_ni']}x < 0.6x)")

            if s["pos_eps_years"] >= 4:
                qual_pts += 2

            # Forensic accrual deductions
            if s["sloan_accrual_pct"] is not None and s["sloan_accrual_pct"] > 10.0:
                qual_pts = max(0, qual_pts - 4)
                vetoes.append(f"High Accrual Alert (Sloan {s['sloan_accrual_pct']}% > 10%)")
            if s["recv_vs_sales_flag"]:
                qual_pts = max(0, qual_pts - 3)
                vetoes.append("Receivables Growing >15% Faster Than Sales")

        qual_pts = min(25, qual_pts)

        # 4. 3-6M Catalyst, Growth & Price Inflection (20 pts — Lynch & Marks)
        mom_pts = 0
        if s["earn_growth_pct"] is not None:
            if s["earn_growth_pct"] >= 25:
                mom_pts += 7
            elif s["earn_growth_pct"] >= 12:
                mom_pts += 5
            elif s["earn_growth_pct"] > 0:
                mom_pts += 2
        if s["rev_growth_pct"] is not None:
            if s["rev_growth_pct"] >= 16:
                mom_pts += 5
            elif s["rev_growth_pct"] >= 8:
                mom_pts += 3

        if s["track"].startswith("Track B"):
            # Turnaround inflection scoring
            if s["rs_1m"] >= 3.0:
                mom_pts += 5
            elif s["rs_1m"] > 0:
                mom_pts += 3
            if s.get("above_20dma"):
                mom_pts += 3
        else:
            if s["rs_3m"] >= 10.0:
                mom_pts += 5
            elif s["rs_3m"] >= 2.5:
                mom_pts += 3
            if s["above_50dma"]:
                mom_pts += 3
        mom_pts = min(20, mom_pts)

        # Winsorized 3-6M Expected Return, Post-STCG Net Return & Reward:Risk Asymmetry
        mult_gap_pct = 0.0
        if eff_pe and eff_pe > 0 and peer_pe > eff_pe:
            mult_gap_pct = clamp(((peer_pe / eff_pe) - 1.0) * 100.0 * 0.45, 0.0, 26.0)
        elif eff_pe and eff_pe > peer_pe * 1.4:
            mult_gap_pct = -6.0

        dcf_gap_pct = 0.0
        if s["dcf_iv"] and s["dcf_iv"] > 0:
            dcf_gap_pct = clamp(((s["dcf_iv"] / s["cmp"]) - 1.0) * 100.0 * 0.45, -10.0, 26.0)

        half_yr_growth_pct = clamp((s.get("blended_growth_pct") or 10.0) * 0.50, -6.0, 18.0)
        val_anchor = (0.55 * mult_gap_pct + 0.45 * dcf_gap_pct) if s["dcf_iv"] else mult_gap_pct
        quad_adj = {"Leading": 2.5, "Improving": 2.0, "Weakening": -2.0, "Lagging": -5.0}.get(quad, 0.0)

        est_upside_pct = round(clamp(val_anchor + half_yr_growth_pct + quad_adj, -12.0, 42.0), 1)
        target_price = round(s["cmp"] * (1.0 + est_upside_pct / 100.0), 2)

        # Deduct 0.30% friction first; apply 20.8% STCG ONLY on positive net gain
        after_friction = est_upside_pct - FRICTION_PCT
        post_stcg_net_pct = round(
            after_friction * (1.0 - STCG_RATE) if after_friction > 0 else after_friction, 1
        )

        reward_risk = round(max(0.0, est_upside_pct) / max(5.0, s["stop_pct"]), 2)
        if reward_risk < 2.0:
            vetoes.append(f"Weak Asymmetry (R:R {reward_risk}x < 2.0x)")

        if quad == "Leading" and s["track"].startswith("Track A") and s["rs_3m"] >= 6.0:
            timeline_tag = "2–4 Months"
        elif s["track"].startswith("Track B") or quad == "Improving":
            timeline_tag = "4–6 Months"
        else:
            timeline_tag = "3–6 Months"

        # 5. Risk, Volatility & Survival Guardrail (10 pts — Marks & Housel)
        risk_pts = 5
        if reward_risk >= 2.5:
            risk_pts += 3
        elif reward_risk >= 2.0:
            risk_pts += 2
        elif reward_risk < 1.3:
            risk_pts -= 2

        if s["ann_vol"] <= 34.0:
            risk_pts += 2
        elif s["ann_vol"] > 52.0:
            risk_pts -= 2
        risk_pts = int(clamp(risk_pts, 0, 10))

        total = quad_pts + val_pts + qual_pts + mom_pts + risk_pts

        # Clean internal raw helper fields before JSON export
        clean_s = {k: v for k, v in s.items() if not k.endswith("_raw") and not k.endswith("_rank_score")}
        scored.append({
            **clean_s,
            "sector_quadrant": quad,
            "peer_pe": peer_pe,
            "target_price": target_price,
            "est_upside_pct": est_upside_pct,
            "post_stcg_net_pct": post_stcg_net_pct,
            "reward_risk": reward_risk,
            "timeline_tag": timeline_tag,
            "scores": {
                "sector": quad_pts,
                "valuation": val_pts,
                "quality": qual_pts,
                "momentum": mom_pts,
                "risk": risk_pts,
                "total": total,
            },
            "vetoes": vetoes,
            "news": [],
            "catalysts_count": 0,
            "red_flags_count": 0,
        })

    # Bug Fix 6: Run Google News RSS across Top 90 finalists so #61-#90 catalysts aren't missed
    scored.sort(key=lambda x: x["scores"]["total"], reverse=True)
    if run_rss:
        for stock in scored[:90]:
            headlines, cat_hits, rf_hits = scan_google_news_rss(stock["name"], stock["symbol"])
            stock["news"] = headlines
            stock["catalysts_count"] = cat_hits
            stock["red_flags_count"] = rf_hits
            if rf_hits > 0:
                stock["vetoes"].append(f"News Red Flag ({rf_hits} alert)")
                stock["scores"]["risk"] = max(0, stock["scores"]["risk"] - 5)
            elif cat_hits > 0:
                stock["scores"]["risk"] = min(10, stock["scores"]["risk"] + 2)
            stock["scores"]["total"] = (
                stock["scores"]["sector"]
                + stock["scores"]["valuation"]
                + stock["scores"]["quality"]
                + stock["scores"]["momentum"]
                + stock["scores"]["risk"]
            )

    # Final Verdict & Rank Assignment
    hard_veto_prefixes = (
        "Negative Net Worth", "Loss-Making", "Operating Cash Burn",
        "Extreme Valuation", "News Red Flag", "High Accrual", "Receivables Growing"
    )
    for stock in scored:
        tot = stock["scores"]["total"]
        vetoes = stock["vetoes"]
        has_any_veto = len(vetoes) > 0
        has_hard_veto = any(v.startswith(hard_veto_prefixes) for v in vetoes)

        if tot >= 74 and not has_any_veto:
            stock["verdict"] = "Strong Setup"
        elif tot >= 62 and not has_hard_veto and stock["sector_quadrant"] != "Lagging":
            stock["verdict"] = "Accumulate"
        elif tot >= 50 and not any(v.startswith(("Negative Net Worth", "News Red Flag")) for v in vetoes):
            stock["verdict"] = "Watchlist"
        else:
            stock["verdict"] = "Caution / Trap"

    verdict_order = {"Strong Setup": 0, "Accumulate": 1, "Watchlist": 2, "Caution / Trap": 3}
    scored.sort(key=lambda x: (verdict_order.get(x["verdict"], 9), -x["scores"]["total"], -x["reward_risk"]))

    for idx, stock in enumerate(scored, start=1):
        stock["rank"] = idx
        stock["prev_rank"] = prev_ranks.get(stock["symbol"])

    return scored


def main():
    prev_ranks = load_previous_ranks("data/rankings.json")
    print("1/4 Fetching full NSE equity universe...")
    universe = fetch_nse_universe()

    print("2/4 Computing Howard Marks Cycle Pendulum & Z-Score Weekly Sector RRG...")
    cycle_info, sectors_rrg, bench_rets = compute_cycle_and_sector_rrg()

    print("3/4 Running Dual-Track Stage 1 scan (Momentum Leaders + Value Turnarounds)...")
    liquid_count, count_a, count_b, shortlist = stage1_dual_track_screen(universe, bench_rets)

    print(f"4/4 Running Deep 9-Book v3 Quantitative Audit on {len(shortlist)} finalists...")
    enriched = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(fetch_stock_fundamentals, item) for item in shortlist]
        for fut in as_completed(futures):
            res = fut.result()
            if res:
                enriched.append(res)

    ranked = score_stocks(enriched, sectors_rrg, prev_ranks, run_rss=True)

    os.makedirs("data", exist_ok=True)
    payload = {
        "version": "3.0",
        "updated_at_ist": datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST"),
        "cycle": cycle_info,
        "benchmark_nifty50": bench_rets,
        "stats": {
            "total_nse_scanned": len(universe),
            "liquid_passed": liquid_count,
            "track_a_momentum": count_a,
            "track_b_turnaround": count_b,
            "deep_analyzed": len(ranked),
            "strong_setups": sum(1 for r in ranked if r["verdict"] == "Strong Setup"),
        },
        "sectors": list(sectors_rrg.values()),
        "stocks": ranked[:150],
    }

    with open("data/rankings.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    print(f"Saved data/rankings.json with {len(payload['stocks'])} v3 audited NSE stocks.")


if __name__ == "__main__":
    main()
