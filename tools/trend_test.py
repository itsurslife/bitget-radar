#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
順勢短單測試  v1.0 — 預先登記版

====================  預先登記（跑之前寫下，不准事後改）  ====================

**要測的假設**
Curtis 想做的：順勢、短持有、一天 3–5 單、RR 0.5–0.7。
把它寫成可檢驗的規則：在 4H 趨勢方向上，用 15m 的突破進場，ATR 停損，固定 RR 止盈。

**規則定義（固定，不掃參數）**
- 趨勢：用 15m 聚合出 4H，取「最後一根已收盤 4H」的收盤 vs 該序列的 EMA200。
  收盤 > EMA200 → 只做多；< → 只做空。（沿用 Pine 的 validatedBullBias 定義）
- 進場：15m 收盤突破前 N 根的最高（做多）／最低（做空）。
- 停損：進場 ∓ k × ATR14(15m)。**用 ATR 而不是擺動點** —— 這是先前診斷出
  「停損距離綁在推進段長度上」那個結構問題的解法。
- 止盈：進場 ± RR × (k × ATR14)。
- 持有上限 H 根 15m，走完以收盤結算。
- 同一標的同時只有一筆部位（不重疊），否則交易不獨立、筆數虛增。
- 成本：來回 0.12%（OKX taker 約 0.06% 單邊），在 R 裡扣除。
  R = (已實現 − 成本) / (風險 + 成本)，所以停損恰為 −1.00R。
- 同一根 15m 同時觸及止損與止盈 → **一律算止損**（保守，與紀錄簿同口徑）。

**要掃的格子（只有 10 格，刻意少）**
  N = 16（4 小時）         ← 固定，不掃
  k = 1.0, 2.0
  RR = 0.5, 0.7, 1.0, 1.5, 2.0
  H = 48（12 小時）        ← 固定，不掃
→ 2 × 5 = 10 格。測 10 格代表最好那格**一定**偏樂觀，所以必須有樣本外。

**資料切分（先切好，樣本外在通過樣本內之前不准看）**
  樣本內：2024-08-20 → 2026-03-31
  樣本外：2026-04-01 → 2026-12-07
  標的：BTCUSDT、ETHUSDT（只有這兩支有 2.3 年的 15m）

**判準（先寫死）**
樣本內要同時滿足三條才有資格進樣本外：
  1. 平均 R > 0（扣完成本）
  2. 交易頻率 ≥ 0.5 筆/天（Curtis 要 3–5 筆/天，低於 0.5 就不是他要的東西）
  3. 筆數 ≥ 200（否則平均值沒意義）
通過的格子裡取平均 R 最高那一格，**只拿那一格**去跑樣本外。
樣本外若平均 R ≤ 0 → **結論是這個方向沒有優勢，停止**，不准回頭換格子。

**如果樣本內沒有任何一格通過** → 結論同樣是停止。不放寬判準、不加參數。

============================================================================

用法：
  python3 tools/trend_test.py ARCHIVE_DIR [--phase is|oos] [--cell k,RR] [--out x.json]
"""
import sys, os, csv, json, collections, statistics
import datetime as dt

TZ8 = dt.timezone(dt.timedelta(hours=8))
STEP15 = 900_000
STEP4H = 14_400_000
COST = 0.0012          # OKX 來回
N_BREAK = 16           # 固定
HOLD = 48              # 固定
GRID_K = [1.0, 2.0]
GRID_RR = [0.5, 0.7, 1.0, 1.5, 2.0]
IS_END = "2026-03-31"
OOS_START = "2026-04-01"
MIN_TRADES, MIN_PER_DAY = 200, 0.5


def load15(adir, sym):
    p = os.path.join(adir, f"{sym}_15m.csv")
    R = []
    for r in csv.reader(open(p)):
        if r and r[0].strip().isdigit():
            R.append([int(r[0])] + [float(x) for x in r[1:6]])
    R.sort()
    return R


def ema(v, n):
    k = 2 / (n + 1)
    out = [None] * len(v)
    e = None
    for i, x in enumerate(v):
        if i < n - 1:
            continue
        e = sum(v[:n]) / n if e is None else x * k + e * (1 - k)
        out[i] = e
    return out


def atr15(R, n=14):
    tr = [R[0][2] - R[0][3]]
    for i in range(1, len(R)):
        h, l, pc = R[i][2], R[i][3], R[i - 1][4]
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    out = [None] * len(R)
    a = None
    for i in range(len(tr)):
        if i < n - 1:
            continue
        a = sum(tr[:n]) / n if a is None else (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def build_trend(R):
    """用 15m 聚合 4H，算 4H EMA200，再把『最後一根已收盤 4H 的趨勢』映射回每根 15m。"""
    buck = collections.OrderedDict()
    for r in R:
        b = (r[0] // STEP4H) * STEP4H
        if b not in buck:
            buck[b] = [r[0], r[1], r[2], r[3], r[4]]
        else:
            x = buck[b]
            x[2] = max(x[2], r[2])
            x[3] = min(x[3], r[3])
            x[4] = r[4]
    keys = list(buck)
    closes = [buck[k][4] for k in keys]
    e = ema(closes, 200)
    # 第 j 根 4H 收盤時間 = keys[j] + STEP4H；在那之後的 15m 才能用它
    trend_at = {}
    for j, k in enumerate(keys):
        if e[j] is None:
            continue
        trend_at[k + STEP4H] = 1 if closes[j] > e[j] else -1
    bounds = sorted(trend_at)
    out = [None] * len(R)
    bi = 0
    cur = None
    for i, r in enumerate(R):
        while bi < len(bounds) and bounds[bi] <= r[0]:
            cur = trend_at[bounds[bi]]
            bi += 1
        out[i] = cur
    return out


def run(R, trend, A, k, rr, lo_ms, hi_ms):
    trades = []
    i = N_BREAK
    while i < len(R) - 1:
        r = R[i]
        if r[0] < lo_ms or r[0] > hi_ms:
            i += 1
            continue
        t, a = trend[i], A[i]
        if t is None or a is None or a <= 0:
            i += 1
            continue
        win = R[i - N_BREAK:i]
        brk_up = r[4] > max(x[2] for x in win)
        brk_dn = r[4] < min(x[3] for x in win)
        long = t > 0 and brk_up
        short = t < 0 and brk_dn
        if not (long or short):
            i += 1
            continue
        e = r[4]
        risk = k * a
        s = e - risk if long else e + risk
        g = e + rr * risk if long else e - rr * risk
        cost = e * COST
        out, Rv, nb = "時間出場", None, 0
        for j in range(i + 1, min(i + 1 + HOLD, len(R))):
            b = R[j]
            hit_s = (b[3] <= s) if long else (b[2] >= s)
            hit_g = (b[2] >= g) if long else (b[3] <= g)
            nb = j - i
            if hit_s:
                out, Rv = "停損", -1.0
                break
            if hit_g:
                out, Rv = "觸及止盈", (rr * risk - cost) / (risk + cost)
                break
        if Rv is None:
            j = min(i + HOLD, len(R) - 1)
            c = R[j][4]
            nb = j - i
            Rv = (((c - e) if long else (e - c)) - cost) / (risk + cost)
        trades.append({"ts": r[0], "dir": "做多" if long else "做空",
                       "e": e, "s": s, "g": g, "out": out, "R": round(Rv, 4), "bars": nb})
        i += nb + 1          # 同標的不重疊
    return trades


def ms(datestr, end=False):
    d = dt.datetime.strptime(datestr, "%Y-%m-%d").replace(tzinfo=TZ8)
    if end:
        d += dt.timedelta(days=1)
    return int(d.timestamp() * 1000)


def main():
    adir = sys.argv[1]
    args = sys.argv[2:]
    def opt(n, d):
        return args[args.index(n) + 1] if n in args else d
    phase = opt("--phase", "is")
    cell = opt("--cell", "")
    outp = opt("--out", "")
    syms = ["BTCUSDT", "ETHUSDT"]

    data = {}
    for s in syms:
        R = load15(adir, s)
        data[s] = (R, build_trend(R), atr15(R))
        print(f"{s}: 15m {len(R)} 根 "
              f"{dt.datetime.fromtimestamp(R[0][0]/1000,TZ8):%Y-%m-%d} → "
              f"{dt.datetime.fromtimestamp(R[-1][0]/1000,TZ8):%Y-%m-%d}", file=sys.stderr)

    if phase == "is":
        lo, hi = data[syms[0]][0][0][0], ms(IS_END, True)
        label = f"樣本內 ~{IS_END}"
        cells = [(k, rr) for k in GRID_K for rr in GRID_RR]
    else:
        lo, hi = ms(OOS_START), data[syms[0]][0][-1][0]
        label = f"樣本外 {OOS_START}~"
        kk, rr = cell.split(",")
        cells = [(float(kk), float(rr))]

    days = (hi - lo) / 86_400_000
    print(f"\n{'='*74}")
    print(f"{label}　{days:.0f} 天　成本 {COST*100:.2f}% 來回　"
          f"N={N_BREAK}（4h 突破）　H={HOLD}（12h 上限）")
    print(f"{'='*74}")
    print(f"{'k×ATR':>7}{'RR':>6}{'筆數':>7}{'筆/天':>7}{'勝率':>7}"
          f"{'累積R':>10}{'平均R':>9}{'需要勝率':>10}{'合格':>6}")

    res = {}
    for k, rr in cells:
        allt = []
        for s in syms:
            R, tr, A = data[s]
            allt += run(R, tr, A, k, rr, lo, hi)
        if not allt:
            continue
        Rv = [t["R"] for t in allt]
        w = sum(1 for x in Rv if x > 0)
        per = len(allt) / days
        mean = sum(Rv) / len(Rv)
        # 需要勝率：每筆依自己的止損距離算，取中位
        need = statistics.median(
            [(1 + COST / (abs(t["e"] - t["s"]) / t["e"])) / (1 + rr) for t in allt])
        ok = mean > 0 and per >= MIN_PER_DAY and len(allt) >= MIN_TRADES
        res[(k, rr)] = {"n": len(allt), "per_day": per, "wr": w / len(Rv),
                        "sum": sum(Rv), "mean": mean, "need": need, "pass": ok,
                        "trades": allt}
        print(f"{k:>7.1f}{rr:>6.1f}{len(allt):>7}{per:>7.2f}{w/len(Rv)*100:>6.0f}%"
              f"{sum(Rv):>+10.1f}{mean:>+9.3f}{need*100:>9.0f}%{'  ✓' if ok else '  ✗':>6}")

    if phase == "is":
        good = {c: v for c, v in res.items() if v["pass"]}
        print()
        if not good:
            print(">>> 樣本內沒有任何一格通過三條判準。")
            print(">>> 依預先登記：**結論是這個方向沒有優勢，停止。**")
            print(">>> 不放寬判準、不加參數、不換定義。")
        else:
            best = max(good, key=lambda c: good[c]["mean"])
            print(f">>> 通過 {len(good)} 格，平均 R 最高：k={best[0]}、RR={best[1]}"
                  f"（平均 {good[best]['mean']:+.3f}R、{good[best]['n']} 筆）")
            print(f">>> 下一步只跑這一格的樣本外：")
            print(f"    python3 tools/trend_test.py {adir} --phase oos "
                  f"--cell {best[0]},{best[1]}")
    else:
        v = list(res.values())[0]
        print()
        print(f">>> 樣本外平均 {v['mean']:+.3f}R")
        if v["mean"] > 0:
            print(">>> 樣本外為正 —— 這個方向**初步**撐住了。仍需紙上前向測試確認。")
        else:
            print(">>> 樣本外 ≤ 0 → 依預先登記：**這個方向沒有優勢，停止。**")

    if outp:
        json.dump({f"k{k}_rr{rr}": {x: y for x, y in v.items() if x != "trades"}
                   for (k, rr), v in res.items()}, open(outp, "w"),
                  ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
