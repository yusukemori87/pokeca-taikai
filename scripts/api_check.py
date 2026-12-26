#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
twitterapi.io が使える状態かを1時間ごとに確認する。

いま起きている症状は「HTTP 200 で成功と返るのに中身が空」。
エラーにならないので、実際にデータが返るかどうかで判定する。

判定に使うのは、投稿が多く確実に結果が返るはずのアカウントと、
ヒットして当然の一般的なキーワード。両方とも空なら異常とみなす。

結果は data/api_status.json に残す。
サービス終了が明示されたときは、その結果を保持して以後のリクエストを止める。
「異常 → 正常」に変わったときだけ .trigger を更新して収集を自動再開する。
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
JST = timezone(timedelta(hours=9))
KEY = os.environ.get("TWITTERAPI_IO_KEY", "").strip()
SEARCH = "https://api.twitterapi.io/twitter/tweet/advanced_search"
TIMELINE = "https://api.twitterapi.io/twitter/user/last_tweets"
BY_ID = "https://api.twitterapi.io/twitter/tweets"

# 復旧確認に使う「必ず結果が返るはず」の対象
PROBE_HANDLE = "deregmu_og"          # 以前は40件返っていた
PROBE_QUERY = "ポケモンカード"          # 一般的すぎて0件はありえない
PROBE_TWEET = "2081303514899456480"  # 実在が確実なツイート


def probe(light: bool = False) -> dict:
    """
    light=True（前回が正常）のときは「実在ツイート1件のID直引き」だけにする。
    料金は最低の15クレジット/回（約$0.1/月）。検索とタイムラインは1回で最大600クレジット
    かかり、毎時だと月$4以上になるため、異常が続いている間だけ使う。
    """
    since = (datetime.now(JST) - timedelta(days=30)).strftime("%Y-%m-%d")
    out: dict = {"checked_at": datetime.now(JST).isoformat(), "light": light}

    def get(url, params):
        try:
            r = requests.get(url, params=params, headers={"X-API-Key": KEY}, timeout=30,
                             allow_redirects=False)
            body = (r.json() if r.headers.get(
                "content-type", "").startswith("application/json") else {})
            return r.status_code, body if isinstance(body, dict) else {}
        except Exception as e:  # noqa: BLE001
            return None, {"_err": str(e)[:120]}

    def discontinued(status, body):
        # 個別の投稿の削除や一時的な障害では、次回の確認を止めない。
        if status == 410 and body.get("code") == "service_discontinued":
            out.update(ok=False, reason="service_discontinued")
            return True
        return False

    st, b = get(BY_ID, {"tweet_ids": PROBE_TWEET})
    out["by_id"] = {"status": st, "n": len(b.get("tweets") or [])}
    if discontinued(st, b):
        return out
    if light:
        out["ok"] = bool(out["by_id"]["n"])
        return out

    time.sleep(6)
    st, b = get(SEARCH, {"query": f"{PROBE_QUERY} since:{since}", "queryType": "Latest"})
    out["search"] = {"status": st, "n": len(b.get("tweets") or [])}
    if discontinued(st, b):
        return out
    time.sleep(6)

    st, b = get(TIMELINE, {"userName": PROBE_HANDLE})
    tws = (b.get("data") or {}).get("tweets") if isinstance(b.get("data"), dict) else None
    out["timeline"] = {"status": st, "n": len(tws or b.get("tweets") or [])}
    if discontinued(st, b):
        return out

    # 検索かタイムラインのどちらかが結果を返せば「使える」とみなす
    out["ok"] = bool(out["search"]["n"] or out["timeline"]["n"])
    return out


def main() -> int:
    DATA.mkdir(parents=True, exist_ok=True)
    if not KEY:
        print("APIキーが未設定のため確認できません")
        return 0

    prev = {}
    try:
        prev = json.loads((DATA / "api_status.json").read_text("utf-8"))
    except Exception:  # noqa: BLE001
        pass

    if prev.get("reason") == "service_discontinued":
        print("twitterapi.io はサービスを終了したため、再確認を省略します。")
        return 0

    was_ok = bool(prev.get("ok"))
    # 前回正常なら軽い確認だけ。異常を検知したら次の回から詳しい確認に戻る
    cur = probe(light=was_ok)
    cur["previous_ok"] = was_ok
    cur["recovered"] = (not was_ok) and cur["ok"]
    (DATA / "api_status.json").write_text(
        json.dumps(cur, ensure_ascii=False, indent=2), "utf-8")

    if cur.get("reason") == "service_discontinued":
        print("twitterapi.io はサービスを終了しました（HTTP 410）。自動復旧の確認を停止します。")
        return 0

    mark = "正常" if cur["ok"] else "異常（成功応答だが中身が空）"
    print(f"[{cur['checked_at'][:16]}] twitterapi.io: {mark}")
    print(f"  検索={cur.get('search', '-')} タイムライン={cur.get('timeline', '-')} ID直引き={cur['by_id']}")

    if cur["recovered"]:
        print("★ 復旧を検出しました。収集を自動的に再開します。")
        (ROOT / ".trigger").write_text(
            f"auto: api recovered at {cur['checked_at']}\n", "utf-8")
    elif not cur["ok"]:
        print("  まだ復旧していません。1時間後に再確認します。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
