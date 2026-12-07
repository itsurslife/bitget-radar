#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram 訊號解析器  v1.0 — 把推播訊息還原成可回放的紀錄。

為什麼要從 Telegram 來
----------------------
訊號是 Cloudflare Worker `tradingview-webhook` 發出的，它同時寫一份進 KV：
    key = alert:{ticker}:{毫秒}:{uuid8}
但那個 put 帶 `expirationTtl: 60*60*24*30` —— **只留 30 天**，到期自動消失。
所以三個月的訊號在 KV 裡**不存在**，唯一完整的來源是 Telegram 的聊天紀錄本身。

怎麼拿到輸入
------------
Telegram Desktop →（左上選單）Settings → Advanced → Export Telegram data
  或：在那個 bot 的對話上按右鍵 → Export chat history
  格式選 **JSON**，勾「Only messages」就夠，時間範圍選最近三個月。
產出 `result.json`，把它丟給我，或：

    python3 tools/parse_telegram_signals.py result.json --out signals.json

輸出
----
`signals.json` 的欄位刻意對齊紀錄簿／replay.py，所以 `exposure.py` 可以直接吃：
    t, sym, sess, v, e（進場）, s（止損）, g（止盈）, rr, out, R, dup, rep
另外每筆附上 `_stop_pct`、`_target_pct`、`_lev`、`_cost_ratio`、`_net_rr`、`_playable`。

**這支不判斷訊號方向對不對** —— 那要價格資料才能回放。它只做「算術體檢」：
在那個止損距離上，扣掉手續費之後的賠率、損益兩平勝率、以及**真實**的單筆風險
（Worker 的部位公式沒把手續費算進去，所以它宣稱的 1% 會被低估）。
"""
import sys, os, json, re, csv
import datetime as dt

COST = 0.0016        # Bitget 永續來回約 0.16%
RISK_PCT = 0.01      # Worker 寫死的 1%
MIN_NET_RR = 1.5     # 跟 verdict.py 用同一個門檻，方便對照

# Worker 產生的訊息格式（見 tradingview-webhook 原始碼）
RE_DIR = re.compile(r"(做多 LONG|做空 SHORT)\s*—\s*(\S+)")
RE_STRAT = re.compile(r"策略:\s*(.+)")
RE_ENTRY = re.compile(r"進場價:\s*([0-9.]+)")
RE_STOP = re.compile(r"止損價:\s*([0-9.]+)\s*\(([0-9.]+)%\)")
RE_TGT = re.compile(r"止盈價:\s*([0-9.]+)\s*\(([0-9.]+)%\)")
RE_TGT_NONE = re.compile(r"止盈價:\s*\(此訊號未提供\)")
RE_EQ = re.compile(r"帳戶餘額\(你上次更新\):\s*([0-9.]+)")
RE_NOTIONAL = re.compile(r"建議名目部位:\s*([0-9.]+)")


def msg_text(m):
    """Telegram 匯出的 text 可能是字串，也可能是 entity 陣列。"""
    t = m.get("text")
    if isinstance(t, str):
        return t
    if isinstance(t, list):
        return "".join(x if isinstance(x, str) else x.get("text", "") for x in t)
    return ""


def parse(path):
    raw = json.load(open(path, encoding="utf-8"))
    msgs = raw.get("messages", raw if isinstance(raw, list) else [])
    out, skipped = [], 0
    for m in msgs:
        txt = msg_text(m)
        d = RE_DIR.search(txt)
        e = RE_ENTRY.search(txt)
        s = RE_STOP.search(txt)
        if not (d and e and s):
            skipped += 1
            continue
        side = "做多" if "LONG" in d.group(1) else "做空"
        sym = d.group(2).replace(".P", "").replace("BITGET:", "")
        entry, stop = float(e.group(1)), float(s.group(1))
        stop_pct = float(s.group(2)) / 100
        tg = RE_TGT.search(txt)
        target = float(tg.group(1)) if tg else None
        target_pct = (float(tg.group(2)) / 100) if tg else None
        strat = (RE_STRAT.search(txt).group(1).strip() if RE_STRAT.search(txt) else "")
        eq = float(RE_EQ.search(txt).group(1)) if RE_EQ.search(txt) else None
        notional = float(RE_NOTIONAL.search(txt).group(1)) if RE_NOTIONAL.search(txt) else None
        when = m.get("date") or ""
        try:
            ts = dt.datetime.fromisoformat(when)
        except Exception:  # noqa: BLE001
            ts = None
        # 算術體檢
        risk_usdt = (eq or 0) * RISK_PCT
        lev = (notional / eq) if (notional and eq) else (RISK_PCT / stop_pct if stop_pct else None)
        cost_usdt = notional * COST if notional else None
        cost_ratio = (cost_usdt / risk_usdt) if (cost_usdt and risk_usdt) else None
        nominal_rr = (target_pct / stop_pct) if (target_pct and stop_pct) else None
        net_rr = None
        if nominal_rr is not None and stop_pct:
            # 以價格百分比計：風險=stop_pct、報酬=target_pct、成本=COST
            net_rr = (target_pct - COST) / (stop_pct + COST)
        out.append({
            "t": ts.strftime("%Y-%m-%d %H:%M") if ts else when,
            "sym": sym, "sess": ("day" if ts and 6 <= ts.hour < 14 else "night"),
            "sc": None, "dir": side, "env": "—", "veto": "—",
            "v": f"下單 {side}（Telegram·{strat}）",
            "e": entry, "s": stop, "g": target,
            "rr": round(net_rr, 2) if net_rr is not None else None,
            "out": "—", "R": None, "dup": None, "rep": None,
            "_strategy": strat, "_equity": eq, "_notional": notional,
            "_stop_pct": round(stop_pct * 100, 4),
            "_target_pct": round(target_pct * 100, 4) if target_pct else None,
            "_nominal_rr": round(nominal_rr, 2) if nominal_rr else None,
            "_net_rr": round(net_rr, 2) if net_rr is not None else None,
            "_lev": round(lev, 2) if lev else None,
            "_cost_ratio": round(cost_ratio, 2) if cost_ratio else None,
            # 損益兩平勝率 = 1/(1+淨RR)：這個賠率結構至少要贏這麼多次才不虧
            "_be_wr": round(1 / (1 + net_rr) * 100, 1) if (net_rr and net_rr > 0) else None,
            # 真實單筆損失% = （止損金額 + 來回手續費）÷ 帳戶。Worker 的 1% 沒含手續費。
            "_true_risk_pct": (round((risk_usdt + cost_usdt) / eq * 100, 2)
                               if (cost_usdt and eq) else None),
            "_playable": (net_rr is not None and net_rr >= MIN_NET_RR),
        })
    return out, skipped, len(msgs)


def report(rows):
    import statistics as st
    n = len(rows)
    print("=" * 66)
    print(f"解析出 {n} 筆訊號")
    if not n:
        return
    ts = [r["t"] for r in rows if r["t"]]
    print(f"期間：{min(ts)} → {max(ts)}")
    print()
    byd = {}
    for r in rows:
        byd[r["dir"]] = byd.get(r["dir"], 0) + 1
    print("方向：" + "　".join(f"{k} {v}（{v/n*100:.0f}%）" for k, v in sorted(byd.items())))
    bys = {}
    for r in rows:
        bys[r["_strategy"]] = bys.get(r["_strategy"], 0) + 1
    print("策略層：" + "　".join(f"{k or '(空)'} {v}" for k, v in
                               sorted(bys.items(), key=lambda x: -x[1])[:6]))
    days = len({r["t"][:10] for r in rows if r["t"]})
    print(f"\n頻率：{days} 個有訊號的日子，平均每天 {n/max(days,1):.1f} 筆")

    sp = [r["_stop_pct"] for r in rows if r["_stop_pct"]]
    tp = [r["_target_pct"] for r in rows if r["_target_pct"]]
    print(f"\n止損距離%：中位 {st.median(sp):.3f}　最小 {min(sp):.3f}　最大 {max(sp):.3f}")
    if tp:
        print(f"止盈距離%：中位 {st.median(tp):.3f}　最小 {min(tp):.3f}　最大 {max(tp):.3f}")
    no_t = sum(1 for r in rows if r["g"] is None)
    if no_t:
        print(f"⚠ 沒有止盈價的訊號：{no_t} 筆（{no_t/n*100:.0f}%）—— 這些無法算 RR")

    nr = [r["_nominal_rr"] for r in rows if r["_nominal_rr"]]
    net = [r["_net_rr"] for r in rows if r["_net_rr"] is not None]
    if nr:
        print(f"\n名目 RR：中位 {st.median(nr):.2f}")
    if net:
        print(f"淨 RR（扣 {COST*100:.2f}% 來回成本）：中位 {st.median(net):.2f}")
        bad = sum(1 for x in net if x < MIN_NET_RR)
        dead = sum(1 for x in net if x <= 0)
        print(f"  淨 RR < {MIN_NET_RR} 的：{bad}/{len(net)} = {bad/len(net)*100:.0f}%")
        print(f"  淨 RR <= 0 的（手續費就把報酬吃光）：{dead}/{len(net)} = {dead/len(net)*100:.0f}%")

    lev = [r["_lev"] for r in rows if r["_lev"]]
    if lev:
        print(f"\n隱含槓桿（Worker 的建議名目 ÷ 帳戶）：中位 {st.median(lev):.1f}x　"
              f"最大 {max(lev):.1f}x")
        hi = sum(1 for x in lev if x >= 5)
        print(f"  ≥5x 的：{hi}/{len(lev)} = {hi/len(lev)*100:.0f}%")
    be = [r["_be_wr"] for r in rows if r["_be_wr"]]
    if be:
        print(f"\n損益兩平勝率（1÷(1+淨RR)）：中位 {st.median(be):.1f}%")
        print("  這個賠率結構只要勝率超過這個數就是賺的 —— 遠止盈+近止損本身不是問題，")
        print("  它是「低勝率、高賠率」的結構。問題在下面兩行。")
    tr = [r["_true_risk_pct"] for r in rows if r["_true_risk_pct"]]
    if tr:
        print(f"\n⚠ 真實單筆損失%（止損 + 來回手續費 ÷ 帳戶）：中位 {st.median(tr):.2f}%")
        print(f"  Worker 宣稱的是 {RISK_PCT*100:.0f}%，實際中位是它的 {st.median(tr)/(RISK_PCT*100):.1f} 倍 ——")
        print("  部位公式 notional = 帳戶×1% ÷ 止損距離% 沒有把手續費算進去。")
        if be:
            wr = st.median(be) / 100
            each = st.median(tr) / 100
            p20 = (1 - wr) ** 20
            dd = 1 - (1 - each) ** 20
            print(f"  以中位值估：勝率 {wr*100:.0f}% 時連敗 20 次的機率 {p20*100:.1f}%，"
                  f"真發生時帳戶 −{dd*100:.0f}%")
            print("  → 低勝率結構必然有長連敗，而真實風險被低估了，所以帳戶可能撐不到期望值實現。")
    cr = [r["_cost_ratio"] for r in rows if r["_cost_ratio"]]
    if cr:
        print(f"\n來回手續費 ÷ 宣稱風險金額：中位 {st.median(cr):.2f}"
              "（>1 代表手續費比你以為的風險還大，不代表不能賺）")

    ok = sum(1 for r in rows if r["_playable"])
    print(f"\n>>> 通過算術體檢（淨 RR ≥ {MIN_NET_RR}）的：{ok}/{n} = {ok/n*100:.0f}%")
    print(">>> 注意：這只檢查「賠率結構有沒有可能賺」，不檢查方向準不準。")
    print(">>> 方向要用 15m/1H 價格資料回放才知道 —— 那需要鏡像先抓到 15m。")


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    path = sys.argv[1]
    args = sys.argv[2:]
    outp = args[args.index("--out") + 1] if "--out" in args else ""
    rows, skipped, total = parse(path)
    print(f"訊息總數 {total}，解析出訊號 {len(rows)}，略過 {skipped}（非訊號訊息）\n")
    report(rows)
    if outp:
        json.dump(rows, open(outp, "w"), ensure_ascii=False, indent=1)
        print(f"\n寫出 {outp}")
        csvp = os.path.splitext(outp)[0] + ".csv"
        keys = ["t", "sym", "dir", "_strategy", "e", "s", "g", "_stop_pct",
                "_target_pct", "_nominal_rr", "_net_rr", "_lev", "_cost_ratio", "_playable"]
        with open(csvp, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        print(f"寫出 {csvp}")


if __name__ == "__main__":
    main()
