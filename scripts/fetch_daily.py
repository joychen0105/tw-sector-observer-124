#!/usr/bin/env python3
"""
台股 124 產業每日盤後抓取與指標運算腳本（直接讀取 data/industries.json）
=======================================================================
功能：
1. 直接讀取 data/industries.json 的 `master_124`（①～⑬ 共 124 個產業項目、
   647 檔去重台股，支援上市／上櫃／興櫃標記與多重歸屬）。
2. 自動抓取台灣公開免費 API：
   - 證交所（TWSE）：加權指數、全市場成交金額、上市個股收盤價與三大法人（T86）
   - 櫃買中心（TPEx）：上櫃個股收盤價與三大法人買賣超
   - 集保中心（TDCC）：最新一週大戶持股比例（>400 張、>1000 張）
   （註：興櫃股因官方法人買賣超口徑不同，不列入法人買賣超合計以免失真。）
3. 維護滾動 25 個交易日之 data/history.json（首次執行自動回補近 35 日曆天）。
4. 依等權平均口徑計算各細產業當日／5日／10日／20日漲跌幅、對比大盤領先週數
   （0/4～4/4）、近 5 日法人買賣超前 20 名（產業與個股）、籌碼力道與連買天數，
   並輸出前端網頁專用的 data/latest.json。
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

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
INDUSTRIES_PATH = DATA_DIR / "industries.json"
HISTORY_PATH = DATA_DIR / "history.json"
LATEST_PATH = DATA_DIR / "latest.json"

TAIPEI_TZ = timezone(timedelta(hours=8))
WEEKDAY_ZH = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
}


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


def safe_get_json(url: str, timeout: int = 20) -> dict | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        print(f"[WARN] GET {url} failed: {exc}")
        return None


def fetch_twse_day(dt: datetime) -> tuple[dict | None, dict[str, dict]]:
    ymd = dt.strftime("%Y%m%d")
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json"
    data = safe_get_json(url)
    if not data or data.get("stat") != "OK":
        return None, {}

    taiex_info: dict[str, float] = {}
    stocks: dict[str, dict] = {}

    for table in data.get("tables", []):
        title = table.get("title", "")
        fields = table.get("fields", [])
        rows = table.get("data", [])

        if "價格指數" in title and rows:
            for row in rows:
                if row and "發行量加權股價指數" in str(row[0]):
                    close_val = parse_num(row[1])
                    if close_val is not None:
                        taiex_info["close"] = close_val
                    break

        if "大盤統計資訊" in title and rows:
            for row in rows:
                if row and "總計" in str(row[0]):
                    amt = parse_num(row[1])
                    if amt is not None:
                        taiex_info["volume_bn"] = round(amt / 1e8, 2)
                    break

        if "每日收盤行情" in title and fields and rows:
            try:
                idx_code = fields.index("證券代號")
                idx_name = fields.index("證券名稱")
                idx_amt = fields.index("成交金額")
                idx_close = fields.index("收盤價")
            except ValueError:
                continue
            for row in rows:
                if len(row) <= max(idx_code, idx_name, idx_amt, idx_close):
                    continue
                code = str(row[idx_code]).strip()
                if not (code.isdigit() and len(code) == 4):
                    continue
                close_px = parse_num(row[idx_close])
                amt = parse_num(row[idx_amt])
                if close_px is None:
                    continue
                stocks[code] = {
                    "name": str(row[idx_name]).strip(),
                    "exchange": "上市",
                    "close": close_px,
                    "turnover_bn": round((amt or 0.0) / 1e8, 2),
                }

    if not taiex_info.get("close"):
        return None, {}
    return taiex_info, stocks


def fetch_twse_t86(dt: datetime) -> dict[str, dict[str, float]]:
    ymd = dt.strftime("%Y%m%d")
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999&response=json"
    data = safe_get_json(url)
    if not data or data.get("stat") != "OK":
        return {}

    fields = data.get("fields", [])
    rows = data.get("data", [])
    if not fields or not rows:
        return {}

    def find_col(keyword: str) -> int:
        for i, f in enumerate(fields):
            if keyword in f:
                return i
        return -1

    idx_code = find_col("證券代號")
    idx_foreign = find_col("外陸資買賣超股數")
    idx_trust = find_col("投信買賣超股數")
    idx_dealer = find_col("自營商買賣超股數")
    idx_total = find_col("三大法人買賣超股數")
    if idx_code < 0 or idx_total < 0:
        return {}

    result: dict[str, dict[str, float]] = {}
    for row in rows:
        code = str(row[idx_code]).strip()
        if not (code.isdigit() and len(code) == 4):
            continue
        f_sh = parse_num(row[idx_foreign]) if idx_foreign >= 0 else 0.0
        t_sh = parse_num(row[idx_trust]) if idx_trust >= 0 else 0.0
        d_sh = parse_num(row[idx_dealer]) if idx_dealer >= 0 else 0.0
        tot_sh = parse_num(row[idx_total]) or 0.0
        result[code] = {
            "f_shares": f_sh or 0.0,
            "t_shares": t_sh or 0.0,
            "d_shares": d_sh or 0.0,
            "tot_shares": tot_sh,
        }
    return result


def fetch_tpex_day(dt: datetime) -> dict[str, dict]:
    ymd_slash = dt.strftime("%Y/%m/%d")
    url = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={ymd_slash}&response=json"
    data = safe_get_json(url)
    if not data or not data.get("tables"):
        return {}

    stocks: dict[str, dict] = {}
    for table in data.get("tables", []):
        for row in table.get("data", []):
            if len(row) < 9:
                continue
            code = str(row[0]).strip()
            if not (code.isdigit() and len(code) == 4):
                continue
            close_px = parse_num(row[2])
            amt = parse_num(row[8])
            if close_px is None:
                continue
            stocks[code] = {
                "name": str(row[1]).strip(),
                "exchange": "上櫃",
                "close": close_px,
                "turnover_bn": round((amt or 0.0) / 1e8, 2),
            }
    return stocks


def fetch_tpex_inst(dt: datetime) -> dict[str, dict[str, float]]:
    ymd_slash = dt.strftime("%Y/%m/%d")
    url = f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={ymd_slash}&response=json"
    data = safe_get_json(url)
    if not data or not data.get("tables"):
        return {}

    result: dict[str, dict[str, float]] = {}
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
            d_sh = tot_sh - (f_sh or 0.0) - (t_sh or 0.0)
            result[code] = {
                "f_shares": f_sh or 0.0,
                "t_shares": t_sh or 0.0,
                "d_shares": d_sh,
                "tot_shares": tot_sh,
            }
    return result


def fetch_tdcc_major_holders(target_tickers: set[str]) -> tuple[str | None, dict[str, dict[str, float]]]:
    url = "https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        text = resp.content.decode("utf-8-sig", errors="replace")
    except Exception as exc:
        print(f"[WARN] TDCC fetch failed: {exc}")
        return None, {}

    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header:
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


def load_industries() -> tuple[list[dict], set[str], dict[str, dict]]:
    """讀取 data/industries.json 的 master_124 結構。"""
    with open(INDUSTRIES_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)

    master_124 = raw.get("master_124", [])
    tw_tickers: set[str] = set()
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
                    tw_tickers.add(tk)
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
    return master_124, tw_tickers, ticker_meta


def load_history() -> dict:
    if HISTORY_PATH.exists():
        try:
            with open(HISTORY_PATH, "r", encoding="utf-8") as f:
                h = json.load(f)
            if isinstance(h, dict) and "dates" in h:
                return h
        except Exception:
            pass
    return {"dates": [], "taiex": {}, "stocks": {}}


def save_history(history: dict, max_days: int = 25) -> None:
    dates = sorted(set(history.get("dates", [])))[-max_days:]
    keep = set(dates)
    history["dates"] = dates
    history["taiex"] = {d: v for d, v in history.get("taiex", {}).items() if d in keep}
    cleaned_stocks = {}
    for tk, day_map in history.get("stocks", {}).items():
        sub = {d: v for d, v in day_map.items() if d in keep}
        if sub:
            cleaned_stocks[tk] = sub
    history["stocks"] = cleaned_stocks
    with open(HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def calc_return(series: list[float | None], lookback: int) -> float | None:
    if len(series) <= lookback:
        return None
    latest = series[-1]
    prev = series[-(lookback + 1)]
    if latest is None or prev is None or prev == 0:
        return None
    return round((latest - prev) / prev * 100.0, 2)


def update_one_day(dt: datetime, history: dict, tw_tickers: set[str]) -> bool:
    date_key = dt.strftime("%Y/%m/%d")
    if date_key in history["dates"]:
        return False

    print(f"[INFO] 嘗試抓取 {date_key} 盤後資料...")
    taiex_info, twse_stocks = fetch_twse_day(dt)
    if not taiex_info:
        print(f"[INFO] {date_key} 非交易日或 TWSE 盤後尚未更新，略過。")
        return False

    time.sleep(1.2)
    twse_inst = fetch_twse_t86(dt)
    time.sleep(1.2)
    tpex_stocks = fetch_tpex_day(dt)
    time.sleep(1.2)
    tpex_inst = fetch_tpex_inst(dt)

    merged_stocks = {**tpex_stocks, **twse_stocks}
    merged_inst = {**tpex_inst, **twse_inst}

    history["dates"].append(date_key)
    history["taiex"][date_key] = taiex_info

    matched_cnt = 0
    for tk in tw_tickers:
        s = merged_stocks.get(tk)
        if not s:
            continue
        matched_cnt += 1
        px = s["close"]
        inst = merged_inst.get(tk, {})
        f_bn = round(inst.get("f_shares", 0.0) * px / 1e8, 2)
        t_bn = round(inst.get("t_shares", 0.0) * px / 1e8, 2)
        d_bn = round(inst.get("d_shares", 0.0) * px / 1e8, 2)
        tot_bn = round(inst.get("tot_shares", 0.0) * px / 1e8, 2)

        history["stocks"].setdefault(tk, {})[date_key] = {
            "close": px,
            "exchange": s["exchange"],
            "turnover_bn": s["turnover_bn"],
            "f_bn": f_bn,
            "t_bn": t_bn,
            "d_bn": d_bn,
            "total_bn": tot_bn,
        }

    print(f"[OK] {date_key} 抓取完成：加權 {taiex_info['close']}，清單內台股匹配 {matched_cnt} 檔。")
    return True


def build_latest_json(master_124: list[dict], ticker_meta: dict[str, dict], history: dict, tdcc_date: str | None, tdcc_map: dict) -> dict:
    dates = sorted(history["dates"])
    if not dates:
        raise RuntimeError("history.json 無任何交易日資料，無法產出 latest.json。")

    latest_date_str = dates[-1]
    dt_latest = datetime.strptime(latest_date_str, "%Y/%m/%d")
    weekday_str = WEEKDAY_ZH[dt_latest.weekday()]

    taiex_series = [history["taiex"].get(d, {}).get("close") for d in dates]
    latest_taiex = history["taiex"][latest_date_str]

    bench_d1 = calc_return(taiex_series, 1) or 0.0
    bench_d5 = calc_return(taiex_series, 5) or 0.0
    bench_d10 = calc_return(taiex_series, 10) or 0.0
    bench_d20 = calc_return(taiex_series, 20) or 0.0

    market_benchmark = {
        "date": latest_date_str,
        "weekday": weekday_str,
        "updated": datetime.now(TAIPEI_TZ).strftime("%m/%d %H:%M"),
        "close": latest_taiex["close"],
        "volume_bn": latest_taiex.get("volume_bn", 0.0),
        "d1": bench_d1,
        "d5": bench_d5,
        "d10": bench_d10,
        "d20": bench_d20,
    }

    stock_returns: dict[str, dict[str, float | None]] = {}
    stock_5d_flow: dict[str, float] = {}
    stock_snapshots: dict[str, dict] = {}

    last5_dates = dates[-5:]
    last20_dates = dates[-20:]

    for tk, day_map in history.get("stocks", {}).items():
        if latest_date_str not in day_map:
            continue
        closes = [day_map.get(d, {}).get("close") for d in dates]
        d1 = calc_return(closes, 1)
        d5 = calc_return(closes, 5)
        d10 = calc_return(closes, 10)
        d20 = calc_return(closes, 20)
        stock_returns[tk] = {"d1": d1, "d5": d5, "d10": d10, "d20": d20}

        today_rec = day_map[latest_date_str]
        d5_tot = round(sum(day_map.get(d, {}).get("total_bn", 0.0) for d in last5_dates), 2)
        d5_f = round(sum(day_map.get(d, {}).get("f_bn", 0.0) for d in last5_dates), 2)
        d5_t = round(sum(day_map.get(d, {}).get("t_bn", 0.0) for d in last5_dates), 2)
        d5_d = round(sum(day_map.get(d, {}).get("d_bn", 0.0) for d in last5_dates), 2)

        d20_tot = round(sum(day_map.get(d, {}).get("total_bn", 0.0) for d in last20_dates), 2)
        d20_f = round(sum(day_map.get(d, {}).get("f_bn", 0.0) for d in last20_dates), 2)
        d20_t = round(sum(day_map.get(d, {}).get("t_bn", 0.0) for d in last20_dates), 2)

        stock_5d_flow[tk] = d5_tot

        streak = 0
        last_sign = 1 if today_rec.get("total_bn", 0.0) > 0 else (-1 if today_rec.get("total_bn", 0.0) < 0 else 0)
        if last_sign != 0:
            for d in reversed(dates):
                val = day_map.get(d, {}).get("total_bn", 0.0)
                if (val > 0 and last_sign > 0) or (val < 0 and last_sign < 0):
                    streak += 1
                else:
                    break
        streak_str = f"連買 {streak} 天" if last_sign > 0 else (f"連賣 {streak} 天" if last_sign < 0 else "持平")

        avg5 = round(d5_tot / max(len(last5_dates), 1), 1)
        avg20 = round(d20_tot / max(len(last20_dates), 1), 1)
        if d5_tot > 0 and avg5 > avg20:
            momentum = "加速流入"
        elif d5_tot > 0:
            momentum = "溫和流入"
        elif d5_tot < 0 and avg5 < avg20:
            momentum = "加速流出"
        else:
            momentum = "溫和流出"

        snap: dict[str, Any] = {
            "close": today_rec["close"],
            "d1": d1 if d1 is not None else 0.0,
            "exchange": today_rec.get("exchange", "上市"),
            "inst": {
                "date": latest_date_str.replace("/", "-"),
                "d1_total": today_rec.get("total_bn", 0.0),
                "d1_foreign": today_rec.get("f_bn", 0.0),
                "d1_trust": today_rec.get("t_bn", 0.0),
                "d5_total": d5_tot,
                "d5_foreign": d5_f,
                "d5_trust": d5_t,
                "d5_dealer": d5_d,
                "d20_total": d20_tot,
                "d20_foreign": d20_f,
                "d20_trust": d20_t,
                "turnover_bn": today_rec.get("turnover_bn", 0.0),
                "momentum": momentum,
                "momentum_note": f"每天平均：近 5 日{'買' if avg5 >= 0 else '賣'} {abs(avg5):.1f} 億，近 20 日{'買' if avg20 >= 0 else '賣'} {abs(avg20):.1f} 億",
                "streak": streak_str,
            },
        }
        if tk in tdcc_map:
            snap["holders"] = {
                "date": tdcc_date or latest_date_str.replace("/", "-"),
                "over_400": f"{tdcc_map[tk]['over_400_pct']:.2f}%",
                "over_1000": f"{tdcc_map[tk]['over_1000_pct']:.2f}%",
                "note": "資料來源：集保中心（TDCC）最新一週股權分散表。",
            }
        stock_snapshots[tk] = snap

    # 計算 124 個細產業等權平均相對強弱與近 5 日法人買賣超合計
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

            sd1 = avg_metric("d1")
            sd5 = avg_metric("d5")
            sd10 = avg_metric("d10")
            sd20 = avg_metric("d20")

            lead_cnt = 0
            for val, bval in [(sd1, bench_d1), (sd5, bench_d5), (sd10, bench_d10), (sd20, bench_d20)]:
                if val is not None and val > bval:
                    lead_cnt += 1

            sub_sector_perf[sub_name] = {
                "lead": f"{lead_cnt}/4",
                "d1": sd1 if sd1 is not None else 0.0,
                "d5": sd5 if sd5 is not None else 0.0,
                "d10": sd10 if sd10 is not None else 0.0,
                "d20": sd20 if sd20 is not None else 0.0,
            }

            flow_sum = round(sum(stock_5d_flow.get(tk, 0.0) for tk in tw_list), 1)
            sub_sector_flows.append(
                {
                    "sub_sector": sub_name,
                    "cat": cat_label,
                    "count_ref": len(tw_list),
                    "flow_bn": flow_sum,
                }
            )

    inst_buy_top20 = [
        {"rank": i + 1, **item}
        for i, item in enumerate(sorted([x for x in sub_sector_flows if x["flow_bn"] > 0], key=lambda x: x["flow_bn"], reverse=True)[:20])
    ]
    inst_sell_top20 = [
        {"rank": i + 1, **item}
        for i, item in enumerate(sorted([x for x in sub_sector_flows if x["flow_bn"] < 0], key=lambda x: x["flow_bn"])[:20])
    ]

    ranked_stocks = []
    for tk, flow_bn in stock_5d_flow.items():
        meta = ticker_meta.get(tk)
        if not meta or meta.get("market") == "興櫃":
            continue
        ranked_stocks.append(
            {
                "ticker": tk,
                "name": meta["name"],
                "sub_sector": meta["sub_sector"],
                "cat_id": meta["cat_id"],
                "cat_name": meta["cat_name"],
                "flow_bn": round(flow_bn, 1),
            }
        )

    stock_flow_buy = [
        {"rank": i + 1, **item}
        for i, item in enumerate(sorted([x for x in ranked_stocks if x["flow_bn"] > 0], key=lambda x: x["flow_bn"], reverse=True)[:20])
    ]
    stock_flow_sell = [
        {"rank": i + 1, **item}
        for i, item in enumerate(sorted([x for x in ranked_stocks if x["flow_bn"] < 0], key=lambda x: x["flow_bn"])[:20])
    ]

    return {
        "market_benchmark": market_benchmark,
        "sub_sector_perf": sub_sector_perf,
        "inst_buy_top20": inst_buy_top20,
        "inst_sell_top20": inst_sell_top20,
        "stock_flow_buy": stock_flow_buy,
        "stock_flow_sell": stock_flow_sell,
        "stock_snapshots": stock_snapshots,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="抓取台股 124 產業盤後資料並產出 data/latest.json")
    parser.add_argument("--backfill-days", type=int, default=0, help="指定回補過去幾個日曆天（預設不足 20 交易日自動回補 35 日曆天）")
    args = parser.parse_args()

    master_124, tw_tickers, ticker_meta = load_industries()
    history = load_history()
    now_tpe = datetime.now(TAIPEI_TZ)

    lookback_cal_days = args.backfill_days if args.backfill_days > 0 else (35 if len(history.get("dates", [])) < 20 else 3)
    for offset in range(lookback_cal_days, -1, -1):
        target_dt = now_tpe - timedelta(days=offset)
        if target_dt.weekday() >= 5:
            continue
        if update_one_day(target_dt, history, tw_tickers):
            time.sleep(1.5)

    if not history.get("dates"):
        print("[WARN] 目前尚未抓到任何交易日資料，保留既有 data/latest.json。")
        return 0

    save_history(history)
    tdcc_date, tdcc_map = fetch_tdcc_major_holders(tw_tickers)
    latest_payload = build_latest_json(master_124, ticker_meta, history, tdcc_date, tdcc_map)

    with open(LATEST_PATH, "w", encoding="utf-8") as f:
        json.dump(latest_payload, f, ensure_ascii=False, indent=2)

    print(f"[DONE] 已更新 {LATEST_PATH}（最新交易日：{latest_payload['market_benchmark']['date']}，共 {len(latest_payload['stock_snapshots'])} 檔台股、{len(latest_payload['sub_sector_perf'])} 個細產業）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
