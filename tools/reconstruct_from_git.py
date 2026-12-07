#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
從 data 分支的 git 歷史重建歸檔  v1.0 — 一次性，不呼叫任何 API。

data 分支每小時被提交一次，每次提交都含一份「當時的」滾動檔。滾動窗雖然把舊 K
從檔案裡丟掉了，但每個提交的快照還在 git 裡。把所有快照聯集起來，就能把歷史
往回還原到 data 分支最早的提交為止 —— 不需要連 Bitget，也不受 CDN 影響。

用法：
  git clone --branch data <repo> /tmp/dfull        # 要完整歷史，不要 --depth 1
  python3 tools/reconstruct_from_git.py /tmp/dfull OUT_ARCHIVE_DIR [SYM_GRAN ...]

同一時間戳在不同提交裡值不同時，一律取**較晚的提交**（Bitget 4H 收盤後約 10 分鐘
才結算完，較早的快照可能是暫定值）。寫出前做時間連續、open==前收、日界對齊三道驗證，
不過就不寫該檔。
"""
import subprocess, sys, os, csv, io, json

STEP = {"4H": 14_400_000, "1D": 86_400_000, "1W": 604_800_000}
DEFAULT = [f"{s}_{g}" for s in ("BTCUSDT", "ETHUSDT") for g in ("1D", "4H")]


def sh(repo, *a):
    return subprocess.run(["git", "-C", repo] + list(a),
                          capture_output=True, text=True, check=True).stdout


def fmt(v):
    s = repr(v)
    return s[:-2] if s.endswith(".0") else s


def main():
    repo, out = sys.argv[1], sys.argv[2]
    keys = sys.argv[3:] or DEFAULT
    os.makedirs(out, exist_ok=True)
    report = {}

    for key in keys:
        gran = key.rsplit("_", 1)[1]
        step = STEP[gran]
        f = f"{key}.csv"
        # git log 預設新 → 舊；setdefault 讓「較新的提交」先占位 = 後見值優先
        commits = [c for c in sh(repo, "log", "--format=%H", "--", f).split() if c]
        if not commits:
            print(f"{key}: git 歷史裡沒有這個檔，跳過")
            continue
        have, revised = {}, 0
        for c in commits:
            try:
                blob = sh(repo, "show", f"{c}:{f}")
            except subprocess.CalledProcessError:
                continue
            for r in csv.reader(io.StringIO(blob)):
                r = [x.strip() for x in r if x.strip() != ""]
                if len(r) < 6 or not r[0].isdigit():
                    continue
                ts = int(r[0])
                rec = [ts] + [float(x) for x in r[1:6]]
                if ts in have:
                    if have[ts] != rec:
                        revised += 1
                else:
                    have[ts] = rec

        rows = [have[k] for k in sorted(have)]
        gaps = [(a[0], b[0]) for a, b in zip(rows, rows[1:]) if b[0] - a[0] != step]
        chain = [b[0] for a, b in zip(rows, rows[1:]) if abs(b[1] - a[4]) > 1e-9 * max(1, a[4])]
        align = [r[0] for r in rows if gran in ("1D", "1W") and r[0] % 86_400_000 != 57_600_000]
        info = {"提交數": len(commits), "根數": len(rows), "first": rows[0][0], "last": rows[-1][0],
                "被較晚提交修正過的觀測": revised, "gaps": len(gaps),
                "chain_breaks": len(chain), "misaligned": len(align)}
        if gaps or chain or align:
            info["ok"] = False
            info["error"] = "驗證未過，未寫出"
            print(f"{key}: FAIL 缺口 {len(gaps)} / open≠前收 {len(chain)} / 未對齊 {len(align)}")
        else:
            with open(os.path.join(out, f), "w") as fh:
                for r in rows:
                    fh.write(f"{r[0]}," + ",".join(fmt(v) for v in r[1:]) + "\n")
            info["ok"] = True
            print(f"{key}: OK {len(commits)} 個提交 → {len(rows)} 根"
                  f"（其中 {revised} 個觀測被較晚的提交修正過）")
        report[key] = info

    with open(os.path.join(out, "reconstruct_report.json"), "w") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1, sort_keys=True)


if __name__ == "__main__":
    main()
