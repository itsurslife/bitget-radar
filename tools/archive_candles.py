#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
K 線歸檔器  v1.0 — 讓歷史累積，而不是跟著滾動窗被丟掉。

背景：fetch_candles.py 把每個標的截成固定根數（4H 360 根、1D 420 根）後覆寫，
所以超出窗口的舊 K 每四小時就消失一批。判定要吃 4H，沒有 4H 歷史就永遠無法回放。
這支的工作只有一件：把滾動檔的內容「聯集」進 archive/，只增不減。

用法：
  python3 tools/archive_candles.py DATA_DIR [SYM_GRAN ...]
  # 省略標的時預設 BTCUSDT/ETHUSDT 的 1D 與 4H

設計原則：
- **純增量**。archive/ 是新目錄，fetch_candles.py、check_fresh.py、每日排程
  讀的滾動檔完全不動，所以這支壞掉也不會影響任何既有消費者。
- **後見值優先**。實測（2026-12-07）Bitget 的 history-candles 在 4H 收盤後約
  10 分鐘內還沒結算完：收盤後 10 分鐘內首次寫下的 K，99.5% 之後會被改（211/212），
  10 分鐘後首次寫下的，0% 被改（0/395）。close 偏差中位 0.167%、最大 1.601%。
  所以同一個時間戳若出現不同值，一律以「較晚觀測到的」為準，並記錄改動。
- **驗證不過就不寫**。沿用鏡像的三道檢查：時間連續、open == 前一根 close、
  日線/週線對齊 UTC+8 00:00。寧可不更新，也不要把壞資料寫進唯一的歷史。
"""
import sys, os, csv, json, time

STEP = {"5m": 300_000, "15m": 900_000, "1H": 3_600_000, "4H": 14_400_000,
        "1D": 86_400_000, "1W": 604_800_000}
DEFAULT = [f"{s}_{g}" for s in ("BTCUSDT", "ETHUSDT", "CLUSDT", "NATGASUSDT", "MUUSDT")
           for g in ("1D", "4H", "1H", "15m")]
# 收盤後多久才算結算完（見上面的實測）。比這更新的 K 不收進歸檔。
SETTLE_MS = 12 * 60 * 1000


def read_csv(path):
    rows = {}
    if not os.path.exists(path):
        return rows
    for r in csv.reader(open(path)):
        r = [x.strip() for x in r if x.strip() != ""]
        if len(r) < 6 or not r[0].isdigit():
            continue
        rows[int(r[0])] = [int(r[0])] + [float(x) for x in r[1:6]]
    return rows


def fmt(v):
    s = repr(v)
    return s[:-2] if s.endswith(".0") else s


def write_csv(path, rows):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        for r in rows:
            f.write(f"{r[0]}," + ",".join(fmt(v) for v in r[1:]) + "\n")
    os.replace(tmp, path)


def validate(rows, gran):
    step = STEP[gran]
    gaps = [(a[0], b[0]) for a, b in zip(rows, rows[1:]) if b[0] - a[0] != step]
    chain = [b[0] for a, b in zip(rows, rows[1:]) if abs(b[1] - a[4]) > 1e-9 * max(1, a[4])]
    align = [r[0] for r in rows if gran in ("1D", "1W") and r[0] % 86_400_000 != 57_600_000]
    return gaps, chain, align


def main():
    data = sys.argv[1]
    keys = sys.argv[2:] or DEFAULT
    adir = os.path.join(data, "archive")
    os.makedirs(adir, exist_ok=True)
    spath = os.path.join(adir, "status.json")
    try:
        status = json.load(open(spath))
    except Exception:  # noqa: BLE001
        status = {}
    status.setdefault("files", {})
    now = int(time.time() * 1000)
    fail = 0

    for key in keys:
        gran = key.rsplit("_", 1)[1]
        step = STEP[gran]
        live = read_csv(os.path.join(data, f"{key}.csv"))
        arch = read_csv(os.path.join(adir, f"{key}.csv"))
        before = len(arch)
        added, revised = 0, []

        for ts, rec in sorted(live.items()):
            if ts + step > now - SETTLE_MS:
                continue  # 太新，可能還沒結算完
            if ts not in arch:
                arch[ts] = rec
                added += 1
            elif arch[ts] != rec:
                old = arch[ts]
                arch[ts] = rec  # 後見值優先
                revised.append({"ts": ts, "close_舊": old[4], "close_新": rec[4],
                                "close_變動%": round((rec[4] - old[4]) / old[4] * 100, 4)
                                if old[4] else None})

        rows = [arch[k] for k in sorted(arch)]
        st = {"checked_at": now, "rows": len(rows), "新增": added, "修正": len(revised)}
        if not rows:
            st.update({"ok": False, "error": "滾動檔與歸檔都是空的"})
            status["files"][key] = st
            print(key, "FAIL 無資料")
            fail += 1
            continue

        gaps, chain, align = validate(rows, gran)
        problems = []
        if gaps:
            problems.append(f"{len(gaps)} 個時間缺口，第一個 {gaps[0]}")
        if align:
            problems.append(f"{len(align)} 根日界未對齊 UTC+8")
        if chain:
            problems.append(f"{len(chain)} 處 open≠前收，第一處 ts={chain[0]}")
        st.update({"first": rows[0][0], "last": rows[-1][0],
                   "gaps": len(gaps), "chain_breaks": len(chain), "misaligned": len(align)})
        if problems:
            # 關鍵：驗證沒過就不覆寫。歸檔只有一份，壞了沒有來源可以重建。
            st.update({"ok": False, "error": "；".join(problems) + "。未覆寫歸檔。"})
            print(key, "FAIL", st["error"])
            fail += 1
        else:
            write_csv(os.path.join(adir, f"{key}.csv"), rows)
            st.update({"ok": True, "written_at": now})
            if revised:
                st["修正明細"] = revised[-20:]
            print(f"{key} OK {before} → {len(rows)} 根（新增 {added}、修正 {len(revised)}）")
        status["files"][key] = st

    status["updated_at"] = now
    status["note"] = ("archive/ 是只增不減的歷史聯集。同一時間戳出現不同值時以較晚觀測為準"
                      f"（Bitget 4H 收盤後約 10 分鐘才結算完）。收盤未滿 {SETTLE_MS // 60000} "
                      "分鐘的 K 不收進來。欄位與滾動檔相同。")
    with open(spath, "w") as f:
        json.dump(status, f, ensure_ascii=False, indent=1, sort_keys=True)
    sys.exit(1 if fail == len(keys) else 0)


if __name__ == "__main__":
    main()
