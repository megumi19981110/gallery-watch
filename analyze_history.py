#!/usr/bin/env python3
"""
過去の集計ツール
リポジトリに残っている state.json の保存履歴（git log）から、
「空きが出た時刻」「消えた時刻」「どれくらい残ったか」を割り出して集計します。
出力: history.csv（一覧）と、画面/実行サマリーに曜日別・時間帯別の集計。
"""
import csv
import datetime
import json
import os
import statistics
import subprocess
import sys
from collections import Counter

JST = datetime.timezone(datetime.timedelta(hours=9))
WD = "月火水木金土日"
START_DATE = os.environ.get("START_DATE") or "2026-12-23"  # この日(日本時間0時)以降に出た空きだけ集計


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def open_flags(raw: str) -> dict:
    """state.json の中身から {メニュー名: 空きありか} を取り出す（古い形式にも対応）"""
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    flags = {}
    for label, v in data.items():
        flags[label] = bool(v.get("open")) if isinstance(v, dict) else bool(v)
    return flags


def main() -> int:
    lines = git("log", "--reverse", "--format=%H\t%cI", "--", "state.json").strip().splitlines()
    if not lines:
        print("state.json の履歴がありません")
        return 1

    prev, started, episodes = {}, {}, []
    last_time = None
    for ln in lines:
        h, iso = ln.split("\t")
        t = datetime.datetime.fromisoformat(iso).astimezone(JST)
        last_time = t
        try:
            flags = open_flags(git("show", f"{h}:state.json"))
        except subprocess.CalledProcessError:
            continue
        for label, is_open in flags.items():
            was = prev.get(label, False)
            if is_open and not was:
                started[label] = t
            elif was and not is_open and label in started:
                episodes.append((label, started.pop(label), t))
        prev.update(flags)

    start = datetime.datetime.fromisoformat(START_DATE).replace(tzinfo=JST)
    episodes = [e for e in episodes if e[1] >= start]
    still_open = [(l, s) for l, s in started.items() if s >= start]

    rows = []
    for label, s, e in episodes:
        mins = round((e - s).total_seconds() / 60)
        rows.append([s.strftime("%Y-%m-%d %H:%M"), WD[s.weekday()], s.hour, e.strftime("%Y-%m-%d %H:%M"), mins, label])
    for label, s in still_open:
        rows.append([s.strftime("%Y-%m-%d %H:%M"), WD[s.weekday()], s.hour, "（まだ空き中）", "", label])

    with open("history.csv", "w", encoding="utf-8", newline="") as f:
        f.write("\ufeff")
        w = csv.writer(f)
        w.writerow(["空きが出た時刻(日本時間)", "曜日", "時", "消えた時刻", "残った分数", "メニュー"])
        w.writerows(rows)

    out = []
    out.append(f"## 集計結果\n\n集計の期間: {start:%Y-%m-%d} 以降 〜 {last_time:%Y-%m-%d %H:%M}（日本時間）")
    out.append(f"\n空きが出た回数: **{len(rows)}回**（うち消えたのを確認できたもの {len(episodes)}回）\n")

    if rows:
        wd = Counter(r[1] for r in rows)
        out.append("### 曜日別（空きが出た回数）\n\n| 曜日 | 回数 |\n|---|---|")
        for d in WD:
            out.append(f"| {d} | {wd.get(d, 0)} |")
        hr = Counter(r[2] for r in rows)
        out.append("\n### 時間帯別（空きが出た回数）\n\n| 時 | 回数 | |\n|---|---|---|")
        for h in range(24):
            if hr.get(h):
                out.append(f"| {h}時台 | {hr[h]} | {'█' * hr[h]} |")
        durs = [r[4] for r in rows if isinstance(r[4], int)]
        if durs:
            out.append(f"\n### 空きが残っていた時間\n\n- 中央値: **{statistics.median(durs):.0f}分**")
            out.append(f"- 平均: {statistics.mean(durs):.0f}分 / 最短: {min(durs)}分 / 最長: {max(durs)}分")
            out.append("- ※ 確認が約5分おきのため、±5〜10分の誤差があります")
        out.append("\n### 一覧（新しい順・最大30件）\n\n| 出た時刻 | 曜日 | 残った分数 |\n|---|---|---|")
        for r in list(reversed(rows))[:30]:
            out.append(f"| {r[0]} | {r[1]} | {r[4] if r[4] != '' else '空き中'} |")
    text = "\n".join(out)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
