#!/usr/bin/env python3
"""
アモーレ銀座ギャラリー 予約ページ監視ツール
プルダウンに「ポメラニアンもち」を含むメニューがあれば、それぞれのカレンダーを調べ、
空き(○/△)が出たら ntfy.sh で通知します。来年以降の個展にもそのまま使えます。

準備:
  pip install requests playwright
  playwright install chromium
実行:
  python watch_reservation.py           # 1回チェック（cron等で10分おきに）
  python watch_reservation.py --debug   # 動作確認用。画面の保存と判定結果の表示
"""
import json
import os
import pathlib
import sys

import requests
from playwright.sync_api import sync_playwright

URL = "https://airrsv.net/gallery-amoreginza/calendar"
KEYWORD = "ポメラニアンもち"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "CHANGE-ME-gallery-watch-xxxx")  # GitHubではSecretsから読み込み
HERE = pathlib.Path(__file__).parent
STATE_FILE = HERE / "state.json"

OPEN_SYMBOLS = ["○", "◯", "〇", "△", "◎"]  # カレンダーの「空きあり」記号
OPENERS = [None, "[role=combobox]", "[class*=select]", "[class*=dropdown]"]

COUNT_JS = """
(syms) => {
  const s = new Set(syms);
  let n = 0;
  document.querySelectorAll('td,button,a,span,div,li').forEach(e => {
    if (e.children.length === 0 && s.has(e.textContent.trim())) n++;
  });
  return n;
}
"""


STATS_JS = """
() => {
  const c = {};
  document.querySelectorAll('td,button,a,span,div,li').forEach(e => {
    if (e.children.length === 0) {
      const t = e.textContent.trim();
      if (t.length === 1) c[t] = (c[t] || 0) + 1;
    }
  });
  return c;
}
"""


ICON_JS = """
(texts) => {
  const norm = t => (t || '').replace(/\\s+/g, '');
  const cls = e => (e.className && e.className.baseVal !== undefined) ? e.className.baseVal : (e.className || '');
  const sig = e => [e.tagName, cls(e), ['src','alt','aria-label','title'].map(a => e.getAttribute(a) || '').join('|'),
                    e.tagName.toLowerCase() === 'svg' ? e.innerHTML.slice(0, 200) : ''].join('~');
  const out = {states: {}, legendRow: '', grid: ''};
  for (const t of texts) {
    const want = norm(t);
    const leaf = [...document.querySelectorAll('body *')].filter(e =>
      norm(e.textContent) === want && ![...e.children].some(c => norm(c.textContent) === want));
    const el = leaf[0];
    if (!el) { out.states[t] = {usable: false, count: 0}; continue; }
    const cell = el.closest('td,th,li') || el;
    if (!out.legendRow) out.legendRow = (cell.parentElement || cell).outerHTML.slice(0, 900);
    const prev = cell.previousElementSibling;
    const icon = prev ? (prev.querySelector('img,svg,i,span,div') || prev) : null;
    if (!icon) { out.states[t] = {usable: false, count: 0}; continue; }
    const s = sig(icon);
    const distinct = /[A-Za-z0-9\\u3040-\\u9fff]/.test(s.split('~').slice(1).join(''));
    const count = distinct ? [...document.querySelectorAll(icon.tagName)].filter(e => sig(e) === s).length : 0;
    out.states[t] = {usable: distinct, count: count, sig: s.slice(0, 160)};
  }
  const tm = [...document.querySelectorAll('body *')].find(e =>
    e.children.length === 0 && /^\\d{1,2}:\\d{2}/.test(e.textContent.trim()));
  if (tm) out.grid = ((tm.closest('tr') || tm.parentElement).outerHTML || '').slice(0, 1200);
  return out;
}
"""

LEGEND_OPEN = ["予約可能な時間があります", "残りわずか"]  # 凡例の「空きあり」の2種類


def list_labels(page) -> list[str]:
    """KEYWORDを含むメニュー名を全部集める（プルダウンの種類を問わない）"""
    labels = []
    for sel in page.locator("select").all():
        for t in sel.locator("option").all_text_contents():
            if KEYWORD in t:
                labels.append(t.strip())
    if labels:
        return list(dict.fromkeys(labels))
    for opener in OPENERS:
        try:
            if opener:
                page.locator(opener).first.click(timeout=3000)
            texts = page.get_by_text(KEYWORD).all_text_contents()
            if texts:
                return list(dict.fromkeys(t.strip() for t in texts))
        except Exception:
            continue
    return []


CLICK_JS = """
(label) => {
  const norm = t => (t || '').replace(/\\s+/g, '');
  const want = norm(label);
  const hit = [...document.querySelectorAll('body *')].filter(e =>
    norm(e.textContent).includes(want) &&
    ![...e.children].some(c => norm(c.textContent).includes(want)));
  let n = 0;
  for (const e of hit) {
    const t = e.closest('li,a,button,label,[role=option],[role=menuitem],[role=radio],[onclick]') || e;
    t.click();
    n++;
  }
  return n;
}
"""

DIAG_JS = """
(kw) => {
  const norm = t => (t || '').replace(/\\s+/g, '');
  const hit = [...document.querySelectorAll('body *')].filter(e =>
    norm(e.textContent).includes(kw) &&
    ![...e.children].some(c => norm(c.textContent).includes(kw)));
  const d = e => e ? `${e.tagName.toLowerCase()}.${(e.className || '').toString().slice(0, 40)}` : '-';
  return {
    select数: document.querySelectorAll('select').length,
    combobox数: document.querySelectorAll('[role=combobox]').length,
    一致: hit.slice(0, 4).map(e => ({
      要素: d(e), 親: d(e.parentElement), 祖父: d(e.parentElement && e.parentElement.parentElement),
      表示中: e.offsetParent !== null,
    })),
  };
}
"""


def select_label(page, label: str) -> bool:
    # 1) 標準のプルダウン(select)
    for sel in page.locator("select").all():
        if label in [o.strip() for o in sel.locator("option").all_text_contents()]:
            try:
                sel.select_option(label=label)
                return True
            except Exception:
                pass
    # 2) 独自の部品: 個展名を含む要素（と、その押せる親）をJavaScriptでクリック
    try:
        if page.evaluate(CLICK_JS, label) > 0:
            return True
    except Exception:
        pass
    # 3) 通常のクリック
    for opener in OPENERS:
        try:
            if opener:
                page.locator(opener).first.click(timeout=3000)
            target = page.get_by_text(label, exact=True).first
            if target.count():
                target.click(timeout=3000)
                return True
        except Exception:
            continue
    return False


def check(debug: bool) -> dict[str, int]:
    """メニュー名 → 空き記号の数"""
    results = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(locale="ja-JP")
        page.goto(URL, wait_until="networkidle", timeout=45000)
        labels = list_labels(page)
        for i, label in enumerate(labels):
            page.goto(URL, wait_until="networkidle", timeout=45000)  # 毎回リセット
            ok = select_label(page, label)
            print(f"[診断] メニュー選択: {'成功' if ok else '失敗'}")
            if not ok:
                print("[診断] ページ構造:", page.evaluate(DIAG_JS, KEYWORD))
                results[label] = 0
                continue
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(1500)
            sym = page.evaluate(COUNT_JS, OPEN_SYMBOLS)
            icon = page.evaluate(ICON_JS, LEGEND_OPEN)
            print("[診断] 凡例アイコン:", json.dumps(icon["states"], ensure_ascii=False))
            print("[診断] 凡例の構造:", icon["legendRow"])
            print("[診断] カレンダー1行目:", icon["grid"])
            icon_n = sum(max(0, v["count"] - 1) for v in icon["states"].values() if v.get("usable"))
            results[label] = sym + icon_n
            print("[診断] 1文字の表示の数:", page.evaluate(STATS_JS))
            print("[診断] 画面テキスト(先頭):", page.inner_text("body")[:700].replace("\n", " / "))
            if debug:
                page.screenshot(path=str(HERE / f"debug_{i}.png"), full_page=True)
                (HERE / f"debug_{i}.html").write_text(page.content(), encoding="utf-8")
        browser.close()
    return results


def notify(message: str) -> None:
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={
            "Title": "予約に空きが出ました".encode("utf-8"),
            "Click": URL,
            "Priority": "high",
        },
        timeout=15,
    )


def main() -> int:
    debug = "--debug" in sys.argv
    try:
        results = check(debug)
    except Exception as e:
        print(f"取得失敗: {e}", file=sys.stderr)
        return 1

    if not results:
        print(f"「{KEYWORD}」を含むメニューは今ありません")
    for label, n in results.items():
        print(f"{label}: 空き記号 {n} 個")
    if debug:
        print("debug_*.png / debug_*.html を保存しました")
        return 0

    prev = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    for label, n in results.items():
        if n > 0 and not prev.get(label):  # 空きなし→空きありの時だけ通知
            notify(f"{label}\nに空きが出ました！\n{URL}")
            print(f"通知: {label}")
    STATE_FILE.write_text(json.dumps({l: n > 0 for l, n in results.items()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
