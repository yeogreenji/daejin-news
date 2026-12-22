"""이미 실린 기사에 기자명을 채운다(기자명이 비어 있는 기사만 원문을 다시 읽음).
사용: python -m tools.fill_reporters [--days 14]"""
from __future__ import annotations

import argparse
import json
import logging

from monitor.common import DAYS_DIR
from monitor.fetch import _from_original, _get, find_reporter

log = logging.getLogger("fill_reporters")


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14, help="최근 며칠치 파일을 볼지")
    args = ap.parse_args(argv)
    files = sorted(DAYS_DIR.glob("*.json"))[-args.days:]
    total = found = 0
    for f in files:
        data = json.loads(f.read_text(encoding="utf-8"))
        changed = False
        for it in data.get("items", []):
            if it.get("reporter") or "news.google.com" in it.get("url", ""):
                continue
            total += 1
            html = _get(it["url"])
            if not html:
                continue
            body, _ = _from_original(html)
            rep = find_reporter(html, body)
            if rep:
                it["reporter"] = rep
                found += 1
                changed = True
                log.info("%s | %s | %s", rep, it.get("press"), it["title"][:40])
        if changed:
            f.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("기자명 채움: %d건 중 %d건", total, found)


if __name__ == "__main__":
    main()
