"""같은 사안 묶기 점검(저장하지 않음): 지정한 날짜에 실렸거나 중복으로 빠진 업계 기사를 다시 묶어 대표 기사를 출력한다.
사용: python -m tools.group_check 2026-12-23"""
from __future__ import annotations

import json
import sys

from monitor import llm
from monitor.common import DAYS_DIR, settings
from monitor.run_daily import pick_representatives


def main():
    day = sys.argv[1]
    data = json.loads((DAYS_DIR / f"{day}.json").read_text(encoding="utf-8"))
    pool, seen = [], set()
    rows = data.get("items", []) + [e for e in data.get("excluded", []) if e.get("stage") in ("수동", "중복")]
    for n, r in enumerate(rows):
        if r.get("section", "industry") == "own" or r["url"] in seen:
            continue
        seen.add(r["url"])
        pool.append({"id": f"a{n}", "title": r["title"], "press": r.get("press", ""), "summary": r.get("summary", ""),
                     "importance": r.get("importance", 3)})
    groups = llm.group_events(pool)
    drop = pick_representatives(groups, pool, settings().get("major_press", []))
    by = {r["id"]: r for r in pool}
    print(f"기사 {len(pool)}건 → 묶음 {len(groups)}개, 제외 {len(drop)}건, 남는 기사 {len(pool) - len(drop)}건")
    for g in groups:
        keep = [i for i in g if i not in drop]
        print("\n[묶음] 대표:", by[keep[0]]["press"], "|", by[keep[0]]["title"][:50])
        for i in g:
            if i in drop:
                print("   - 제외:", by[i]["press"], "|", by[i]["title"][:50])
    print("\n[묶이지 않고 남는 기사]")
    in_g = {i for g in groups for i in g}
    for r in pool:
        if r["id"] not in in_g:
            print("   ·", r["press"], "|", r["title"][:50])


if __name__ == "__main__":
    main()
