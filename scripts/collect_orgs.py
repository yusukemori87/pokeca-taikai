#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tonamel の「主催者ページ」を巡回して、その主催者の大会を全部拾う。

なぜこれが要るのか:
  一度でも掲載できた主催者は、Tonamel上の主催者ページ(organization)が分かっている。
  そのページには、その人が立てた大会が並ぶ。つまり
  「主催者を1人見つけたら、その人の次回以降の大会は自動で拾える」経路になる。

  この経路は Twitter を一切使わない。twitterapi.io が止まっていても動く。
  実際に twitterapi.io が「成功応答なのに中身が空」で止まった際、
  収集が丸ごと止まってしまったので、独立した経路として用意した。

主催者ページもJavaScript描画なので、素のHTTPでは空。ヘッドレスブラウザで描画する。
取れたIDは data/pending.json に積み、続く collect.py が詳細を取得する。

  python scripts/collect_orgs.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
JST = timezone(timedelta(hours=9))

# 巡回する主催者ページ数の上限（多すぎると1回の実行が長くなる）
MAX_ORGS = int(os.environ.get("ORG_PAGE_LIMIT", "120"))
# 1ページあたりのスクロール回数。主催者ページは件数が少ないので浅くてよい。
# 100人以上を巡回するので、1人あたりの時間がそのまま実行時間に効く。
MAX_SCROLL = int(os.environ.get("ORG_MAX_SCROLL", "5"))
# 巡回全体の時間予算（秒）。毎日走るので、途中で切り上げても翌日続きが回る。
TIME_BUDGET_SEC = int(os.environ.get("ORG_TIME_BUDGET", "900"))
# 1時間ごとの軽量実行では、毎回同じ上位N人を見ても意味がない。
# 時刻で区画を切り替え、数時間で全員を一巡させる。
ROTATE_BY_HOUR = os.environ.get("ORG_ROTATE_BY_HOUR") == "1"
# ローテーションの対象にする上位何人までか。0なら全員。
# 主催者は400人以上いるが、大半は過去に1回だけ開催した店。
# 毎時の巡回では「よく開催する人」に絞ったほうが、新着を早く拾える。
ORG_POOL = int(os.environ.get("ORG_POOL", "0"))
# Tonamelのページ内リンクに現れる「大会IDではない語」。ゴミIDとして積むと
# 取得失敗が積み上がるので弾く（実際に "index" や "_competitionId" が混入した）。
NOT_AN_ID = {"index", "create", "search", "detail", "edit", "admin", "login",
             "entry", "result", "results", "about", "terms", "privacy",
             "organize", "organization", "competition", "competitions"}
# Nuxtの動的ルート名 "/competition/_competitionId" を拾わないよう英数字のみに限定する
COMP_RE = re.compile(r"/competition/([A-Za-z0-9]{5,12})")
ORG_RE = re.compile(r"tonamel\.com/organization/([A-Za-z0-9]{4,12})")
STATS_PAST = [0]   # 日付で弾いた過去大会の数（ログ用）
LAST_RAW = [0]     # 直前のページで見えた大会IDの数（過去分を含む）。ページ構造の異常検知に使う


# 主催者ページの大会カードには開催日が「2026/12/20(日)」の形で出ている。
# 2026-12-06 追加: 過去の大会まで全部 pending に積んでいたため、毎時3,000件以上の
# 過去大会を取りに行き、毎時実行が1時間を超えて打ち切られていた。日付で先に弾く。
CARD_DATE_RE = re.compile(r"(20\d\d)/(\d{1,2})/(\d{1,2})")
CARDS_JS = ("els => els.map(e => [e.getAttribute('href') || '', "
            "(e.innerText || '').slice(0, 300)])")


def log(m: str) -> None:
    print(f"[{datetime.now(JST):%H:%M:%S}] {m}", flush=True)


def card_dates(page) -> dict[str, str]:
    """ページ内の大会カードから {大会ID: 'YYYY-MM-DD'} を作る。日付が読めないものは入れない。"""
    out: dict[str, str] = {}
    try:
        cards = page.eval_on_selector_all("a[href*='/competition/']", CARDS_JS)
    except Exception:  # noqa: BLE001
        return out
    for href, text in cards:
        m = COMP_RE.search(href or "")
        d = CARD_DATE_RE.search(text or "")
        if m and d:
            out[m.group(1)] = f"{d.group(1)}-{int(d.group(2)):02d}-{int(d.group(3)):02d}"
    return out


def org_urls() -> list[str]:
    """掲載済みの大会から主催者ページのURLを集める。よく主催する人を先に回る。"""
    try:
        doc = json.loads((DATA / "events.json").read_text("utf-8"))
        events = doc["events"]
    except Exception:  # noqa: BLE001
        return []
    ids: Counter = Counter()
    for e in events:
        m = ORG_RE.search(e.get("organizer_url") or "")
        if m:
            ids[m.group(1)] += 1
    ranked = [f"https://tonamel.com/organization/{i}" for i, _ in ids.most_common()]
    if not ranked:
        return []
    if not ROTATE_BY_HOUR and len(ranked) > MAX_ORGS // 2:
        # 日次・週次: 半分は「よく開催する人」、残り半分は日替わりで「それ以外の全員」。
        # 以前は毎日同じ上位120人だけを回っていたため、開催の少ない主催者や
        # 掲載中の大会が一度途切れた主催者の次の大会を、主催者ページ経由では拾えなかった。
        head = ranked[:MAX_ORGS // 2]
        registry = doc.get("org_registry") or {}
        seen = {u.rsplit("/", 1)[1] for u in ranked}
        extra = sorted((i for i in registry if i not in seen),
                       key=lambda i: (registry[i], i), reverse=True)
        tail = ranked[MAX_ORGS // 2:] + [f"https://tonamel.com/organization/{i}" for i in extra]
        size = MAX_ORGS - len(head)
        if tail and size > 0:
            blocks = (len(tail) + size - 1) // size
            b = datetime.now(JST).toordinal() % blocks
            log(f"  上位{len(head)}人 ＋ 残り{len(tail)}人を{blocks}日で一巡（今日は第{b + 1}区画）")
            return head + tail[b * size:(b + 1) * size]
        return head
    if ROTATE_BY_HOUR and ORG_POOL:
        ranked = ranked[:ORG_POOL]
    if ROTATE_BY_HOUR and len(ranked) > MAX_ORGS:
        # 全体を MAX_ORGS 人ずつの区画に割り、いまの時刻で区画を選ぶ。
        # 例: 150人を30人ずつ→5区画。5時間で全員を一巡する。
        blocks = (len(ranked) + MAX_ORGS - 1) // MAX_ORGS
        b = datetime.now(JST).hour % blocks
        log(f"  ローテーション: 全{len(ranked)}人を{blocks}区画に分割 → 第{b + 1}区画を巡回")
        return ranked[b * MAX_ORGS:(b + 1) * MAX_ORGS]
    return ranked[:MAX_ORGS]


def collect(page, url: str) -> set[str]:
    """主催者ページから、これから開催される（または日付が読めない）大会IDを返す。"""
    ids: set[str] = set()
    dates: dict[str, str] = {}
    today = datetime.now(JST).strftime("%Y-%m-%d")
    try:
        page.goto(url, timeout=20000, wait_until="domcontentloaded")
    except Exception as e:  # noqa: BLE001
        log(f"  読み込み失敗 {url}: {str(e)[:70]}")
        LAST_RAW[0] = 0
        return ids
    page.wait_for_timeout(2500)

    last = -1
    for i in range(MAX_SCROLL):
        ids |= {c for c in COMP_RE.findall(page.content()) if c.lower() not in NOT_AN_ID}
        dates.update(card_dates(page))
        # カードは開催日の新しい順。過去の大会が見えたら、それ以上さかのぼる必要はない
        if dates and min(dates.values()) < today:
            break
        # 「もっと見る」を探す処理は当たらないと待ち時間だけ食う。
        # 100人以上を巡回するので、増えなくなったときだけ試す。
        if len(ids) == last:
            try:
                b = page.get_by_text("もっと見る", exact=False).first
                if b.is_visible(timeout=400):
                    b.click(timeout=1500)
                    page.wait_for_timeout(1200)
            except Exception:  # noqa: BLE001
                pass
        page.mouse.wheel(0, 16000)
        page.wait_for_timeout(800)
        if len(ids) == last and i > 1:
            break
        last = len(ids)
    ids |= {c for c in COMP_RE.findall(page.content()) if c.lower() not in NOT_AN_ID}
    dates.update(card_dates(page))
    LAST_RAW[0] = len(ids)
    past = {c for c in ids if dates.get(c, "9999") < today}
    STATS_PAST[0] += len(past)
    return ids - past


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001
        log("playwright が入っていません。スキップします。")
        return 0

    urls = org_urls()
    if not urls:
        log("主催者ページのURLが1件もありません。events.json を確認してください。")
        return 0
    log(f"■ 主催者ページを {len(urls)}件 巡回します")

    all_ids: set[str] = set()
    empty = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        ctx = browser.new_context(
            locale="ja-JP",
            user_agent="Mozilla/5.0 (compatible; PokecaJishuBot/1.0; +pokeca-taikai)",
            viewport={"width": 1280, "height": 2000},
        )
        page = ctx.new_page()
        started = time.monotonic()
        done = 0
        for n, u in enumerate(urls, 1):
            # 全体の時間予算。1人あたりが遅いと全体が何時間にもなりうるので、
            # 決めた時間で必ず切り上げる。残りは翌日の実行に回る（毎日走るので問題ない）。
            if time.monotonic() - started > TIME_BUDGET_SEC:
                log(f"  時間の上限({TIME_BUDGET_SEC}秒)に達したので"
                    f"{n - 1}/{len(urls)}人で切り上げます。残りは次回に回します。")
                break
            got = collect(page, u)
            done = n
            if not LAST_RAW[0]:
                empty += 1
            all_ids |= got
            if n % 20 == 0:
                log(f"  {n}/{len(urls)}件 巡回 … 累計 大会ID {len(all_ids)}件")
        browser.close()
    urls = urls[:done] if done else urls

    log(f"■ 主催者ページから回収した大会ID: {len(all_ids)}件"
        f"（過去の大会 {STATS_PAST[0]}件は除外 / 1件も取れなかった主催者 {empty}/{len(urls)}）")
    # 全滅は「ページ構造が変わった」サイン。黙って0件で終わらせない。
    if empty == len(urls):
        log("  ★異常: すべての主催者ページで0件でした。ページ構造が変わった可能性があります。")
        return 0

    known: set[str] = set()
    try:
        known = {e["id"] for e in json.loads(
            (DATA / "events.json").read_text("utf-8"))["events"]}
    except Exception:  # noqa: BLE001
        pass
    try:
        pending = json.loads((DATA / "pending.json").read_text("utf-8"))
    except Exception:  # noqa: BLE001
        pending = {}

    added = 0
    for cid in sorted(all_ids):
        if cid in known or cid in pending:
            continue
        pending[cid] = {"id": None, "text": "", "createdAt": "",
                        "url": None, "author": {}, "_source": "tonamel_org"}
        added += 1
    (DATA / "pending.json").write_text(
        json.dumps(pending, ensure_ascii=False, indent=1), "utf-8")
    log(f"■ 新規 {added}件を pending に追加（既知 {len(all_ids) - added}件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
