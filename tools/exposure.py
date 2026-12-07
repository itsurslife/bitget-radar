#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
組合層級曝險監測  v1.0 — 只觀測，不擋單。

為什麼需要這支
--------------
`verdict.py` 逐標的算部位：逆風 0.5%、順風 1.0% 的帳戶風險。但它**不知道其他標的
此刻有沒有部位**。而方向層用的是 20 日極值 + 布林，大盤一動所有標的同時觸發 ——
所以「設計意圖每筆 1%」實際發生的是「一次同方向的大注」。

紀錄簿既有的「已有部位時只做管理，不新開」只防**同標的同限價**的重複單
（那是 ledger.py 的 dup），完全不防**不同標的同時開同方向**。這支就是來量那個缺口。

**這支不做判定，也不改判定。** 它只讀紀錄簿與 4H 資料，逐個決策點回報
「如果照這些單全下，帳戶的同方向總風險是多少」。要不要真的拿它擋單，是另一個決定。

用法
----
  python3 tools/exposure.py LEDGER.json DATA_DIR [--caps 2,3,4] [--out exposure.json]

  LEDGER.json  活體紀錄簿，或 replay.py 的輸出（欄位相同，兩者都吃）
  DATA_DIR     含 <SYM>_4H.csv 的目錄（data 分支或 archive/）
  --caps       反事實測算：假設當時有同方向總風險上限 X%，會擋掉哪些單
  --no-corr    不算相關性調整，只報名目加總

兩種口徑，都會報
----------------
- **名目加總**：同方向所有活著的單，風險% 直接相加。無任何模型假設。
- **相關性調整**：sqrt(w' ρ w)，ρ 用 DATA_DIR 裡同期 4H 報酬實測。
  完全相關時等於名目加總，完全不相關時等於 sqrt(Σw²)。
  這是標準的組合波動縮放，但**它是一個模型** —— 兩個數字分開看。

曝險的定義
----------
一張單從「決策點」算起就計入，直到它結束（停損／觸及目標／時間出場／48 根內未成交撤單）。
未成交的掛單也計入，因為風險上限要防的正是「它們同時成交」。
報表會把「已成交持倉」與「含未成交掛單」分開列。

口徑保證
--------
「這張單在某個時點還活著嗎」完全沿用 `ledger.py` 的 `simulate()`，
而且本支會對每一張單自我對帳：自己推出的 (out, R) 必須與 `simulate()` 逐筆相同，
不同就中止（exit 3）。所以曝險的時間區間不可能與紀錄簿的結算口徑漂移。
"""
import sys, os, json, csv, math, collections, statistics
import datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ledger as L  # noqa: E402

STEP = 14_400_000
TZ8 = dt.timezone(dt.timedelta(hours=8))
# verdict.py / verdict_tradfi.py 的 RISK_OK / RISK_HEAD
RISK_PCT = {"順風": 1.0, "逆風": 0.5}


def t8(ms):
    return dt.datetime.fromtimestamp(ms / 1000, TZ8)


def side_name(r):
    return "做多" if "做多" in r["v"] else "做空"


def lifespan(r, bars):
    """回傳 (起, 迄, out, R, 成交時間)。邏輯逐行對應 ledger.py 的 simulate()，
    只是多回傳時間區間。回傳後會與 simulate() 對帳。"""
    t0 = L.t_ms(r["t"])
    after = [b for b in bars if b[0] >= t0]
    d, e, s, g = L.side(r), r["e"], r["s"], r["g"]
    fill = None
    for k, b in enumerate(after[:L.FILL_BARS]):
        if (d > 0 and b[3] <= e) or (d < 0 and b[2] >= e):
            fill = k
            break
    if fill is None:
        if len(after) >= L.FILL_BARS:
            # 撤單：掛單窗最後一根收盤
            return t0, after[L.FILL_BARS - 1][0] + STEP, "未成交", 0.0, None
        return t0, None, None, None, None          # 窗還沒走完
    ft = after[fill][0] + STEP
    hold = after[fill:fill + L.HOLD_BARS]
    for b in hold:
        hit_t = (b[2] >= g) if d > 0 else (b[3] <= g)
        hit_s = (b[3] <= s) if d > 0 else (b[2] >= s)
        if hit_s:
            return t0, b[0] + STEP, "停損", -1.0, ft
        if hit_t:
            return t0, b[0] + STEP, "觸及目標", round(float(r["rr"]), 2), ft
    if len(hold) >= L.HOLD_BARS:
        c = hold[-1][4]
        risk, cost = abs(e - s), e * 0.0016
        return (t0, hold[-1][0] + STEP, "時間出場",
                round((d * (c - e) - cost) / (risk + cost), 2), ft)
    return t0, None, None, None, ft                # 持倉窗還沒走完


def load_corr(data, syms):
    """用 DATA_DIR 的 4H 收盤實測兩兩相關。取不到的標的相關性記 None。"""
    series = {}
    for s in syms:
        p = os.path.join(data, f"{L.SYM.get(s, s)}_4H.csv")
        if not os.path.exists(p):
            continue
        d = {}
        for r in csv.reader(open(p)):
            if r and r[0].strip().isdigit():
                d[int(r[0])] = float(r[4])
        series[s] = d
    if len(series) < 2:
        return {}, series
    common = sorted(set.intersection(*[set(v) for v in series.values()]))
    ret = {s: [math.log(series[s][b] / series[s][a])
               for a, b in zip(common, common[1:])] for s in series}
    out = {}
    for a in series:
        for b in series:
            if a == b:
                out[(a, b)] = 1.0
                continue
            x, y = ret[a], ret[b]
            mx, my = sum(x) / len(x), sum(y) / len(y)
            sx = math.sqrt(sum((v - mx) ** 2 for v in x))
            sy = math.sqrt(sum((v - my) ** 2 for v in y))
            out[(a, b)] = (sum((u - mx) * (v - my) for u, v in zip(x, y)) / (sx * sy)
                           if sx and sy else 0.0)
    return out, series


def eff_risk(items, rho):
    """sqrt(w' ρ w)。缺相關性的配對保守地當 1.0（完全相關）。"""
    tot = 0.0
    for sa, wa in items:
        for sb, wb in items:
            r = 1.0 if sa == sb else rho.get((sa, sb), 1.0)
            tot += wa * wb * r
    return math.sqrt(max(0.0, tot))


def main():
    args = sys.argv[1:]
    if len(args) < 2:
        sys.exit(__doc__)
    ledger_path, data = args[0], args[1]

    def opt(name, dflt):
        return args[args.index(name) + 1] if name in args else dflt
    caps = [float(x) for x in opt("--caps", "2,3,4").split(",") if x.strip()]
    use_corr = "--no-corr" not in args
    outpath = opt("--out", "")

    led = json.load(open(ledger_path, encoding="utf-8"))
    orders = [r for r in led if L.is_order(r) and not r.get("dup")]
    syms = sorted({r["sym"] for r in orders})
    missing = [s for s in syms
               if not os.path.exists(os.path.join(data, f"{L.SYM.get(s, s)}_4H.csv"))]
    if missing:
        print(f"⚠ 這些標的在 {data} 找不到 4H，其單一律跳過：{missing}", file=sys.stderr)
    orders = [r for r in orders if r["sym"] not in missing]
    syms = [s for s in syms if s not in missing]

    bars_of = {s: L.load_4h(data, s) for s in syms}
    rho, series = (load_corr(data, syms) if use_corr else ({}, {}))

    # 1) 每張單的生命區間 + 與 ledger.simulate() 對帳
    live_rows, bad = [], 0
    for r in orders:
        bars = bars_of[r["sym"]]
        t0, t1, out, R, ft = lifespan(r, bars)
        st, so, sR = L.simulate(r, bars)
        exp_out, exp_R = (so, sR) if st == "done" else (None, None)
        if (out, R) != (exp_out, exp_R):
            print(f"✗ 對帳失敗 {r['t']} {r['sym']}：本支 {(out, R)} vs simulate {(exp_out, exp_R)}",
                  file=sys.stderr)
            bad += 1
        live_rows.append({**r, "_t0": t0, "_t1": t1, "_out": out, "_R": R, "_fill": ft,
                          "_w": RISK_PCT.get(r["env"], 0.5), "_side": side_name(r)})
    if bad:
        print(f"口徑對帳有 {bad} 筆不符，中止。", file=sys.stderr)
        sys.exit(3)
    print(f"✓ {len(live_rows)} 張單的生命區間與 ledger.simulate() 逐筆一致", file=sys.stderr)

    # 2) 逐決策點算曝險
    points = sorted({L.t_ms(r["t"]) for r in led})
    snaps = []
    for T in points:
        for side in ("做多", "做空"):
            opened = [o for o in live_rows
                      if o["_side"] == side and o["_t0"] <= T and (o["_t1"] is None or T < o["_t1"])]
            if not opened:
                continue
            held = [o for o in opened if o["_fill"] is not None and o["_fill"] <= T]
            def agg(v):
                items = [(o["sym"], o["_w"]) for o in v]
                return (sum(w for _, w in items),
                        eff_risk(items, rho) if use_corr else None)
            n_all, e_all = agg(opened)
            n_held, e_held = agg(held)
            snaps.append({"t": t8(T).strftime("%Y-%m-%d %H:%M"), "side": side,
                          "張數_含掛單": len(opened), "張數_已成交": len(held),
                          "名目_含掛單%": round(n_all, 2), "名目_已成交%": round(n_held, 2),
                          "相關調整_含掛單%": (round(e_all, 2) if e_all is not None else None),
                          "相關調整_已成交%": (round(e_held, 2) if e_held is not None else None),
                          "標的": sorted({o["sym"] for o in opened}),
                          "_R": sum(o["_R"] for o in opened if o["_R"] is not None)})

    report(snaps, live_rows, rho, syms, caps, use_corr)
    if outpath:
        json.dump({"snapshots": snaps,
                   "correlation": {f"{a}|{b}": round(v, 3) for (a, b), v in rho.items() if a < b},
                   "orders": [{k: v for k, v in o.items() if not k.startswith("_gates")}
                              for o in live_rows]},
                  open(outpath, "w"), ensure_ascii=False, indent=1)
        print(f"\n寫出 {outpath}")


def report(snaps, rows, rho, syms, caps, use_corr):
    print("=" * 70)
    print(f"組合層級曝險  —  {len(rows)} 張去重單、{len(syms)} 支標的")
    print("=" * 70)
    print("規則的設計意圖：每筆 0.5%（逆風）／1.0%（順風）")
    if not snaps:
        print("沒有任何時點有活著的單。")
        return

    for field, lab in (("名目_含掛單%", "名目加總（含未成交掛單）"),
                       ("名目_已成交%", "名目加總（只算已成交持倉）")):
        v = [s[field] for s in snaps]
        print(f"\n{lab}：最大 {max(v):.2f}%　中位 {statistics.median(v):.2f}%　"
              f"超過 2% 的時點 {sum(1 for x in v if x > 2) / len(v) * 100:.0f}%"
              f"　超過 3% 的 {sum(1 for x in v if x > 3) / len(v) * 100:.0f}%")
    if use_corr:
        v = [s["相關調整_含掛單%"] for s in snaps]
        print(f"\n相關性調整（含掛單）：最大 {max(v):.2f}%　中位 {statistics.median(v):.2f}%")
        print("  （完全相關時等於名目加總；差距越大代表分散效果越真實。這是一個模型，不是觀測。）")

    print("\n--- 同方向曝險最高的 8 個時點 ---")
    top = sorted(snaps, key=lambda s: -s["名目_含掛單%"])[:8]
    print(f'{"時點":17}{"方向":>5}{"張":>4}{"名目%":>8}{"相關調整%":>10}  標的')
    for s in top:
        ea = s["相關調整_含掛單%"]
        print(f'{s["t"]:17}{s["side"]:>5}{s["張數_含掛單"]:>4}{s["名目_含掛單%"]:>8.2f}'
              f'{(f"{ea:.2f}" if ea is not None else "—"):>10}  {",".join(s["標的"])}')

    if use_corr and len(syms) > 1:
        print("\n--- 實測兩兩相關（4H 報酬）---")
        pairs = sorted(((a, b, v) for (a, b), v in rho.items() if a < b), key=lambda x: -x[2])
        for a, b, v in pairs:
            flag = "  ← 幾乎同一個標的" if v > 0.8 else ("  ← 真正分散" if abs(v) < 0.2 else "")
            print(f"  {a:>7} ↔ {b:<8} {v:+.2f}{flag}")

    # 事件層級：把同方向、72 小時內的單歸成一個事件，算它實際造成的帳戶損益
    done = [o for o in rows if o["_R"] is not None and o["_out"] != "未成交"]
    if done:
        ev = []
        for o in sorted(done, key=lambda x: x["_t0"]):
            for e in ev:
                if e["side"] == o["_side"] and abs(o["_t0"] - e["t0"]) <= 72 * 3_600_000:
                    e["rows"].append(o)
                    break
            else:
                ev.append({"side": o["_side"], "t0": o["_t0"], "rows": [o]})
        res = sorted(((sum(x["_w"] * x["_R"] for x in e["rows"]),
                       sum(x["_w"] for x in e["rows"]), len(e["rows"]), e["t0"], e["side"],
                       sorted({x["sym"] for x in e["rows"]})) for e in ev))
        print(f"\n--- 事件層級（同方向、72 小時內歸為一個事件）：{len(ev)} 個 ---")
        print("  帳戶損益% = Σ(該單風險% × 該單 R)。這是曝險缺口的實際代價。")
        print(f'  {"日期":>7}{"方向":>6}{"張":>4}{"下注%":>8}{"帳戶損益%":>11}  標的')
        for pnl, risk, n, t0, sd, sy in res[:5]:
            print(f'  {t8(t0):%m-%d}{sd:>6}{n:>4}{risk:>8.1f}{pnl:>+11.2f}  {",".join(sy)}')
        eq = peak = mdd = 0.0
        for pnl, *_ in sorted(res, key=lambda x: x[3]):
            eq += pnl
            peak = max(peak, eq)
            mdd = min(mdd, eq - peak)
        print(f"\n  >>> 最壞單一事件 {res[0][0]:+.2f}% 帳戶 —— 而規則設計意圖是每筆 0.5–1.0%")
        print(f"  >>> 全期累積 {sum(x[0] for x in res):+.2f}% 帳戶，事件序列最大回撤 {mdd:+.2f}%")
        print("  >>> 這兩行不需要任何參數擬合，只是把相關的單加起來。缺口的規模就是這個。")

    # 反事實：若當時有上限，會擋掉哪些單
    if caps:
        print("\n--- 反事實：假設當時有同方向總風險上限 ---")
        print("  按時間順序走，新單會讓同方向名目加總超過上限時就擋掉（擋掉的不計入後續曝險）。")
        print(f'{"上限%":>7}{"擋掉":>6}{"保留":>6}{"擋掉的單合計R":>14}{"保留的單合計R":>14}')
        chrono = sorted(rows, key=lambda o: o["_t0"])
        for cap in caps:
            kept, blocked = [], []
            for o in chrono:
                cur = sum(k["_w"] for k in kept
                          if k["_side"] == o["_side"] and k["_t0"] <= o["_t0"]
                          and (k["_t1"] is None or o["_t0"] < k["_t1"]))
                (kept if cur + o["_w"] <= cap + 1e-9 else blocked).append(o)
            bR = sum(o["_R"] for o in blocked if o["_R"] is not None)
            kR = sum(o["_R"] for o in kept if o["_R"] is not None)
            print(f"{cap:>7.1f}{len(blocked):>6}{len(kept):>6}{bR:>+14.2f}{kR:>+14.2f}")
        print("\n  ⚠ 這張表是**測量**，不是建議。")
        print("     用它挑上限值就是拿同一段資料擬合參數 —— 正是這個專案一直在避免的事。")
        print("     它唯一該回答的問題是「缺口有多大」，不是「上限該設多少」。")


if __name__ == "__main__":
    main()
