#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram 訊號回放  v1.0 — 用 15m 歷史把每一筆推播走一遍，算出實際勝率。

用法：
  python3 tools/replay_telegram.py SIGNALS.json ARCHIVE_DIR
        [--hold 96,192,288] [--rr 0.9,1.5,2.0] [--cost 0.0016] [--out out.json]

成交與結算口徑（刻意寫明，因為每一條都會影響結果）
--------------------------------------------------
- **進場**：訊號訊息裡的「進場價」，也就是 Pine 觸發那根 15m 的收盤。
  回放從**下一根 15m 開始**往前走 —— 不能在已經收掉的那根裡面成交。
- **出場**：先碰到停損記 −1R，先碰到止盈記該單淨 RR。
  多單：低點 ≤ 止損 ＝ 停損、高點 ≥ 止盈 ＝ 止盈；空單反之。
- **同一根 15m 同時碰到兩邊，一律算停損。** 15m 資料看不出誰先到，這是保守假設。
- **持有上限**：`--hold` 根 15m（96 ＝ 24 小時）。走完沒碰到任一邊，以最後一根收盤結算。
- **成本**：來回 `--cost`（預設 0.16%），在 R 裡扣除。
  R = (已實現價差 − 成本) / (風險 + 成本)，所以停損剛好是 −1.00R。
- **68% 的訊號沒有止盈價**（TradingView 舊 alert 沒帶 target 欄位）。
  那些用 `止損距離 × RR` 重建 —— 這正是現行 Pine 的算法（`tpRRLayers12 = 0.9`）。
  報表會把「原本就有止盈」與「重建止盈」分開列，不混在一起下結論。
- `--rr` 可以一次試多個：同一批訊號、同樣的進場與停損，只改止盈距離，
  看「如果當初 RR 設成 1.5 或 2.0 會怎樣」。**這是在同一段資料上換參數，
  屬於樣本內測試，只能用來看方向有沒有優勢，不能當成驗證。**

自我檢查
--------
訊號時間取自 Telegram 匯出的 date（匯出機器的本地時間，Curtis 是 UTC+8）。
本支會把訊息裡的「進場價」跟那根 15m 的收盤對一次 —— 對不上就是時區或對齊有問題，
會印出偏差統計並在差太多時中止（exit 4）。
"""
import sys, os, csv, json, statistics, collections
import datetime as dt

TZ8 = dt.timezone(dt.timedelta(hours=8))
STEP = 900_000  # 15m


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


def t_ms(s):
    return int(dt.datetime.strptime(s, "%Y-%m-%d %H:%M")
               .replace(tzinfo=TZ8).timestamp() * 1000)


def simulate(sig, bars, idx, hold, rr, cost_pct):
    """回傳 (out, R, 走了幾根)。idx 是「訊號那根」在 bars 裡的位置。"""
    e = sig["e"]
    s = sig["s"]
    long = sig["dir"] == "做多"
    risk = abs(e - s)
    if risk <= 0:
        return "止損距離為零", None, 0
    # 止盈：原本有就用原本的；沒有就用 止損距離 × rr 重建
    g = sig["g"]
    reconstructed = g is None
    if reconstructed:
        g = e + risk * rr if long else e - risk * rr
    cost = e * cost_pct
    after = bars[idx + 1: idx + 1 + hold]      # 從下一根開始
    if not after:
        return "資料不足", None, 0
    for k, b in enumerate(after):
        hi, lo = b[2], b[3]
        hit_s = (lo <= s) if long else (hi >= s)
        hit_g = (hi >= g) if long else (lo <= g)
        if hit_s:
            return "停損", -1.0, k + 1
        if hit_g:
            realized = abs(g - e)
            return "觸及止盈", round((realized - cost) / (risk + cost), 3), k + 1
    c = after[-1][4]
    realized = (c - e) if long else (e - c)
    return "時間出場", round((realized - cost) / (risk + cost), 3), len(after)


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    sigpath, adir = sys.argv[1], sys.argv[2]
    args = sys.argv[3:]

    def opt(n, d):
        return args[args.index(n) + 1] if n in args else d
    holds = [int(x) for x in opt("--hold", "96,192,288").split(",")]
    rrs = [float(x) for x in opt("--rr", "0.9").split(",")]
    cost_pct = float(opt("--cost", "0.0016"))
    outp = opt("--out", "")

    sigs = json.load(open(sigpath, encoding="utf-8"))
    cache, missing = {}, collections.Counter()
    aligned, devs, placed = [], [], 0

    for sg in sigs:
        sym = sg["sym"]
        if sym not in cache:
            cache[sym] = load15(adir, sym)
        bars = cache[sym]
        if bars is None:
            missing[sym] += 1
            continue
        if sg["e"] is None or sg["s"] is None:
            missing[f"{sym}(缺進場或止損)"] += 1
            continue
        want = t_ms(sg["t"])
        # 訊號那根 = 開盤時間最接近且不晚於訊號時間的那根
        lo, hi = 0, len(bars) - 1
        idx = None
        while lo <= hi:
            mid = (lo + hi) // 2
            if bars[mid][0] <= want:
                idx = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if idx is None or idx + 2 >= len(bars):
            missing[f"{sym}(超出資料範圍)"] += 1
            continue
        # 自我檢查：訊息裡的進場價 vs 那根的收盤
        dev = abs(bars[idx][4] - sg["e"]) / sg["e"] * 100
        devs.append(dev)
        aligned.append((sg, bars, idx))
        placed += 1

    print(f"訊號 {len(sigs)} 筆，可回放 {placed} 筆")
    if missing:
        print("  略過：" + "、".join(f"{k} {v}" for k, v in missing.most_common()))
    if not placed:
        sys.exit("沒有可回放的訊號")

    devs.sort()
    med = statistics.median(devs)
    p90 = devs[int(len(devs) * 0.9)]
    print(f"\n=== 對齊自我檢查（訊息進場價 vs 該根 15m 收盤）===")
    print(f"  偏差 中位 {med:.4f}%　90 分位 {p90:.4f}%　最大 {max(devs):.4f}%")
    if med > 0.5:
        print("✗ 中位偏差 >0.5%，時區或對齊有問題，中止。")
        sys.exit(4)
    print("  ✓ 對齊正常（訊號時間解讀為 UTC+8）")

    results = {}
    for hold in holds:
        for rr in rrs:
            rows = []
            for sg, bars, idx in aligned:
                out, R, nb = simulate(sg, bars, idx, hold, rr, cost_pct)
                if R is None:
                    continue
                rows.append({**sg, "_out": out, "_R": R, "_bars": nb,
                             "_recon": sg["g"] is None})
            results[(hold, rr)] = rows

    report(results, holds, rrs, cost_pct)
    if outp:
        json.dump({f"hold{h}_rr{r}": v for (h, r), v in results.items()},
                  open(outp, "w"), ensure_ascii=False, indent=1)
        print(f"\n寫出 {outp}")


def report(results, holds, rrs, cost_pct):
    base = results[(holds[0], rrs[0])]
    print(f"\n{'='*70}")
    print(f"回放結果　成本 {cost_pct*100:.2f}% 來回")
    print("="*70)

    print(f"\n{'持有上限':>9}{'RR':>6}{'筆數':>6}{'勝率':>7}{'累積R':>9}{'平均R':>8}"
          f"{'停損':>6}{'止盈':>6}{'時間':>6}")
    for h in holds:
        for r in rrs:
            v = results[(h, r)]
            R = [x["_R"] for x in v]
            w = sum(1 for x in R if x > 0)
            oc = collections.Counter(x["_out"] for x in v)
            print(f"{h:>6}根{h/4:>3.0f}h"[:9].rjust(9) +
                  f"{r:>6.1f}{len(v):>6}{w/len(R)*100:>6.0f}%{sum(R):>+9.1f}"
                  f"{sum(R)/len(R):>+8.3f}{oc['停損']:>6}{oc['觸及止盈']:>6}"
                  f"{oc['時間出場']:>6}")

    print("\n--- 原本就有止盈 vs 重建止盈（持有上限 "
          f"{holds[0]} 根、RR {rrs[0]}）---")
    for lab, sel in (("原本有止盈", lambda x: not x["_recon"]),
                     ("重建止盈", lambda x: x["_recon"])):
        v = [x for x in base if sel(x)]
        if not v:
            continue
        R = [x["_R"] for x in v]
        w = sum(1 for x in R if x > 0)
        print(f"  {lab:<10} n={len(v):>4}  勝率 {w/len(R)*100:>4.0f}%  "
              f"累積 {sum(R):>+7.1f}R  平均 {sum(R)/len(R):>+.3f}R")

    for name, key in (("標的", lambda x: x["sym"]),
                      ("策略層", lambda x: x["_strategy"]),
                      ("方向", lambda x: x["dir"])):
        print(f"\n--- 按{name}（持有上限 {holds[0]} 根、RR {rrs[0]}）---")
        g = collections.defaultdict(list)
        for x in base:
            g[key(x)].append(x["_R"])
        for k in sorted(g, key=lambda z: -len(g[z])):
            R = g[k]
            w = sum(1 for y in R if y > 0)
            print(f"  {str(k):<34} n={len(R):>4}  勝率 {w/len(R)*100:>4.0f}%  "
                  f"累積 {sum(R):>+7.1f}R  平均 {sum(R)/len(R):>+.3f}R")

    # 損益兩平勝率對照
    print(f"\n--- 實際勝率 vs 需要的勝率（RR {rrs[0]}、成本 {cost_pct*100:.2f}%）---")
    need = []
    for x in base:
        sp = abs(x["e"] - x["s"]) / x["e"]
        c = cost_pct / sp
        need.append((1 + c) / (1 + rrs[0]))
    R = [x["_R"] for x in base]
    actual = sum(1 for y in R if y > 0) / len(R)
    print(f"  實際勝率 {actual*100:.1f}%")
    print(f"  需要勝率 中位 {statistics.median(need)*100:.1f}%"
          f"　（每筆依自己的止損距離算）")
    short = sum(1 for n in need if n > actual)
    print(f"  需要勝率高於實際勝率的訊號：{short}/{len(need)} = {short/len(need)*100:.0f}%")


if __name__ == "__main__":
    main()
