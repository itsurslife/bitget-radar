#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
4H 配置前向測試  v1.0 — 凍結設定，每天自己跑

====================  預先登記（開跑前寫死，不准改）  ====================

**要前向驗證的設定（唯一走完樣本內＋樣本外的那一個）**
  小週期（進場）  1H
  大週期（濾網）  只看 4H —— 獵前高/低 ＋ 相對自己開盤
  進場            1H 的 FVG，10 根內接 CHoCH 收盤突破
  停損            B 擺動點（FVG 起點到突破棒之間的極值）
  RR              1.5
  持有上限        12 根 1H（12 小時）
  成本            止盈 0.064%（taker 進 + maker 出）／止損 0.096%（taker 來回）
                  ＝ Bitget 基準費率 × Curtis 的 8 折
  標的            BTCUSDT、ETHUSDT
  日線對齊        UTC 00:00（＝ 台北 08:00）

**既有成績（到 2026-12-07 為止，不可改寫）**
  樣本內 345 筆 +0.028R　樣本外 75 筆 +0.060R　合併 420 筆 +0.034R
  95% CI [-0.062, +0.129]　t=0.69　p=0.49 —— **仍然含零**
  對照：無濾網 -0.047R(3433)　安慰劑FVG -0.105R(153)　反轉HTF -0.018R(29)

**這個前向測試能回答什麼、不能回答什麼**
  ✗ 不能證明它會賺錢。+0.034R 要 6,897 筆才達統計顯著 ＝ 以 108 筆/年算要 64 年。
  ✓ 能抓出它壞掉。若真實值其實是 -0.15R，一年內就看得出來。
  ✓ 能累積一份沒有被事後修改過的紀錄。
  **所以：這支的目的是「證偽」，不是「證實」。不要等它轉正才上車 ——
    它永遠不會「轉正到可以下結論」的程度。**

**停止規則（先寫死，觸發就停，不討價還價）**
  每次執行後檢查，以**前向樣本**單獨計算（不與歷史合併）：
    失敗線：單邊 95% 上界 < 0，亦即 平均R + 1.645×標準誤 < 0
            且已結算 ≥ 60 筆（太少不判）
            → 觸發即在報告頂端標示「已失敗，停止」，並停止新增訊號。
  沒觸發就繼續累積。**任何情況下都不會輸出「已驗證成功」。**

**不准做的事（寫在這裡是為了讓未來的我也受約束）**
  - 不准改上面任何一個參數
  - 不准因為結果不好就加濾網、換停損、換 RR
  - 不准只看某個子群（某標的、某時段）下結論
  - 要測別的 → 開新檔、新的預先登記、新的紀錄簿

**對照組同步跑**
  同一批 1H 資料上，同時前向記錄「無濾網」與「安慰劑FVG」兩組。
  若主測變差但對照也同步變差 → 是行情變難，不是訊號失效。
  若只有主測變差 → 訊號失效。沒有對照就分不出這兩件事。

========================================================================

用法：
  python3 tools/paper_forward.py ARCHIVE_DIR OUT_DIR

設計：每次執行都用凍結的函式把**整段歷史**重新產生一次訊號，再跟紀錄簿
      比對新增。這樣不會有「產訊號的程式」跟「回測的程式」不一致的問題 ——
      它們是同一支。訊號 id 用 (標的, 進場時間戳)，天然去重。
"""
import sys, os, json, math, importlib.util
import datetime as dt

TZ8 = dt.timezone(dt.timedelta(hours=8))

# ---- 凍結設定。改這裡就違反預先登記。----
CFG = dict(ltf="1H", htf="1H",          # htf="1H" 在 ltf=1H 時代表「只看 4H」
           stop="B_擺動點", rr=1.5, hold=12,
           syms=("BTCUSDT", "ETHUSDT"),
           feemult=0.8, split=True)
MIN_SETTLE_N = 60                        # 低於這個筆數不做失敗判定
Z95_ONE = 1.645


def load_engine(tools_dir):
    """載入回測引擎本體。前向測試與回測共用同一份訊號定義。"""
    p = os.path.join(tools_dir, "choch_fvg_test.py")
    spec = importlib.util.spec_from_file_location("engine", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.USE_SPLIT = CFG["split"]
    m.FEE_MULT = CFG["feemult"]
    return m


def gen(engine, adir, control="none"):
    """用凍結設定重跑整段歷史，回傳所有訊號。"""
    out = []
    for sym in CFG["syms"]:
        try:
            R = engine.load15(adir, sym, CFG["ltf"])
        except FileNotFoundError:
            continue
        if len(R) < 300:
            continue
        pre = engine.prep(R, CFG["ltf"])
        ts = engine.run(R, pre, CFG["stop"], CFG["rr"],
                        R[0][0], R[-1][0], control, CFG["htf"], CFG["hold"])
        last_ts = R[-1][0]
        for t in ts:
            # 只收「持有期已經完全走完」的訊號，避免把還在途中的當成已結算
            matured = t["ts"] + (t["bars"] + 1) * 3_600_000 <= last_ts
            out.append({"id": f"{sym}@{t['ts']}", "sym": sym, **t,
                        "matured": matured,
                        "t8": dt.datetime.fromtimestamp(t["ts"] / 1000, TZ8)
                                 .strftime("%Y-%m-%d %H:%M")})
    out.sort(key=lambda r: r["ts"])
    return out


def stats(rows):
    R = [r["R"] for r in rows]
    if not R:
        return None
    n = len(R)
    m = sum(R) / n
    sd = (sum((x - m) ** 2 for x in R) / (n - 1)) ** 0.5 if n > 1 else 0.0
    se = sd / math.sqrt(n) if n else 0.0
    w = sum(1 for x in R if x > 0) / n
    return {"n": n, "mean": m, "sd": sd, "se": se, "wr": w, "sum": sum(R),
            "lo95": m - 1.96 * se, "hi95": m + 1.96 * se,
            "upper1s": m + Z95_ONE * se}


def main():
    adir, odir = sys.argv[1], sys.argv[2]
    tools = os.path.dirname(os.path.abspath(__file__))
    engine = load_engine(tools)
    os.makedirs(odir, exist_ok=True)
    lpath = os.path.join(odir, "ledger.json")
    led = json.load(open(lpath, encoding="utf-8")) if os.path.exists(lpath) else {}
    led.setdefault("start_ts", None)
    led.setdefault("rows", {})
    led.setdefault("controls", {})
    led.setdefault("failed", False)

    allsig = gen(engine, adir, "none")
    if not allsig:
        sys.exit("沒有可用的 1H 歸檔資料")

    # 前向樣本的起點：第一次執行時定下來，之後不再改
    if led["start_ts"] is None:
        led["start_ts"] = allsig[-1]["ts"]
        print(f"★ 首次執行。前向樣本起點定為 {allsig[-1]['t8']}（之後不再變動）",
              file=sys.stderr)

    start = led["start_ts"]
    added = 0
    if not led["failed"]:
        for s in allsig:
            if s["ts"] <= start or s["id"] in led["rows"]:
                continue
            led["rows"][s["id"]] = s
            added += 1
    fwd = [r for r in led["rows"].values() if r["matured"]]
    fwd.sort(key=lambda r: r["ts"])

    for name, ctl in (("無濾網", "nofilter"), ("安慰劑FVG", "placebo")):
        cs = [s for s in gen(engine, adir, ctl)
              if s["ts"] > start and s["matured"]]
        led["controls"][name] = stats(cs) or {}

    st = stats(fwd)
    # ---- 停止規則 ----
    if st and st["n"] >= MIN_SETTLE_N and st["upper1s"] < 0 and not led["failed"]:
        led["failed"] = True
        print("★★ 觸發失敗線：單邊 95% 上界 < 0。依預先登記停止新增訊號。", file=sys.stderr)

    json.dump(led, open(lpath, "w"), ensure_ascii=False, indent=1, default=str)
    print(f"新增 {added} 筆；前向已結算 {st['n'] if st else 0} 筆", file=sys.stderr)

    # ---- 報告 ----
    L = ["# 4H 配置前向測試", ""]
    if led["failed"]:
        L += ["> ## ⛔ 已觸發失敗線，停止",
              "> 依預先登記：前向樣本單邊 95% 上界 < 0 且已結算 ≥ 60 筆。",
              "> 不調參數、不加濾網。要測別的請開新的預先登記。", ""]
    L += [f"更新：{dt.datetime.now(TZ8):%Y-%m-%d %H:%M} UTC+8", "",
          "## 凍結設定", "",
          "| | |", "|---|---|",
          f"| 小週期（進場） | {CFG['ltf']} |",
          "| 大週期（濾網） | 只看 4H：獵前高/低 ＋ 相對自己開盤 |",
          f"| 停損 | {CFG['stop']} ｜ RR {CFG['rr']} ｜ 持有上限 {CFG['hold']} 根 |",
          "| 成本 | 止盈 0.064% ／ 止損 0.096%（基準費率 × 8 折） |",
          f"| 標的 | {'、'.join(CFG['syms'])} |",
          "| 日線對齊 | UTC 00:00（台北 08:00） |", "",
          f"前向樣本起點：**{dt.datetime.fromtimestamp(start/1000, TZ8):%Y-%m-%d %H:%M}**",
          "（起點在第一次執行時定下，之後不再變動）", ""]
    if st:
        days = max(1, (dt.datetime.now(dt.timezone.utc).timestamp() * 1000 - start) / 86_400_000)
        L += ["## 前向結果（只算起點之後，不與歷史合併）", "",
              f"- 已結算 **{st['n']}** 筆　在途 {len(led['rows'])-st['n']} 筆"
              f"　（{days:.0f} 天，{st['n']/days*365:.0f} 筆/年）",
              f"- 勝率 **{st['wr']*100:.1f}%**　累積 **{st['sum']:+.1f}R**"
              f"　平均 **{st['mean']:+.3f}R**",
              f"- 95% 信賴區間 **[{st['lo95']:+.3f}, {st['hi95']:+.3f}]**"
              f"　{'含零' if st['lo95'] < 0 < st['hi95'] else '不含零'}",
              f"- 失敗線（單邊 95% 上界）**{st['upper1s']:+.3f}**"
              f"　{'← 已低於 0，觸發' if st['upper1s'] < 0 and st['n'] >= MIN_SETTLE_N else '（> 0，未觸發）'}",
              ""]
        if st["n"] < MIN_SETTLE_N:
            L += [f"> 未達 {MIN_SETTLE_N} 筆，不做任何判定。", ""]
        L += ["## 對照組（同一段期間）", "",
              "| | 筆數 | 平均R |", "|---|---|---|",
              f"| **主測** | {st['n']} | **{st['mean']:+.3f}R** |"]
        for k, v in led["controls"].items():
            if v:
                L += [f"| {k} | {v['n']} | {v['mean']:+.3f}R |"]
        L += ["",
              "> 主測變差但對照同步變差 → 行情變難。",
              "> 只有主測變差 → 訊號失效。", ""]
    else:
        L += ["## 前向結果", "", "尚無已結算訊號。", ""]
    L += ["---", "",
          "## 這個測試不會做的事", "",
          "**它永遠不會輸出「已驗證成功」。** 既有合併樣本 420 筆 +0.034R，",
          "要達統計顯著需要約 6,897 筆 ＝ 64 年。這支的用途是**證偽**：",
          "若訊號其實是壞的，一年內看得出來。",
          "", "**不要等它轉正才下單。** 它不會轉正到可以下結論的程度。"]
    open(os.path.join(odir, "summary.md"), "w").write("\n".join(L) + "\n")
    print(f"寫出 {odir}/ledger.json 與 summary.md", file=sys.stderr)


if __name__ == "__main__":
    main()
