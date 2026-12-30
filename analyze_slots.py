#!/usr/bin/env python3
"""
枠ごとの過去集計ツール
GitHub Actions の実行ログ（約90日残る）から「[診断] 空きの日時」の行を読み取り、
どの日・何時の枠が、いつ出て、いつ消えたかを集計します。
出力: slot_history.csv（一覧）と、実行サマリーの集計表。
"""
import ast
import csv
import datetime
import io
import os
import re
import statistics
import subprocess
import sys
import time
import zipfile
from collections import Counter, defaultdict

import requests

JST = datetime.timezone(datetime.timedelta(hours=9))
WD = "月火水木金土日"
START_DATE = os.environ.get("START_DATE") or "2026-12-23"
REPO = os.environ.get("GITHUB_REPOSITORY", "")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
API = "https://api.github.com"
GAP_MIN = 20          # この分数以上、観測が途切れたら別の「空き」とみなす
RUN_INTERVAL = 5      # 確認の間隔(分)。消えた時刻の見積もりに使う
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json"}

RE_SLOTS = re.compile(r"\[診断\] 空きの日時: (\[.*\])")
RE_DETAIL = re.compile(r"\[診断\] (\d+)件目で選んだ時刻: (\[.*\])")


# ---------- GitHub API ----------
def api_get(url, params=None):
    r = None
    for _ in range(6):
        r = requests.get(url, headers=HEADERS, params=params, timeout=90)
        remaining = r.headers.get("x-ratelimit-remaining")
        reset = int(r.headers.get("x-ratelimit-reset", "0") or 0)
        if r.status_code in (403, 429) and remaining == "0":
            wait = max(10, reset - int(time.time()) + 5)
            print(f"レート制限のため {wait} 秒待ちます")
            time.sleep(wait)
            continue
        if remaining is not None and int(remaining) < 10:
            wait = max(10, reset - int(time.time()) + 5)
            print(f"残りの回数が少ないため {wait} 秒待ちます")
            time.sleep(wait)
        return r
    return r


def list_runs(day: datetime.date):
    """その日(UTC)に作られた watch.yml の実行一覧"""
    runs, page = [], 1
    while True:
        r = api_get(f"{API}/repos/{REPO}/actions/workflows/watch.yml/runs", {
            "per_page": 100, "page": page, "status": "completed",
            "created": f"{day}T00:00:00Z..{day}T23:59:59Z"})
        if r.status_code != 200:
            print(f"実行一覧の取得に失敗: {r.status_code} {r.text[:100]}")
            break
        items = r.json().get("workflow_runs", [])
        runs += [(x["id"], x["created_at"]) for x in items]
        if len(items) < 100:
            break
        page += 1
    return runs


def get_log_text(run_id: int):
    r = api_get(f"{API}/repos/{REPO}/actions/runs/{run_id}/logs")
    if r.status_code != 200:
        return None
    try:
        z = zipfile.ZipFile(io.BytesIO(r.content))
    except Exception:
        return None
    return "\n".join(z.read(n).decode("utf-8", "replace") for n in z.namelist() if n.endswith(".txt"))


# ---------- 履歴から「空きがあった時間帯」を割り出す（確認するログを絞るため） ----------
def open_windows():
    def git(*a):
        return subprocess.run(["git", *a], capture_output=True, text=True, check=True).stdout
    import json
    try:
        lines = git("log", "--reverse", "--format=%H\t%cI", "--", "state.json").strip().splitlines()
    except Exception:
        return None
    prev, started, wins = {}, {}, []
    for ln in lines:
        h, iso = ln.split("\t")
        t = datetime.datetime.fromisoformat(iso).astimezone(JST)
        try:
            data = json.loads(git("show", f"{h}:state.json"))
        except Exception:
            continue
        for label, v in data.items():
            is_open = bool(v.get("open")) if isinstance(v, dict) else bool(v)
            was = prev.get(label, False)
            if is_open and not was:
                started[label] = t
            elif was and not is_open and label in started:
                wins.append((started.pop(label), t))
            prev[label] = is_open
    now = datetime.datetime.now(JST)
    wins += [(s, now) for s in started.values()]
    return wins or None


# ---------- ログの解析 ----------
def parse_log(text: str):
    slots, details = None, {}
    for line in text.splitlines():
        m = RE_SLOTS.search(line)
        if m:
            try:
                slots = ast.literal_eval(m.group(1))
            except Exception:
                pass
        m = RE_DETAIL.search(line)
        if m:
            try:
                details[int(m.group(1))] = ast.literal_eval(m.group(2))
            except Exception:
                pass
    return slots, details


def target_date(label_date: str, run_dt: datetime.datetime) -> datetime.date:
    mo, d = re.match(r"(\d{1,2})/(\d{1,2})", label_date).groups()
    base = run_dt.date()
    t = datetime.date(base.year, int(mo), int(d))
    if (t - base).days < -180:
        t = datetime.date(base.year + 1, int(mo), int(d))
    return t


def main() -> int:
    start = datetime.datetime.fromisoformat(START_DATE).replace(tzinfo=JST)
    today = datetime.datetime.now(JST).date()
    wins = open_windows()

    # 1) 対象の実行を集める
    runs, day = [], start.astimezone(datetime.timezone.utc).date() - datetime.timedelta(days=0)
    while day <= today:
        runs += list_runs(day)
        day += datetime.timedelta(days=1)
    cand = []
    for rid, created in runs:
        t = datetime.datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(JST)
        if t < start:
            continue
        if wins and not any(s - datetime.timedelta(minutes=10) <= t <= e + datetime.timedelta(minutes=10) for s, e in wins):
            continue
        cand.append((t, rid))
    cand.sort()
    scope = "空きがあった時間帯に絞り込み" if wins else "絞り込みなし"
    print(f"確認する実行: {len(cand)}件（期間内の全{len(runs)}件のうち・{scope}）")

    # 2) ログから枠を読み取る
    obs = defaultdict(list)  # 枠 -> [(時刻, 種類, 対象日)]
    n_with, n_without = 0, 0
    for i, (t, rid) in enumerate(cand, 1):
        text = get_log_text(rid)
        if text is None:
            continue
        slots, details = parse_log(text)
        if not slots:
            n_without += 1
            continue
        n_with += 1
        for k, x in enumerate(slots, 1):
            times = "・".join(details.get(k) or []) or x["time"]
            td = target_date(x["date"], t)
            obs[(td, times)].append((t, x["kind"]))
        if i % 50 == 0:
            print(f"  {i}/{len(cand)} 件処理")
    print(f"枠の日時が読めた実行: {n_with}件 / 読めなかった実行: {n_without}件（古い版で記録なし）")

    # 3) 枠ごとに「出た→消えた」にまとめる
    eps = []
    for (td, times), lst in obs.items():
        lst.sort()
        cur = [lst[0]]
        groups = []
        for a in lst[1:]:
            if (a[0] - cur[-1][0]).total_seconds() / 60 > GAP_MIN:
                groups.append(cur)
                cur = [a]
            else:
                cur.append(a)
        groups.append(cur)
        for g in groups:
            s, e = g[0][0], g[-1][0] + datetime.timedelta(minutes=RUN_INTERVAL)
            mins = max(RUN_INTERVAL, round((e - s).total_seconds() / 60))
            kind = Counter(k for _, k in g).most_common(1)[0][0]
            eps.append({"td": td, "times": times, "kind": kind, "s": s, "e": e, "mins": mins,
                        "lead": (td - s.date()).days})
    eps.sort(key=lambda x: x["s"])

    with open("slot_history.csv", "w", encoding="utf-8", newline="") as f:
        f.write("\ufeff")
        w = csv.writer(f)
        w.writerow(["対象の日", "曜日", "対象の時刻", "種類", "空きが出た時刻", "出た曜日", "出た時", "消えた時刻", "残った分数", "何日前に出たか"])
        for x in eps:
            w.writerow([x["td"], WD[x["td"].weekday()], x["times"], x["kind"], x["s"].strftime("%Y-%m-%d %H:%M"),
                        WD[x["s"].weekday()], x["s"].hour, x["e"].strftime("%Y-%m-%d %H:%M"), x["mins"], x["lead"]])

    # 4) 集計
    out = [f"## 枠ごとの集計\n\n期間: {start:%Y-%m-%d} 以降 / 枠の空きが出た回数: **{len(eps)}回**"]
    out.append(f"\n※ 枠の日時が記録されていた実行 {n_with}件 / 記録のない実行 {n_without}件（古い版のため）\n")
    if eps:
        out.append("### 対象の日別（その日の枠が空いた回数）\n\n| 対象の日 | 回数 |\n|---|---|")
        for d, c in sorted(Counter(x["td"] for x in eps).items()):
            out.append(f"| {d:%m/%d}({WD[d.weekday()]}) | {c} |")
        out.append("\n### 対象の時刻別（どの時刻の枠が空きやすいか）\n\n| 時刻 | 回数 |\n|---|---|")
        for t, c in sorted(Counter((re.match(r"(\d{1,2}):", x["times"]) or re.match(r"(.*)", x["times"])).group(1) + "時台" for x in eps).items()):
            out.append(f"| {t} | {c} |")
        lead = Counter("当日" if x["lead"] <= 0 else "1日前" if x["lead"] == 1 else "2〜3日前" if x["lead"] <= 3 else "4日以上前" for x in eps)
        out.append("\n### 何日前に空きが出たか（キャンセルの時期）\n\n| 時期 | 回数 | 残った時間の中央値 |\n|---|---|---|")
        for name in ["当日", "1日前", "2〜3日前", "4日以上前"]:
            ms = [x["mins"] for x in eps if ("当日" if x["lead"] <= 0 else "1日前" if x["lead"] == 1 else "2〜3日前" if x["lead"] <= 3 else "4日以上前") == name]
            if ms:
                out.append(f"| {name} | {len(ms)} | {statistics.median(ms):.0f}分 |")
        out.append("\n### 空きが出た時間帯\n\n| 時 | 回数 |\n|---|---|")
        for h, c in sorted(Counter(x["s"].hour for x in eps).items()):
            out.append(f"| {h}時台 | {c} |")
        rep = [(k, c) for k, c in Counter((x["td"], x["times"]) for x in eps).items() if c >= 2]
        if rep:
            out.append("\n### 何度も空いた枠\n\n| 枠 | 回数 |\n|---|---|")
            for (d, t), c in sorted(rep, key=lambda z: -z[1])[:15]:
                out.append(f"| {d:%m/%d}({WD[d.weekday()]}) {t} | {c} |")
        out.append("\n### 一覧（新しい順・最大40件）\n\n| 枠 | 出た時刻 | 残り | 何日前 |\n|---|---|---|---|")
        for x in list(reversed(eps))[:40]:
            out.append(f"| {x['td']:%m/%d}({WD[x['td'].weekday()]}) {x['times']} | {x['s']:%m/%d %H:%M} | {x['mins']}分 | {x['lead']}日前 |")
    text = "\n".join(out)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
