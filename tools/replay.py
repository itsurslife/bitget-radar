#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
判定回放器  v1.0 — 用歷史 4H 逐個決策點重跑現成的 verdict.py。

目的只有一個：把樣本從「活體紀錄簿累積的速度」解放出來。活體以每週 1–2 張的速度
累積，要走到階段四的 100 筆已結束交易還要一年以上；回放可以在一次執行裡把
歸檔涵蓋的整段歷史跑完。

**這支不做任何判定。** 它不重寫、不簡化、不「優化」判定邏輯：
- 方向層／環境層／反轉警示／閘門／下單參數 → 以 subprocess 呼叫 tools/verdict.py，吃它的 JSON。
- 成交／持倉／結算／重複單 → 直接 import tools/ledger.py，用它的 simulate() 與 append()。
所以口徑不可能跟活體漂移；verdict.py 或 ledger.py 改了，回放結果跟著改。

用法：
  python3 tools/replay.py ARCHIVE_DIR [--sym BTCUSDT,ETHUSDT] [--cadence sched|all]
                          [--equity 10000] [--out replay.json]

--cadence sched（預設）只在「收盤時間為 UTC+8 08:00 / 20:00」的 4H 根上判定，
  對應活體排程的兩個決策點，是跟紀錄簿對帳用的。
--cadence all 在每一根 4H 收盤都判定（每天 6 次）。注意：看得更勤**不會**產生更多
  獨立交易 —— 獨立交易的數量由市場多久給一個新的推進段決定，不是由檢查頻率決定。
  all 的價值是把「同一張單在不同時點會不會被判出來」也納入，不是放大樣本。

決策點時間刻意取「該根收盤 + 25 分鐘」，複製活體排程 08:25 / 20:25 的偏移，
這樣 ledger.simulate() 的掛單窗起點（b[0] >= t0，排除當下正在形成的那根）與活體一致。
"""
import sys, os, csv, json, subprocess, tempfile, collections, statistics
import datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ledger as L  # noqa: E402  —— 直接用它的 simulate/append，保證口徑一致

# 空間閘門是逐支校準的。verdict_tradfi.py 明文寫著「未校準的標的不准用別人的門檻」，
# 所以標的只能走它自己那支腳本，而且只有下面這 5 支有校準值。
TRADFI = {"CLUSDT", "NATGASUSDT", "MUUSDT"}      # → verdict_tradfi.py，日線最低 154 根
CRYPTO = {"BTCUSDT", "ETHUSDT"}                  # → verdict.py，日線最低 260 根

STEP_4H = 14_400_000
STEP_1D = 86_400_000
OFFSET_MIN = 25
TZ8 = dt.timezone(dt.timedelta(hours=8))
REV = {v: k for k, v in L.SYM.items()}  # BTCUSDT -> BTC


def read(p, n=6):
    out = []
    for r in csv.reader(open(p)):
        r = [x.strip() for x in r if x.strip() != ""]
        if len(r) < n or not r[0].isdigit():
            continue
        out.append([int(r[0])] + [float(x) for x in r[1:n]])
    out.sort()
    return out


def t8(ms):
    return dt.datetime.fromtimestamp(ms / 1000, TZ8)


def main():
    adir = sys.argv[1]
    args = sys.argv[2:]
    def opt(name, dflt):
        return args[args.index(name) + 1] if name in args else dflt
    syms = opt("--sym", "BTCUSDT,ETHUSDT").split(",")
    cadence = opt("--cadence", "sched")
    equity = opt("--equity", "10000")
    # 日線只餵最後 N 根。預設 0 = 全餵。
    # 為什麼需要這個開關：verdict.py 的 ema() 用「前 n 根 SMA 當種子再遞推」，
    # EMA200 的種子影響在 41 根之後還剩約 e^-0.4 ≈ 0.67，不會收斂掉。
    # 所以餵 461 根與餵 420 根會得到不同的 EMA200 → 環境層（順風/逆風）在臨界點上會翻。
    # 活體排程讀的滾動檔是 420 根，要跟紀錄簿逐欄對帳就設 --dmax 420。
    dmax = int(opt("--dmax", "0"))
    outpath = opt("--out", os.path.join(adir, "replay.json"))

    rows_all = []
    tmp = tempfile.mkdtemp(prefix="replay-")

    for sym in syms:
        if sym not in TRADFI and sym not in CRYPTO:
            print(f"{sym}: 沒有校準過的空間閘門，依 verdict_tradfi.py 的守則跳過"
                  "（未校準的標的不准用別人的門檻）", file=sys.stderr)
            continue
        D = read(os.path.join(adir, f"{sym}_1D.csv"))
        H = read(os.path.join(adir, f"{sym}_4H.csv"), 5)
        print(f"{sym}: 日線 {len(D)} 根、4H {len(H)} 根  "
              f"({t8(H[0][0]):%Y-%m-%d %H:%M} → {t8(H[-1][0]):%Y-%m-%d %H:%M})", file=sys.stderr)
        skipped = collections.Counter()

        for i in range(len(H)):
            close_ms = H[i][0] + STEP_4H
            hh = t8(close_ms).hour
            if cadence == "sched" and hh not in (8, 20):
                continue
            dec_ms = close_ms + OFFSET_MIN * 60_000
            sess = "day" if 6 <= t8(dec_ms).hour < 14 else "night"

            h4 = H[: i + 1]
            if len(h4) < 100:
                skipped["4H 不足 100 根"] += 1
                continue
            # 日線只能用「在這個決策點之前已收盤」的
            dd = [r for r in D if r[0] + STEP_1D <= close_ms]
            if dmax:
                dd = dd[-dmax:]
            need_d = 154 if sym in TRADFI else 260
            if len(dd) < need_d:
                skipped[f"日線不足 {need_d} 根"] += 1
                continue

            fC = os.path.join(tmp, "c.csv")
            fD = os.path.join(tmp, "d.csv")
            fH = os.path.join(tmp, "h.csv")
            with open(fC, "w") as f:
                for r in dd:
                    f.write(f"{r[0]},{r[4]}\n")
            with open(fD, "w") as f:
                for r in dd:
                    f.write(",".join(str(x) for x in r) + "\n")
            with open(fH, "w") as f:
                for r in h4:
                    f.write(",".join(str(x) for x in r) + "\n")

            if sym in TRADFI:
                cmd = [sys.executable, os.path.join(HERE, "verdict_tradfi.py"),
                       sym, fD, fH, sess, equity]        # tradfi 版不吃 close 檔
            else:
                cmd = [sys.executable, os.path.join(HERE, "verdict.py"),
                       sym, fC, fD, fH, sess, equity]
            p = subprocess.run(cmd, capture_output=True, text=True)
            if p.returncode != 0:
                skipped["verdict.py 非零退出"] += 1
                continue
            v = json.loads(p.stdout)
            o = v.get("order") or {}
            g = v.get("gates") or {}
            ordered = v["verdict"].startswith("下單")
            rows_all.append({
                "t": t8(dec_ms).strftime("%Y-%m-%d %H:%M"),
                "sym": REV.get(sym, sym), "sess": sess,
                "sc": v.get("direction_layer", {}).get("合計"),
                "dir": v.get("direction_layer", {}).get("結果", "—"),
                "env": v.get("environment", {}).get("結果", "—"),
                "veto": ("禁多" if v.get("reversal_warning", {}).get("禁止做多")
                         else "禁空" if v.get("reversal_warning", {}).get("禁止做空") else "—"),
                "v": v["verdict"],
                "e": o.get("進場") if ordered else None,
                "s": o.get("停損") if ordered else None,
                "g": o.get("目標") if ordered else None,
                "rr": o.get("淨RR") if ordered else None,
                "out": "—", "R": None, "dup": None, "rep": None,
                "_style": o.get("型態"), "_gates": g,
                "_need": o.get("淨1.5需漲%"), "_room": o.get("視窗上限%"),
                "_already": (v.get("leg") or {}).get("是否已回踩到位"),
            })
        for k, n in skipped.items():
            print(f"  略過 {n} 個決策點：{k}", file=sys.stderr)

    rows_all.sort(key=lambda r: (r["t"], r["sym"]))
    print(f"共產生 {len(rows_all)} 個決策點", file=sys.stderr)

    # 重複單：一筆一筆餵給 ledger.append，複製活體的增量行為
    acc = []
    for r in rows_all:
        acc = L.append(acc, [r], adir)

    # 結算：用 ledger.simulate（until=None → 有多少 4H 就算多少，不看牆上時鐘）
    cache = {}
    for r in acc:
        if not (L.is_order(r) and not r.get("dup")):
            continue
        bars = cache.setdefault(r["sym"], L.load_4h(adir, r["sym"]))
        st, o, R = L.simulate(r, bars)
        if st == "done":
            r["out"], r["R"] = o, R

    with open(outpath, "w") as f:
        json.dump(acc, f, ensure_ascii=False, indent=1)
    print(f"寫出 {outpath}", file=sys.stderr)
    report(acc, cadence)


def report(acc, cadence):
    n = len(acc)
    cat = collections.Counter()
    for r in acc:
        cat["下單列" if r["v"].startswith("下單")
            else "不判定" if r["v"].startswith("資料異常") else "空手"] += 1
    print("=" * 62)
    print(f"回放結果（cadence={cadence}）  決策點 {n}")
    for k, v in cat.most_common():
        print(f"  {k:6} {v:5}  {v / n * 100:5.1f}%")

    orders = [r for r in acc if L.is_order(r)]
    ded = [r for r in orders if not r.get("dup")]
    print(f"\n下單列 {len(orders)} → 去重後 {len(ded)}"
          f"（重複率 {0 if not orders else (1 - len(ded) / len(orders)) * 100:.0f}%）")

    oc = collections.Counter(r.get("out") or "—" for r in ded)
    print("\n結局分布：")
    for k, v in oc.most_common():
        print(f"  {k:12} {v:5}  {v / len(ded) * 100:5.1f}%")

    closed = [r for r in ded if r.get("R") is not None and "未成交" not in (r.get("out") or "")]
    settled = [r for r in ded if (r.get("out") or "—") != "—"]
    filled = [r for r in settled if "未成交" not in r["out"]]
    if settled:
        print(f"\n填單率：{len(filled)}/{len(settled)} = {len(filled) / len(settled) * 100:.0f}%")
    if not closed:
        print("\n沒有已結束交易")
        return
    tot = sum(r["R"] for r in closed)
    w = sum(1 for r in closed if r["R"] > 0)
    print(f"\n已結束交易 {len(closed)} 筆  累積 {tot:+.2f}R  "
          f"勝率 {w / len(closed) * 100:.0f}%  平均 {tot / len(closed):+.3f}R")
    s = sorted(r["R"] for r in closed)
    print(f"  去掉最好 1 筆 → {sum(s[:-1]):+.2f}R；去掉最好 3 筆 → {sum(s[:-3]):+.2f}R")

    def grp(name, keyfn, pool=closed):
        g = collections.defaultdict(list)
        for r in pool:
            g[keyfn(r)].append(r["R"])
        print(f"\n{name}：")
        for k in sorted(g, key=str):
            v = g[k]
            wn = sum(1 for x in v if x > 0)
            print(f"  {str(k):14} n={len(v):4}  勝{wn}/{len(v) - wn}  "
                  f"累積{sum(v):+8.2f}R  平均{sum(v) / len(v):+.3f}R")

    grp("按方向", lambda r: "做多" if "做多" in r["v"] else "做空")
    grp("按環境層", lambda r: r["env"])
    grp("按時段", lambda r: r["sess"])
    grp("按標的", lambda r: r["sym"])
    grp("按方向層強度", lambda r: f"|sc|={abs(r['sc'])}")

    fg = collections.defaultdict(lambda: [0, 0])
    for r in settled:
        k = "做多" if "做多" in r["v"] else "做空"
        fg[k][1] += 1
        if "未成交" not in r["out"]:
            fg[k][0] += 1
    print("\n填單率分組（方向）：")
    for k, (a, b) in sorted(fg.items()):
        print(f"  {k} {a}/{b} = {a / b * 100:.0f}%")


if __name__ == "__main__":
    main()
