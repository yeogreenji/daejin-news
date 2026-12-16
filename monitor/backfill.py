"""지난 기간의 [회사 및 CEO] 기사를 한 번에 채워 넣는다(업계 기사는 대상 아님).
GitHub Actions의 'Backfill company news' 워크플로에서 호출: python -m monitor.backfill --days 30
기사는 발행일 날짜 파일에 들어간다."""
from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta

from . import llm
from . import run_daily as R
from .common import DAYS_DIR, KST, load_yaml, now_kst, read_json, settings, update_index, url_id, write_json

log = logging.getLogger("backfill")


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    a = ap.parse_args(argv)
    cfg, q = settings(), load_yaml("queries.yaml")
    now = now_kst()
    since = now - timedelta(days=a.days)
    own_groups = [dict(g, lookback_hours=0) for g in q["groups"] if g.get("section_hint") == "own"]
    web = dict(q.get("web_search") or {}, lookback_hours=0)
    items, stats = R.collect(since, now, cfg, {"groups": own_groups, "web_search": web, "rss": []})
    published = {r["url"] for p in DAYS_DIR.glob("*.json") for r in read_json(p, {}).get("items", [])}
    items = [it for it in items if R._own_title(it) and it["url"] not in published
             and not R._RANK_TITLE_RE.search(it["title"])]
    items = R.cluster_keep_own(items)
    for it in items:
        it["id"] = url_id(it["url"])
        it["section_hints"] = ["own"]
        it["triage"] = {"section": "own", "decision": "include", "importance": 5, "reason": "지난 기사 채움", "ai": True}
    log.info("지난 %d일 회사 기사 후보 %d건", a.days, len(items))
    if not items:
        return
    llm.DEADLINE[0] = None
    R.run_review(items, cfg)
    kept = []
    for it in items:
        r = it.get("review")
        if r is None or not r.get("keep"):
            if R._OWN_CORE_RE.search(it["title"]):
                r = it["review"] = R.no_ai_review(it, force=True)
            else:
                log.info("제외(%s): %s", (r or {}).get("reason", "AI 미판정"), it["title"][:50])
                continue
        r["section"], r["subsection"] = "own", "own"
        kept.append(it)
    R.verify_summaries([it for it in kept if not it["review"].get("no_ai")], cfg)
    by_day: dict[str, list] = {}
    for it in kept:
        rec = R.to_record(it)
        rec["tags"].append("지난 기사 채움")
        day = datetime.fromisoformat(it["pub_date"]).astimezone(KST).strftime("%Y-%m-%d")
        by_day.setdefault(day, []).append(rec)
    for day, recs in sorted(by_day.items()):
        path = DAYS_DIR / f"{day}.json"
        data = read_json(path, {"date": day, "items": [], "excluded": [], "stats": {}})
        have = {r["url"] for r in data["items"]}
        data["items"] = R.sort_records(data["items"] + [r for r in recs if r["url"] not in have])
        data.setdefault("stats", {})["kept"] = len(data["items"])
        write_json(path, data)
        log.info("%s: %d건 추가", day, len(recs))
    update_index()
    log.info("완료: %d일치, %d건", len(by_day), len(kept))


if __name__ == "__main__":
    main()
