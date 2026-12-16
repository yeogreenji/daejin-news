"""네트워크·API 없이 파이프라인 흐름 점검 (가짜 응답 사용).
실행: python -m tests.test_offline  (저장소 최상위 폴더에서)"""
import json, shutil, tempfile
from pathlib import Path
import monitor.common as C

tmp = Path(tempfile.mkdtemp())
C.DAYS_DIR = tmp / "days"; C.DATA_DIR = tmp; C.STATE_FILE = tmp / "state.json"
import monitor.run_daily as R
R.DAYS_DIR = C.DAYS_DIR; R.STATE_FILE = C.STATE_FILE
import monitor.sources as S, monitor.llm as L

now = C.now_kst()
BODY = {
    "a1": "한국거래소 코스닥시장위원회는 A사에 대해 상장폐지를 결정했다. A사는 감사의견 거절을 받은 뒤 개선기간을 부여받았으나 재감사에서도 적정 의견을 받지 못했다. 회사는 법원에 상장폐지 결정 효력정지 가처분을 신청할 계획이다. 정리매매는 가처분 결과가 나올 때까지 보류된다. 소액주주 연대는 거래소 앞에서 집회를 열었다. 거래소는 개선계획 이행 여부를 심의한 결과 기업의 계속성을 인정하기 어렵다고 판단했다. A사는 지난해 매출이 전년보다 40% 줄었고 영업손실이 3년째 이어졌다. 회사는 신규 투자 유치와 자산 매각으로 재무구조를 개선하겠다는 입장이다. 법원 심문기일은 이달 말로 잡혔다. ",
    "o1": "대진첨단소재는 법원에 상장폐지 결정 효력정지 가처분을 신청했다고 공시했다. 회사 측은 재무 개선 계획을 이행하고 있다고 설명했다. 거래소는 법원 결정이 나올 때까지 정리매매 절차를 보류한다. 유성준 대표는 법정에서 사실관계를 소명하고 있다고 회사는 전했다. 투자자들은 심리 일정에 주목하고 있다. ",
    "o3": "대진첨단소재는 법원에 상장폐지 결정 효력정지 가처분을 신청했다고 공시했다. 회사 측은 재무 개선 계획을 이행하고 있다고 설명했다. 거래소는 법원 결정이 나올 때까지 정리매매 절차를 보류한다. ",
    "o2": "대진첨단소재 주가가 거래정지 직전까지 약세를 이어갔다는 분석이 나왔다. 증권가에서는 전환사채 물량 부담을 원인으로 꼽았다. 회사 측은 사업은 정상 운영 중이라고 밝혔다. 케이이엠텍 지분 가치도 함께 거론됐다. 시장에서는 법원 판단을 기다리는 분위기다. ",
    "h1": "유성준 교수는 지역 대학에서 열린 심포지엄에서 기조 강연을 했다. 그는 인문학 교육의 중요성을 강조했다. 행사에는 학생 200여 명이 참석했다. 학교 측은 내년에도 행사를 이어갈 계획이다. 참석자들은 질의응답 시간을 가졌다. ",
    "t1": "검찰은 배터리 부품 설계 도면을 해외로 빼돌린 혐의로 B사 전 임원을 구속 기소했다. 검찰은 유출된 자료가 국가핵심기술에 해당한다고 보고 있다. 피고인 측은 해당 기술이 공개된 기술이라고 반박했다. 재판부는 다음 달 첫 공판을 연다. 산업통상자원부는 기술 해당 여부에 대한 의견을 제출할 예정이다. 검찰은 피고인이 퇴사 직전 설계 파일 수백 건을 개인 저장장치로 옮겼다고 밝혔다. B사는 내부 보안 점검 과정에서 이상 접속 기록을 확인해 수사를 의뢰했다. 업계에서는 이차전지 부품 분야의 인력 이동이 잦아 비슷한 분쟁이 늘고 있다고 본다. 산업기술보호법은 국가핵심기술을 해외로 유출하면 3년 이상 징역에 처하도록 한다. ",
}
def art(key, title, desc, press_domain):
    return {"title": title, "description": desc, "url": f"https://{press_domain}/{key}", "naver_url": None,
            "pub_date": now.isoformat(), "lang": "ko"}
OWN = [
    art("o1", "대진첨단소재, 상장폐지 효력정지 가처분 신청", "대진첨단소재는 법원에 상장폐지 결정 효력정지 가처분을 신청했다고 공시했다.", "www.yna.co.kr"),
    art("o2", "[특징주] 대진첨단소재, 거래정지 앞두고 약세", "대진첨단소재 주가가 약세를 이어갔다.", "www.mk.co.kr"),
    art("o3", "대진첨단소재, 상장폐지 효력정지 가처분 신청", "대진첨단소재는 법원에 상장폐지 결정 효력정지 가처분을 신청했다고 공시했다.", "www.edaily.co.kr"),
    art("h1", "유성준 교수, 인문학 심포지엄 기조 강연", "유성준 교수는 지역 대학에서 열린 심포지엄에서 기조 강연을 했다.", "www.local.co.kr"),
]
IND = [
    art("a1", "거래소, A사 상장폐지 결정…회사 “가처분 신청”", "한국거래소 코스닥시장위원회는 A사에 대해 상장폐지를 결정했다.", "www.hankyung.com"),
    art("t1", "배터리 부품 기술유출 혐의 B사 전 임원 구속 기소", "검찰은 배터리 부품 설계 도면을 해외로 빼돌린 혐의로 기술유출 사건을 기소했다.", "www.sedaily.com"),
    art("c1", "○○군 공무원 횡령 혐의 입건", "○○군청 공무원이 공금 횡령 혐의로 입건됐다.", "www.local.co.kr"),
    art("p1", "[포토] 상장폐지 규탄 집회", "상장폐지", "www.photo.co.kr"),
    art("s1", "[특징주] C사, 거래정지 해제 첫날 상한가", "C사 거래정지 해제", "www.stock.co.kr"),
]
def fake_search(q, since, limit):
    if q in ("대진첨단소재", "유성준 대진첨단소재", "유성준 대표 기술유출"):
        return [dict(x) for x in OWN]
    if q in ("상장폐지", "거래정지", "기술유출", "횡령"):
        return [dict(x) for x in IND]
    return []
S.naver_search = fake_search
S.rss_fetch = lambda url, since: []
S.WEB_ENGINES = {}

def key(it): return it["url"].rsplit("/", 1)[-1]
def fake_triage(items):
    out = {}
    for it in items:
        k = key(it)
        dec = "exclude" if k in ("c1", "h1") else "maybe"
        sec = "own" if k.startswith("o") or k == "h1" else "industry"
        out[it["id"]] = {"id": it["id"], "decision": dec, "section": sec, "importance": 5 if sec == "own" else 3, "reason": "테스트"}
    return out
def fake_review(items, max_chars, force=False, note="", task="review"):
    out = {}
    for it in items:
        k = key(it)
        body = BODY.get(k, "")
        sents = [x.strip() + "." for x in body.split(". ") if x.strip()]
        summ = " ".join(["**" + sents[0] + "**"] + sents[1:]) if sents else ""
        own = k.startswith("o")
        out[it["id"]] = {"id": it["id"], "keep": k not in ("h1", "o2"), "reason": "ok", "section": "own" if own else "industry",
                         "subsection": "own" if own else ("tech_leak" if k == "t1" else "listing"),
                         "importance": 5 if own else 4, "kind": "news", "press": it.get("press") or "테스트", "summary": summ}
    return out
L.triage = fake_triage
L.review_batch = fake_review
# AI가 회사 기사까지 '같은 사안'으로 빼라고 해도 회사 및 CEO 기사는 남아야 한다
L.dedupe = lambda today, recent, pairs=None, cross=None: [{"id": r["id"], "same_as": "x"} for r in today if r["section"] == "own"]
def fake_fetch(it):
    it.update(body=BODY.get(key(it), "") * 3, body_ok=True, press=it.get("press", ""))
    return it
R.fetch_article = fake_fetch

R.main(["--hours", "24"])
day = json.load(open(next(C.DAYS_DIR.glob("*.json")), encoding="utf-8"))
print(json.dumps(day["stats"], ensure_ascii=False))
for r in day["items"]:
    print(" 게재:", r["section"], r["subsection"], r["importance"], r["title"])
for r in day["excluded"]:
    print(" 제외:", r.get("stage"), r["title"], "|", r.get("reason"))
titles = {r["title"]: r for r in day["items"]}
assert any("가처분 신청" in t and r["section"] == "own" for t, r in titles.items()), "회사 기사 누락"
assert any("[특징주] 대진첨단소재" in t and r["section"] == "own" for t, r in titles.items()), "회사 주가 기사 누락"
assert not any("교수" in t for t in titles), "동명이인이 들어감"
assert not any("공무원" in t or "[포토]" in t or "C사" in t for t in titles), "업계 제외 대상이 들어감"
assert any(r["subsection"] == "tech_leak" for r in day["items"]) and any(r["subsection"] == "listing" for r in day["items"])
assert sum(1 for t in titles if "가처분 신청" in t and "대진" in t) == 1 and sum(1 for r in day["items"] if "대진첨단소재, 상장폐지 효력정지" in r["title"]) == 2, "같은 제목의 다른 매체 기사가 합쳐짐"
assert len(day["items"]) == 5, len(day["items"])
R.main(["--hours", "24"])   # 재실행해도 중복 게재 없음
day2 = json.load(open(next(C.DAYS_DIR.glob("*.json")), encoding="utf-8"))
assert len(day2["items"]) == 5, len(day2["items"])
print("OK")
shutil.rmtree(tmp)
