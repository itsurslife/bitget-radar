#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
紙上前向測試結算  v1.0 — 每天把累積的訊號用 15m 歸檔走一遍。

用法：
  python3 tools/paper_settle.py ALERTS.json ARCHIVE_DIR PAPER_DIR [--cost 0.0012]

ALERTS.json  Worker 的 GET /alerts 回傳（{"count":N,"alerts":[...]}）或純陣列
ARCHIVE_DIR  含 <SYM>_15m.csv 的歸檔目錄
PAPER_DIR    輸出目錄；會寫 ledger.json（累積，只增不減）與 summary.md

口徑與 replay_telegram.py 完全相同（同一套成交／出場／成本規則），
差別只在這支是「每天增量跑」，而且只結算已經有足夠 15m 可判定的訊號。
未到期的保持 out = "—"，下次再試。
"""
import sys, os, csv, json, collections, statistics
import datetime as dt

TZ8 = dt.timezone(dt.timedelta(hours=8))
HOLD = 96          # 96 根 15m = 24 小時
RR_FALLBACK = 0.9  # 沒帶 target 的舊 alert，用 止損距離×0.9 重建（現行 Pine 的算法）


def load15(adir, sym):
    p = os.path.join(adir, f"{sym}_15m.csv")
    if not os.path.exists(p):
        return None
    R = []
    for r in csv.reader(open(p)):
        if r and r[0].strip().isdigit():
            R.append([int(r[0])] + [float(x) for x in r[1:6]])
    R.sort()
    return R


def norm(a):
    """Worker 的 alert 記錄 → 統一欄位。

    ★ 進場時間一律用 receivedAt，不是 signalTime。
      Pine 的 alert 用 str.format_time(time, ...)，而 `time` 是該根 K 的**開盤**時間；
      alert.freq_once_per_bar_close 卻是在那根**收盤**才觸發，payload 的 price 也是收盤價。
      所以 signalTime 比真正的進場時刻早整整一根 K —— 15m 圖早 15 分鐘、4H 圖早 4 小時。
      用它當進場時間，等於拿「還沒發生的價格」在一根 K 之前進場。
      receivedAt 是 Worker 收到的時刻（≈ K 棒收盤），才是可成交的時間點。
      順便用 receivedAt − signalTime 推回該 alert 掛在哪個圖表週期。
    """
    sym = (a.get("ticker") or "").replace(".P", "").replace("BITGET:", "").replace("OKX:", "")
    try:
        when = dt.datetime.fromisoformat(a["receivedAt"].replace("Z", "+00:00"))
    except Exception:
        return None
    tf = None
    try:
        sigt = dt.datetime.fromisoformat((a.get("signalTime") or "").replace("Z", "+00:00"))
        gap = (when - sigt).total_seconds() / 60
        for lo, hi, lab in ((10, 25, "15m"), (25, 40, "30m"), (55, 70, "1H"),
                            (235, 250, "4H"), (1430, 1460, "1D")):
            if lo <= gap <= hi:
                tf = lab
                break
        if tf is None:
            tf = f"{gap:.0f}min"
    except Exception:
        pass
    t = when.astimezone(TZ8).strftime("%Y-%m-%d %H:%M")
    e, s = a.get("price"), a.get("stop")
    if not (isinstance(e, (int, float)) and isinstance(s, (int, float)) and e > 0 and s > 0):
        return None
    g = a.get("target")
    if not (isinstance(g, (int, float)) and g > 0):
        g = None
    return {"key": a.get("key"), "t": t, "sig": a.get("signalTime"), "sym": sym, "tf": tf,
            "dir": "做多" if a.get("action") == "buy" else "做空",
            "strategy": a.get("strategy", ""), "e": float(e), "s": float(s),
            "g": float(g) if g else None, "out": "—", "R": None}


def mark_dups(led):
    """標記重複訊號，不刪除。

    同一根 K（signalTime）、同標的、同方向、同策略層、同止損 ＝ 同一個訊號。
    實測 2026-11/12 的 KV 有 10 組這種重複，成因是 TradingView 上同一支指標
    掛了新舊兩個 alert（舊版不帶 target）。兩個都進 KV，統計就把同一筆算兩次。

    作法刻意是「標記」而不是「丟掉」：
    - 紀錄簿保留全部，隨時可以稽核是誰跟誰重複；
    - 只有統計把 dup 排除；
    - 留下的那一筆取**有 target 的**（新版 alert），因為它才是現行 Pine 的行為。
      都有或都沒有 target 時，取 key 排序最小的那一筆，確保每次執行結果一樣。

    回傳 (重複組數, 被標記的筆數)。
    """
    groups = collections.defaultdict(list)
    for r in led:
        # 舊紀錄沒有 sig 欄位，退回用 t（同一分鐘收到）當分組依據
        groups[(r.get("sig") or r["t"], r["sym"], r["dir"],
                r["strategy"], round(r["s"], 10))].append(r)
    ngroup = nmark = 0
    for rows in groups.values():
        for r in rows:
            r["dup"] = False
        if len(rows) < 2:
            continue
        ngroup += 1
        keep = sorted(rows, key=lambda r: (r["g"] is None, str(r.get("key") or "")))[0]
        for r in rows:
            if r is not keep:
                r["dup"] = True
                r["dup_of"] = keep.get("key")
                nmark += 1
    return ngroup, nmark


def settle(r, bars, cost_pct):
    want = int(dt.datetime.strptime(r["t"], "%Y-%m-%d %H:%M")
               .replace(tzinfo=TZ8).timestamp() * 1000)
    lo, hi, idx = 0, len(bars) - 1, None
    while lo <= hi:
        m = (lo + hi) // 2
        if bars[m][0] <= want:
            idx = m
            lo = m + 1
        else:
            hi = m - 1
    if idx is None:
        return None
    e, s = r["e"], r["s"]
    long = r["dir"] == "做多"
    risk = abs(e - s)
    if risk <= 0:
        return ("止損距離為零", 0.0)
    g = r["g"] if r["g"] else (e + risk * RR_FALLBACK if long else e - risk * RR_FALLBACK)
    cost = e * cost_pct
    after = bars[idx + 1: idx + 1 + HOLD]
    for b in after:
        hit_s = (b[3] <= s) if long else (b[2] >= s)
        hit_g = (b[2] >= g) if long else (b[3] <= g)
        if hit_s:
            return ("停損", -1.0)
        if hit_g:
            return ("觸及止盈", round((abs(g - e) - cost) / (risk + cost), 3))
    if len(after) >= HOLD:
        c = after[-1][4]
        realized = (c - e) if long else (e - c)
        return ("時間出場", round((realized - cost) / (risk + cost), 3))
    return None          # 還沒走完，下次再結算


def main():
    ap, adir, pdir = sys.argv[1], sys.argv[2], sys.argv[3]
    args = sys.argv[4:]
    cost = float(args[args.index("--cost") + 1] if "--cost" in args else 0.0012)
    os.makedirs(pdir, exist_ok=True)
    lpath = os.path.join(pdir, "ledger.json")

    raw = json.load(open(ap, encoding="utf-8"))
    alerts = raw.get("alerts", raw) if isinstance(raw, dict) else raw
    led = json.load(open(lpath, encoding="utf-8")) if os.path.exists(lpath) else []
    seen = {r.get("key") for r in led if r.get("key")}
    added = 0
    for a in alerts:
        if a.get("key") in seen:
            continue
        n = norm(a)
        if n:
            led.append(n)
            seen.add(n["key"])
            added += 1

    cache, done = {}, 0
    for r in led:
        if r["out"] != "—":
            continue
        if r["sym"] not in cache:
            cache[r["sym"]] = load15(adir, r["sym"])
        bars = cache[r["sym"]]
        if bars is None:
            continue
        res = settle(r, bars, cost)
        if res:
            r["out"], r["R"] = res
            done += 1

    ngroup, nmark = mark_dups(led)

    led.sort(key=lambda r: (r["t"], r["sym"]))
    json.dump(led, open(lpath, "w"), ensure_ascii=False, indent=1)
    print(f"新增 {added} 筆、本次結算 {done} 筆、紀錄簿共 {len(led)} 筆", file=sys.stderr)
    print(f"去重：{ngroup} 組重複、標記 {nmark} 筆，統計採用 {len(led)-nmark} 筆",
          file=sys.stderr)

    cl = [r for r in led if r["R"] is not None and not r.get("dup")]
    uniq = [r for r in led if not r.get("dup")]
    lines = ["# 紙上前向測試", "",
             f"更新：{dt.datetime.now(TZ8):%Y-%m-%d %H:%M} UTC+8",
             f"成本：來回 {cost*100:.2f}%　持有上限：{HOLD} 根 15m（24 小時）", "",
             f"- 累積訊號 **{len(uniq)}** 筆，已結算 **{len(cl)}** 筆，"
             f"在途 {len(uniq)-len(cl)} 筆"]
    if nmark:
        lines += [f"- 另有 {nmark} 筆重複訊號（{ngroup} 組）已標記排除，"
                  "成因是同一支指標掛了新舊兩個 TradingView alert；"
                  "紀錄簿仍保留，欄位 `dup`"]
    if cl:
        R = [r["R"] for r in cl]
        w = sum(1 for x in R if x > 0)
        lines += [f"- 勝率 **{w/len(R)*100:.1f}%**　累積 **{sum(R):+.1f}R**　"
                  f"平均 **{sum(R)/len(R):+.3f}R**"]
        days = len({r["t"][:10] for r in uniq})
        lines += [f"- 涵蓋 {days} 天，平均每天 {len(uniq)/max(days,1):.1f} 筆", ""]
        for name, key in (("策略層", lambda x: x["strategy"]),
                          ("圖表週期", lambda x: x.get("tf") or "未知"),
                          ("標的", lambda x: x["sym"]),
                          ("方向", lambda x: x["dir"])):
            g = collections.defaultdict(list)
            for r in cl:
                g[key(r)].append(r["R"])
            lines += [f"## 按{name}", "",
                      "| | 筆數 | 勝率 | 累積R | 平均R |", "|---|---|---|---|---|"]
            for k in sorted(g, key=lambda z: -len(g[z])):
                v = g[k]
                ww = sum(1 for x in v if x > 0)
                lines.append(f"| {k} | {len(v)} | {ww/len(v)*100:.0f}% | "
                             f"{sum(v):+.1f}R | {sum(v)/len(v):+.3f}R |")
            lines.append("")
        need = statistics.median([(1 + cost / (abs(r["e"] - r["s"]) / r["e"]))
                                  / (1 + (abs(r["g"] - r["e"]) / abs(r["e"] - r["s"])
                                          if r["g"] else RR_FALLBACK))
                                  for r in cl])
        lines += ["## 實際 vs 需要", "",
                  f"- 實際勝率 **{w/len(R)*100:.1f}%**",
                  f"- 需要勝率（中位，每筆依自己的止損距離與 RR 算）**{need*100:.1f}%**", ""]
    lines += ["---", "", "**這是紙上測試，沒有真實下單。**",
              "樣本未達 100 筆已結算交易之前，不對有效性下任何結論。"]
    open(os.path.join(pdir, "summary.md"), "w").write("\n".join(lines) + "\n")
    print(f"寫出 {lpath} 與 {os.path.join(pdir,'summary.md')}", file=sys.stderr)


if __name__ == "__main__":
    main()
