#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
K 線歷史回補  v1.1 — 用 endTime 分頁往回抓，盡量把歸檔往前推。
支援 15m / 1H / 4H / 1D（--gran）。

**只能在 GitHub Actions（或任何連得到 Bitget 的環境）跑。** Claude 的排程容器出口
白名單不一定含 api.bitget.com，2026-12-07 實測是 403，所以回補不放在排程裡做。

用法：
  python3 tools/backfill_4h.py ARCHIVE_DIR [--sym BTCUSDT,ETHUSDT] [--gran 4H]
                               [--pages 200] [--stop-ms <毫秒>]

規則（與 fetch_candles.py 同源，全部來自實測踩過的坑）：
- 一律 history-candles；candles 端點在 limit 大時會回錯區間且不報錯。
- 每個請求帶 `_=<毫秒>` 破 CDN 快取；一批拿回來先驗證，不對就換 limit 重試
  （200 → 199 → 198 → 197，不同 limit 是不同快取鍵）。
- 只收已收盤且收盤已滿 12 分鐘的 K（Bitget 4H 收盤後約 10 分鐘才結算完）。
- 整段合併後再驗證：時間連續、open == 前一根 close。沒過就不寫，歸檔只有一份。
- 往回翻到「回空頁」或 --pages 上限為止，能補多少算多少。
"""
import sys, os, csv, json, time, urllib.request

BASE = "https://api.bitget.com/api/v2/mix/market/history-candles"
STEP = {"5m": 300_000, "15m": 900_000, "1H": 3_600_000, "4H": 14_400_000,
        "1D": 86_400_000}
SETTLE_MS = 12 * 60 * 1000


def now_ms():
    return int(time.time() * 1000)


def get(sym, gran, limit, end_time=None, tries=4):
    q = f"?symbol={sym}&productType=USDT-FUTURES&granularity={gran}&limit={limit}"
    if end_time is not None:
        q += f"&endTime={end_time}"
    last = None
    for k in range(tries):
        url = BASE + q + f"&_={now_ms()}{k}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bitget-backfill/1.0",
                                                       "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=25) as r:
                j = json.loads(r.read().decode())
            if j.get("code") != "00000":
                raise RuntimeError(f"api code {j.get('code')} {j.get('msg')}")
            return [[int(x[0])] + [float(v) for v in x[1:6]] for x in (j.get("data") or [])]
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (k + 1))
    raise RuntimeError(f"{sym} {gran}: {last}")


def batch_ok(rows, step):
    """一批之內自我檢查：升冪、等間距、open==前收。CDN 餵錯區間時這裡會擋下來。"""
    if len(rows) < 2:
        return False
    rows = sorted(rows)
    if any(b[0] - a[0] != step for a, b in zip(rows, rows[1:])):
        return False
    return all(abs(b[1] - a[4]) <= 1e-9 * max(1, a[4]) for a, b in zip(rows, rows[1:]))


def read_csv(p):
    out = {}
    if not os.path.exists(p):
        return out
    for r in csv.reader(open(p)):
        r = [x.strip() for x in r if x.strip() != ""]
        if len(r) >= 6 and r[0].isdigit():
            out[int(r[0])] = [int(r[0])] + [float(x) for x in r[1:6]]
    return out


def fmt(v):
    s = repr(v)
    return s[:-2] if s.endswith(".0") else s


def main():
    adir = sys.argv[1]
    args = sys.argv[2:]
    def opt(name, dflt):
        return args[args.index(name) + 1] if name in args else dflt
    syms = opt("--sym", "BTCUSDT,ETHUSDT").split(",")
    gran = opt("--gran", "4H")
    maxpages = int(opt("--pages", "200"))
    stop_ms = int(opt("--stop-ms", "0"))
    step = STEP[gran]
    os.makedirs(adir, exist_ok=True)
    t = now_ms()
    report = {}

    for sym in syms:
        key = f"{sym}_{gran}"
        path = os.path.join(adir, f"{key}.csv")
        have = read_csv(path)
        before = len(have)
        if have:
            oldest = min(have)
            print(f"{key}: 歸檔現有 {before} 根，最舊 ts={oldest}，從這裡往回補")
        else:
            # 歸檔是空的 → 先抓最新一批當起點
            for lim in (200, 199, 198, 197):
                rows = [r for r in get(sym, gran, lim) if r[0] + step <= t - SETTLE_MS]
                if batch_ok(rows, step):
                    for r in rows:
                        have[r[0]] = r
                    break
            if not have:
                report[key] = {"ok": False, "error": "最新一批都驗證不過（CDN）"}
                print(f"{key}: FAIL 最新一批驗證不過")
                continue
            oldest = min(have)

        pages, added, stalled = 0, 0, None
        while pages < maxpages:
            oldest = min(have)
            if stop_ms and oldest <= stop_ms:
                stalled = "已達 --stop-ms"
                break
            got = None
            for lim in (200, 199, 198, 197):
                rows = get(sym, gran, lim, end_time=oldest)
                rows = [r for r in rows if r[0] < oldest and r[0] + step <= t - SETTLE_MS]
                if not rows:
                    got = []
                    break
                if batch_ok(rows, step):
                    got = rows
                    break
            if got is None:
                stalled = f"ts={oldest} 之前所有 limit 都驗證不過，停在這裡"
                break
            if not got:
                stalled = "回空頁，上市時間到底了"
                break
            for r in got:
                if r[0] not in have:
                    have[r[0]] = r
                    added += 1
            pages += 1
            time.sleep(0.25)
        else:
            stalled = f"達 --pages {maxpages} 上限"

        rows = [have[k] for k in sorted(have)]
        gaps = [(a[0], b[0]) for a, b in zip(rows, rows[1:]) if b[0] - a[0] != step]
        chain = [b[0] for a, b in zip(rows, rows[1:]) if abs(b[1] - a[4]) > 1e-9 * max(1, a[4])]
        info = {"before": before, "after": len(rows), "新增": added, "翻頁": pages,
                "first": rows[0][0], "last": rows[-1][0], "停止原因": stalled,
                "gaps": len(gaps), "chain_breaks": len(chain)}
        if gaps or chain:
            info["ok"] = False
            info["error"] = f"合併後驗證未過（缺口 {len(gaps)}、open≠前收 {len(chain)}）。未覆寫歸檔。"
            print(f"{key}: FAIL {info['error']}")
        else:
            tmp = path + ".tmp"
            with open(tmp, "w") as fh:
                for r in rows:
                    fh.write(f"{r[0]}," + ",".join(fmt(v) for v in r[1:]) + "\n")
            os.replace(tmp, path)
            info["ok"] = True
            days = (rows[-1][0] - rows[0][0]) / 86_400_000
            print(f"{key}: OK {before} → {len(rows)} 根（+{added}），"
                  f"涵蓋 {days:.0f} 天，翻了 {pages} 頁，停止原因：{stalled}")
        report[key] = info

    with open(os.path.join(adir, "backfill_report.json"), "w") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1, sort_keys=True)
    if not any(v.get("ok") for v in report.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
