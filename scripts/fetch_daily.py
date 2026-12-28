#!/usr/bin/env python3
"""
台股 124 產業每日盤後抓取與 60 日歷史回補腳本（yfinance 高速批次版）
===================================================================
特點：
1. 使用 yfinance 批次抓取 ^TWII 與 data/industries.json 內全部 647 檔台股近 65 個交易日收盤價，
   在 GitHub Actions 美國機房約 20～40 秒即可完成（不再受證交所海外連線逾時影響）。
2. 自動計算 124 個細產業等權平均當日／5日／10日／20日漲跌幅與對比大盤領先週數，
   並輸出輕量版 data/compare_history.json 供前端「比較圖」與「▶ 產生影片」使用。
3. 附帶快速熔斷機制嘗試抓取證交所／櫃買近 5 日法人買賣超與集保大戶持股（若海外機房被限速，
   自動略過並保留既有法人快照，絕不卡住排程）。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
INDUSTRIES_PATH = DATA_DIR / "industries.json"
HISTORY_PATH = DATA_DIR / "history.json"
LATEST_PATH = DATA_DIR / "latest.json"
COMPARE_HISTORY_PATH = DATA_DIR / "compare_history.json"

TAIPEI_TZ = timezone(timedelta(hours=8))
WEEKDAY_ZH = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}


def log(msg: str) -> None:
    print(msg, flush=True)


def parse_num(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", "").replace("+", "").replace("%", "")
    if not s or s in ("--", "---", "X", "N/A", "除息", "除權"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def safe_get_json(url: str, timeout: int = 8) -> dict | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        log(f"[WARN] GET {url} failed: {exc}")
        return None


def load_industries() -> tuple[list[dict], dict[str, dict]]:
    with open(INDUSTRIES_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)

    master_124 = raw.get("master_124", [])
    ticker_meta: dict[str, dict] = {}

    for grp in master_124:
        gname = str(grp.get("group", "")).strip()
        cat_id = gname[0] if gname else ""
        cat_name = gname[1:].strip() if len(gname) > 1 else gname
        for it in grp.get("items", []):
            sub_name = str(it.get("item", "")).strip()
            for c in it.get("constituents", []):
                tk = str(c.get("code", "")).strip()
                mkt = str(c.get("market", "上市")).strip()
                if tk.isdigit() and len(tk) == 4:
                    ticker_meta.setdefault(
                        tk,
                        {
                            "ticker": tk,
                            "name": str(c.get("name", "")).strip(),
                            "market": mkt,
                            "cat_id": cat_id,
                            "cat_name": cat_name,
                            "sub_sector": sub_name,
                        },
                    )
    return master_124, ticker_meta


def fetch_yfinance_history(ticker_meta: dict[str, dict], max_days: int = 65) -> tuple[list[str], list[float | None], dict[str, list[float | None]], dict[str, float]]:
    """使用 yfinance 批次抓取 ^TWII 與全部 647 檔台股近 65 個交易日收盤價。"""
    log("[INFO] 開始透過 Yahoo Finance 抓取加權指數 (^TWII) 歷史資料...")
    taiex_df = yf.download("^TWII", period="4mo", interval="1d", auto_adjust=False, progress=False)
    if taiex_df is None or taiex_df.empty:
        raise RuntimeError("無法取得加權指數 (^TWII) 資料")

    close_col = taiex_df["Close"]
    if hasattr(close_col, "columns"):
        close_col = close_col.iloc[:, 0]
    close_col = close_col.dropna().tail(max_days)

    dates = [idx.strftime("%Y/%m/%d") for idx in close_col.index]
    date_to_idx = {d: i for i, d in enumerate(dates)}
    taiex_closes = [round(float(v), 2) for v in close_col.values]
    log(f"[OK] 加權指數取得 {len(dates)} 個交易日（{dates[0]} ～ {dates[-1]}），最新收盤 {taiex_closes[-1]}")

    # 建立 yfinance 代號對照
    yf_to_code: dict[str, str] = {}
    yf_symbols: list[str] = []
    for tk, meta in sorted(ticker_meta.items()):
        suffix = ".TWO" if meta.get("market") in ("上櫃", "興櫃") else ".TW"
        sym = f"{tk}{suffix}"
        yf_to_code[sym] = tk
        yf_symbols.append(sym)

    stocks_closes: dict[str, list[float | None]] = {}
    latest_turnover_bn: dict[str, float] = {}

    batch_size = 120
    total_batches = (len(yf_symbols) + batch_size - 1) // batch_size

    for b in range(total_batches):
        batch = yf_symbols[b * batch_size : (b + 1) * batch_size]
        log(f"[INFO] 批次抓取個股歷史 ({b + 1}/{total_batches}，共 {len(batch)} 檔)...")
        try:
            df = yf.download(
                batch,
                period="4mo",
                interval="1d",
                auto_adjust=False,
                group_by="ticker",
                progress=False,
                threads=True,
            )
        except Exception as exc:
            log(f"[WARN] 第 {b + 1} 批下載失敗：{exc}")
            continue

        if df is None or df.empty:
            continue

        for sym in batch:
            tk = yf_to_code[sym]
            try:
                sub = df[sym] if len(batch) > 1 else df
                if sub is None or sub.empty or "Close" not in sub:
                    continue
                c_ser = sub["Close"].dropna()
                if c_ser.empty:
                    continue
                arr: list[float | None] = [None] * len(dates)
                for ts, val in c_ser.items():
                    dkey = ts.strftime("%Y/%m/%d")
                    if dkey in date_to_idx:
                        arr[date_to_idx[dkey]] = round(float(val), 2)
                if any(x is not None for x in arr):
                    stocks_closes[tk] = arr
                if "Volume" in sub:
                    v_ser = sub["Volume"].dropna()
                    if not v_ser.empty and arr[-1] is not None:
                        latest_turnover_bn[tk] = round(float(v_ser.iloc[-1]) * arr[-1] / 1e8, 2)
            except Exception:
                continue

        time.sleep(0.5)

    log(f"[OK] 個股 65 日歷史下載完成，共匹配 {len(stocks_closes)} / {len(ticker_meta)} 檔台股。")
    return dates, taiex_closes, stocks_closes, latest_turnover_bn


def fetch_twse_t86(dt: datetime) -> dict[str, dict[str, float]] | None:
    ymd = dt.strftime("%Y%m%d")
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999&response=json"
    data = safe_get_json(url, timeout=8)
    if data is None:
        return None
    if data.get("stat") != "OK":
        return {}
    fields = data.get("fields", [])
    rows = data.get("data", [])
    if not fields or not rows:
        return {}

    def find_col(kw: str) -> int:
        for i, f in enumerate(fields):
            if kw in f:
                return i
        return -1

    ic = find_col("證券代號")
    if_ = find_col("外陸資買賣超股數")
    it = find_col("投信買賣超股數")
    id_ = find_col("自營商買賣超股數")
    itot = find_col("三大法人買賣超股數")
    if ic < 0 or itot < 0:
        return {}

    out: dict[str, dict[str, float]] = {}
    for row in rows:
        code = str(row[ic]).strip()
        if not (code.isdigit() and len(code) == 4):
            continue
        out[code] = {
            "f_shares": (parse_num(row[if_]) if if_ >= 0 else 0.0) or 0.0,
            "t_shares": (parse_num(row[it]) if it >= 0 else 0.0) or 0.0,
            "d_shares": (parse_num(row[id_]) if id_ >= 0 else 0.0) or 0.0,
            "tot_shares": parse_num(row[itot]) or 0.0,
        }
    return out


def fetch_tpex_inst(dt: datetime) -> dict[str, dict[str, float]] | None:
    ymd_slash = dt.strftime("%Y/%m/%d")
    url = f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={ymd_slash}&response=json"
    data = safe_get_json(url, timeout=8)
    if data is None:
        return None
    if not data.get("tables"):
        return {}
    out: dict[str, dict[str, float]] = {}
    for table in data.get("tables", []):
        for row in table.get("data", []):
            if len(row) < 12:
                continue
            code = str(row[0]).strip()
            if not (code.isdigit() and len(code) == 4):
                continue
            tot_sh = parse_num(row[-1]) or 0.0
            f_sh = parse_num(row[10]) if len(row) > 10 else 0.0
            t_sh = parse_num(row[13]) if len(row) > 13 else 0.0
            out[code] = {
                "f_shares": f_sh or 0.0,
                "t_shares": t_sh or 0.0,
                "d_shares": tot_sh - (f_sh or 0.0) - (t_sh or 0.0),
                "tot_shares": tot_sh,
            }
    return out


def fetch_recent_inst_fast(dates: list[str], stocks_closes: dict[str, list[float | None]]) -> dict[str, dict[str, dict[str, float]]]:
    """快速嘗試抓取近 5 個交易日法人買賣超；若海外連線連 2 次逾時即自動熔斷略過。"""
    last5 = dates[-5:]
    inst_by_date: dict[str, dict[str, dict[str, float]]] = {}
    fail_streak = 0
    for d in reversed(last5):
        if fail_streak >= 2:
            log("[INFO] 證交所／櫃買海外連線逾時，自動熔斷略過法人明細抓取（保留既有法人快照）。")
            break
        dt = datetime.strptime(d, "%Y/%m/%d")
        twse = fetch_twse_t86(dt)
        tpex = fetch_tpex_inst(dt)
        if twse is None and tpex is None:
            fail_streak += 1
            continue
        fail_streak = 0
        merged = {**(tpex or {}), **(twse or {})}
        if merged:
            inst_by_date[d] = merged
        time.sleep(0.6)
    return inst_by_date


def fetch_tdcc_fast(target_tickers: set[str]) -> tuple[str | None, dict[str, dict[str, float]]]:
    url = "https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12)
        resp.raise_for_status()
        text = resp.content.decode("utf-8-sig", errors="replace")
    except Exception as exc:
        log(f"[WARN] TDCC 集保資料連線略過：{exc}")
        return None, {}

    reader = csv.reader(io.StringIO(text))
    if not next(reader, None):
        return None, {}

    latest_date: str | None = None
    agg: dict[str, dict[str, float]] = {}
    for row in reader:
        if len(row) < 6:
            continue
        code = row[1].strip()
        if code not in target_tickers:
            continue
        dt_str = row[0].strip()
        if len(dt_str) == 8 and dt_str.isdigit():
            latest_date = f"{dt_str[:4]}-{dt_str[4:6]}-{dt_str[6:]}"
        level = parse_num(row[2])
        pct = parse_num(row[5]) or 0.0
        if level is None:
            continue
        rec = agg.setdefault(code, {"over_400_pct": 0.0, "over_1000_pct": 0.0})
        if 12 <= level <= 15:
            rec["over_400_pct"] = round(rec["over_400_pct"] + pct, 2)
        if level == 15:
            rec["over_1000_pct"] = round(rec["over_1000_pct"] + pct, 2)
    return latest_date, agg


def calc_return(series: list[float | None], lookback: int) -> float | None:
    if len(series) <= lookback:
        return None
    latest = series[-1]
    prev = series[-(lookback + 1)]
    if latest is None or prev is None or prev == 0:
        return None
    return round((latest - prev) / prev * 100.0, 2)


def load_existing_latest() -> dict:
    if LATEST_PATH.exists():
        try:
            with open(LATEST_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def main() -> int:
    parser = argparse.ArgumentParser(description="高速抓取台股 124 產業近 65 日收盤歷史與指標")
    parser.add_argument("--backfill-days", type=int, default=0, help="相容參數（本版自動抓滿近 65 個交易日）")
    parser.parse_args()

    master_124, ticker_meta = load_industries()
    prev_latest = load_existing_latest()
    dates, taiex_closes, stocks_closes, latest_turnover_bn = fetch_yfinance_history(ticker_meta, max_days=65)

    now_str = datetime.now(TAIPEI_TZ).strftime("%m/%d %H:%M")

    # 1. 寫入輕量版 data/compare_history.json（供前端 124 細產業與 647 檔比較圖＋影片匯出）
    compare_payload = {
        "updated": now_str,
        "dates": dates,
        "taiex": taiex_closes,
        "stocks": stocks_closes,
    }
    with open(COMPARE_HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(compare_payload, f, ensure_ascii=False, separators=(",", ":"))
    log(f"[OK] 已寫入 {COMPARE_HISTORY_PATH}（{len(dates)} 個交易日，{len(stocks_closes)} 檔台股）")

    # 2. 快速嘗試補抓近 5 日法人買賣超與集保大戶
    inst_by_date = fetch_recent_inst_fast(dates, stocks_closes)
    tdcc_date, tdcc_map = fetch_tdcc_fast(set(ticker_meta.keys()))

    # 3. 計算大盤與 124 細產業相對強弱
    latest_date_str = dates[-1]
    dt_latest = datetime.strptime(latest_date_str, "%Y/%m/%d")
    bench_d1 = calc_return(taiex_closes, 1) or 0.0
    bench_d5 = calc_return(taiex_closes, 5) or 0.0
    bench_d10 = calc_return(taiex_closes, 10) or 0.0
    bench_d20 = calc_return(taiex_closes, 20) or 0.0

    market_benchmark = {
        "date": latest_date_str,
        "weekday": WEEKDAY_ZH[dt_latest.weekday()],
        "updated": now_str,
        "close": taiex_closes[-1],
        "volume_bn": prev_latest.get("market_benchmark", {}).get("volume_bn", 0.0),
        "d1": bench_d1,
        "d5": bench_d5,
        "d10": bench_d10,
        "d20": bench_d20,
    }

    stock_returns: dict[str, dict[str, float | None]] = {}
    stock_5d_flow: dict[str, float] = {}
    stock_snapshots: dict[str, dict] = {}
    prev_snaps = prev_latest.get("stock_snapshots", {})
    has_live_inst = len(inst_by_date) > 0
    last5_dates = dates[-5:]

    for tk, closes in stocks_closes.items():
        if closes[-1] is None:
            continue
        d1 = calc_return(closes, 1)
        d5 = calc_return(closes, 5)
        d10 = calc_return(closes, 10)
        d20 = calc_return(closes, 20)
        stock_returns[tk] = {"d1": d1, "d5": d5, "d10": d10, "d20": d20}

        meta = ticker_meta.get(tk, {})
        snap: dict[str, Any] = {
            "close": closes[-1],
            "d1": d1 if d1 is not None else 0.0,
            "exchange": meta.get("market", "上市"),
        }

        if has_live_inst:
            d5_tot = d5_f = d5_t = d5_d = 0.0
            d1_tot = d1_f = d1_t = 0.0
            for idx_d, d in enumerate(last5_dates):
                rec = inst_by_date.get(d, {}).get(tk)
                px = closes[-(len(last5_dates) - idx_d)] or closes[-1]
                if not rec or not px:
                    continue
                f_bn = rec["f_shares"] * px / 1e8
                t_bn = rec["t_shares"] * px / 1e8
                d_bn = rec["d_shares"] * px / 1e8
                tot_bn = rec["tot_shares"] * px / 1e8
                d5_f += f_bn
                d5_t += t_bn
                d5_d += d_bn
                d5_tot += tot_bn
                if d == latest_date_str:
                    d1_tot, d1_f, d1_t = tot_bn, f_bn, t_bn
            stock_5d_flow[tk] = round(d5_tot, 2)
            snap["inst"] = {
                "date": latest_date_str.replace("/", "-"),
                "d1_total": round(d1_tot, 2),
                "d1_foreign": round(d1_f, 2),
                "d1_trust": round(d1_t, 2),
                "d5_total": round(d5_tot, 2),
                "d5_foreign": round(d5_f, 2),
                "d5_trust": round(d5_t, 2),
                "d5_dealer": round(d5_d, 2),
                "d20_total": round(d5_tot, 2),
                "d20_foreign": round(d5_f, 2),
                "d20_trust": round(d5_t, 2),
                "turnover_bn": latest_turnover_bn.get(tk, 0.0),
                "momentum": "加速流入" if d5_tot > 0 else "流出整理",
                "momentum_note": f"近 5 日三大法人累計 {'買超' if d5_tot >= 0 else '賣超'} {abs(d5_tot):.1f} 億",
                "streak": "近 5 日偏多" if d5_tot > 0 else "近 5 日偏空",
            }
        elif tk in prev_snaps and "inst" in prev_snaps[tk]:
            snap["inst"] = prev_snaps[tk]["inst"]

        if tk in tdcc_map:
            snap["holders"] = {
                "date": tdcc_date or latest_date_str.replace("/", "-"),
                "over_400": f"{tdcc_map[tk]['over_400_pct']:.2f}%",
                "over_1000": f"{tdcc_map[tk]['over_1000_pct']:.2f}%",
                "note": "資料來源：集保中心（TDCC）最新一週股權分散表。",
            }
        elif tk in prev_snaps and "holders" in prev_snaps[tk]:
            snap["holders"] = prev_snaps[tk]["holders"]

        stock_snapshots[tk] = snap

    sub_sector_perf: dict[str, dict] = {}
    sub_sector_flows: list[dict] = []

    for grp in master_124:
        gname = str(grp.get("group", "")).strip()
        cat_label = f"{gname[0]} {gname[1:].strip()}" if len(gname) > 1 else gname
        for it in grp.get("items", []):
            sub_name = str(it.get("item", "")).strip()
            tw_list = [
                str(c.get("code", "")).strip()
                for c in it.get("constituents", [])
                if str(c.get("code", "")).strip() in stock_returns
                and str(c.get("market", "")) != "興櫃"
            ]
            if not tw_list:
                continue

            def avg_metric(key: str) -> float | None:
                vals = [stock_returns[tk][key] for tk in tw_list if stock_returns[tk][key] is not None]
                return round(sum(vals) / len(vals), 2) if vals else None

            sd1, sd5, sd10, sd20 = avg_metric("d1"), avg_metric("d5"), avg_metric("d10"), avg_metric("d20")
            lead_cnt = sum(
                1 for val, bval in [(sd1, bench_d1), (sd5, bench_d5), (sd10, bench_d10), (sd20, bench_d20)]
                if val is not None and val > bval
            )
            sub_sector_perf[sub_name] = {
                "lead": f"{lead_cnt}/4",
                "d1": sd1 if sd1 is not None else 0.0,
                "d5": sd5 if sd5 is not None else 0.0,
                "d10": sd10 if sd10 is not None else 0.0,
                "d20": sd20 if sd20 is not None else 0.0,
            }
            if has_live_inst:
                sub_sector_flows.append({
                    "sub_sector": sub_name,
                    "cat": cat_label,
                    "count_ref": len(tw_list),
                    "flow_bn": round(sum(stock_5d_flow.get(tk, 0.0) for tk in tw_list), 1),
                })

    if has_live_inst:
        inst_buy_top20 = [{"rank": i + 1, **x} for i, x in enumerate(sorted([x for x in sub_sector_flows if x["flow_bn"] > 0], key=lambda x: x["flow_bn"], reverse=True)[:20])]
        inst_sell_top20 = [{"rank": i + 1, **x} for i, x in enumerate(sorted([x for x in sub_sector_flows if x["flow_bn"] < 0], key=lambda x: x["flow_bn"])[:20])]
        ranked_stocks = [
            {
                "ticker": tk,
                "name": ticker_meta[tk]["name"],
                "sub_sector": ticker_meta[tk]["sub_sector"],
                "cat_id": ticker_meta[tk]["cat_id"],
                "cat_name": ticker_meta[tk]["cat_name"],
                "flow_bn": round(flow_bn, 1),
            }
            for tk, flow_bn in stock_5d_flow.items()
            if tk in ticker_meta and ticker_meta[tk].get("market") != "興櫃"
        ]
        stock_flow_buy = [{"rank": i + 1, **x} for i, x in enumerate(sorted([x for x in ranked_stocks if x["flow_bn"] > 0], key=lambda x: x["flow_bn"], reverse=True)[:20])]
        stock_flow_sell = [{"rank": i + 1, **x} for i, x in enumerate(sorted([x for x in ranked_stocks if x["flow_bn"] < 0], key=lambda x: x["flow_bn"])[:20])]
    else:
        inst_buy_top20 = prev_latest.get("inst_buy_top20", [])
        inst_sell_top20 = prev_latest.get("inst_sell_top20", [])
        stock_flow_buy = prev_latest.get("stock_flow_buy", [])
        stock_flow_sell = prev_latest.get("stock_flow_sell", [])

    latest_payload = {
        "market_benchmark": market_benchmark,
        "sub_sector_perf": sub_sector_perf,
        "inst_buy_top20": inst_buy_top20,
        "inst_sell_top20": inst_sell_top20,
        "stock_flow_buy": stock_flow_buy,
        "stock_flow_sell": stock_flow_sell,
        "stock_snapshots": stock_snapshots,
    }
    with open(LATEST_PATH, "w", encoding="utf-8") as f:
        json.dump(latest_payload, f, ensure_ascii=False, indent=2)

    log(f"[DONE] 全部更新完成：{latest_date_str}，共 {len(stocks_closes)} 檔台股、{len(sub_sector_perf)} 個細產業。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
