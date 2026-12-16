"""구글·빙 뉴스 검색이 실제로 되는지 점검(AI 호출 없음). Actions의 'Source test'에서 실행."""
import logging, sys
from datetime import timedelta
sys.path.insert(0, ".")
from monitor import sources
from monitor.common import load_yaml, now_kst
from monitor.run_daily import _OWN_MENTION_RE

logging.basicConfig(level=logging.INFO, format="%(message)s")
days = int(sys.argv[1]) if len(sys.argv) > 1 else 30
since = now_kst() - timedelta(days=days)
web = load_yaml("queries.yaml").get("web_search") or {}
for eng in web.get("engines", []):
    for q in web.get("queries", []):
        found = sources.WEB_ENGINES[eng](q, since, limit=8)
        hit = [it for it in found if _OWN_MENTION_RE.search(it["title"] + " " + it.get("description", ""))]
        print(f"[{eng}] {q}: {len(found)}건, 회사 언급 {len(hit)}건")
        for it in hit[:4]:
            print("   ", it["pub_date"][:10], it.get("press"), "|", it["title"][:50], "|", it["url"][:70])
