"""앵커PE 데일리 모니터링: 수집 → 관련성 규칙 → 본문 판정·요약(AI) → 같은 사안 1건만 → 저장.

  python -m anchor.run                      매일 실행(전날 08:30 ~ 오늘 08:30, 이미 처리한 날은 건너뜀)
  python -m anchor.run --since 2026-03-01   지난 기사 채우기(발행일 날짜에 넣음)
검색·본문 읽기·AI 호출은 monitor 폴더의 코드를 같이 쓴다.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from monitor import common

HERE = Path(__file__).resolve().parent
common.CONFIG_DIR = HERE / "config"      # AI 기준·설정을 앵커용으로 바꿔 읽는다

from monitor import llm, sources  # noqa: E402
from monitor.common import KST, date_label, now_kst, read_json, settings, url_id, write_json  # noqa: E402
from monitor.fetch import fetch_article  # noqa: E402
from monitor.press import press_from_domain  # noqa: E402
from monitor.run_daily import ensure_one_bold, plain_style, to_curly_quotes, trim_long_summaries, verify_summaries  # noqa: E402
from monitor.textutil import _bigrams, _norm_title, _sim, rule_excluded  # noqa: E402

log = logging.getLogger("anchor")
DATA = HERE / "docs" / "data"
DAYS = DATA / "days"
STATE = HERE / "state" / "state.json"
SECTIONS = {"own": "자사", "ref": "참고", "anchor": "앵커 참고", "industry": "업계"}

# ── 관련성 규칙 ─────────────────────────────────
FUND = re.compile(r"앵커\s?(?:PE|EP|PEF|프라이빗|에쿼티|에퀴티|이쿼티|파트너스)|Anchor\s+Equity|룽고|Lungo\s+Ent", re.I)
LINE = re.compile(r"라인야후|라인\s?게임즈|LY\s?(?:주식회사|코퍼레이션|Corp)|(?:Z|제트)\s?(?:중간|인터미디어트)", re.I)
LINEGAMES = re.compile(r"라인\s?게임즈")
KAKAO = re.compile(r"카카오\s?게임즈|카겜")
DEAL = re.compile(r"유상증자|풋옵션|주식매수청구|주주간\s?계약|지분|최대주주|소송|변론|항소|IPO|기업공개|상장|자본잠식|합병|통합|매각|인수|"
                  r"투자금|재무적\s?투자자|감사보고서|감사의견|대표이사|구조조정")


def relevant(text: str) -> str | None:
    """본문까지 본 관련성. strong = 앵커·룽고와 상대 회사가 함께 나옴, weak = 라인게임즈 지분·재편 이야기, None = 무관."""
    if FUND.search(text) and (LINE.search(text) or KAKAO.search(text)):
        return "strong"
    if LINEGAMES.search(text) and DEAL.search(text):
        return "weak"
    return None


# 제목이 이 조건이면 AI 판정과 관계없이 싣는다(라인게임즈 지분·자금·소송 소식은 앵커PE가 안 나와도 필수)
MUST = re.compile(r"유상\s?증자|유증|증자|풋옵션|지분|\d대\s?주주|최대주주|투자\s?유치|투자받|억\s?원?\s?투자|억\s?원?\s?투입|수혈|소송|항소|변론|증인|합병|매각|차입금|자본잠식")
NOT_MUST = re.compile(r"퍼블리싱|판권|\[게임뉴스\]|소식 외|이벤트|업데이트|주간|종합|특징주|목표가")


def must(it: dict) -> bool:
    t = it["title"]
    if NOT_MUST.search(t) or len(it.get("body") or it.get("description") or "") < 80:
        return False
    return bool((FUND.search(t) and (LINE.search(t) or KAKAO.search(t))) or (LINEGAMES.search(t) and MUST.search(t)))


# 개별 검색어(앵커PE·라인게임즈·라인야후·카카오게임즈) 기사: 소송에 영향을 줄 만한 사건이면 AI 판정으로 보낸다
FUND_NAME = re.compile(r"앵커\s?(?:PE|EP|PEF|프라이빗|에쿼티|에퀴티|이쿼티|파트너스)|Anchor\s+Equity|룽고\s?엔터|Lungo\s+Ent", re.I)
LY = re.compile(r"라인야후|LY\s?(?:주식회사|코퍼레이션|Corp)", re.I)
EVENT = re.compile(DEAL.pattern + r"|제재|과징금|규제|행정지도|수사|검찰|공정위|금감원|네이버|소프트뱅크|지배구조|주주|이사회|주총|대표|경영|실적|적자|흑자|"
                   r"영업손실|투자|자금|증자|유증|전환사채|희망퇴직|감원|철수|청산|분쟁|판결|법원")


# [업계] 비슷한 사건: 풋옵션·주주간계약을 둘러싼 투자자와 대주주의 분쟁
PEER = re.compile(r"풋옵션|주주\s?간\s?계약|주식매수청구|동반매도|드래그얼롱|경업\s?금지|콜옵션")
PEER_CASE = re.compile(r"소송|분쟁|판결|중재|법원|항소|상고|승소|패소|대법|선고|변론")


def peer(it: dict) -> bool:
    t, full = it["title"], " ".join([it["title"], it.get("description", ""), it.get("body", "")])
    return bool(PEER.search(full) and PEER_CASE.search(full) and not NOT_MUST.search(t)
                and (PEER.search(t) or re.search(r"재무적\s?투자자|사모펀드|FI|PEF?|투자금|주주", t)) and (PEER_CASE.search(t) or PEER.search(t)))


def resolve_section(it: dict) -> str:
    """AI가 고른 섹션을 규칙으로 바로잡는다. 자사 = 앵커·룽고와 라인야후·라인게임즈·카카오게임즈가 함께 나오는 기사."""
    s, t = it["review"].get("section"), it["title"]
    if it["scope"] == "strong":
        if s in ("own", "ref") or FUND.search(t) and (LINE.search(t) or KAKAO.search(t)) or must(it):
            return "own"
        return "anchor" if s == "anchor" else "own"
    if it["scope"] == "peer":
        return "industry"
    return "anchor" if topic(it) == "앵커PE" else "ref"


def solo(it: dict) -> bool:
    t = it["title"]
    if FUND_NAME.search(" ".join([t, it.get("description", ""), it.get("body", "")])):
        return True
    if NOT_MUST.search(t):
        return False
    return bool((LINEGAMES.search(t) or LY.search(t) or KAKAO.search(t)) and EVENT.search(t))


def topic(it: dict) -> str:
    """섹션 안에서 나눠 보여 줄 키워드."""
    if (it.get("review") or {}).get("section") == "own":
        head, full = it["title"], it["title"] + " " + (it["review"].get("summary") or "")
        return "앵커-카카오게임즈" if KAKAO.search(head) or (KAKAO.search(full) and not re.search("소송|풋옵션|변론|항소", head)) else "룽고-라인야후"
    if (it.get("review") or {}).get("section") == "industry":
        return "풋옵션" if "풋옵션" in it["title"] + (it["review"].get("summary") or "") else "주주간계약·투자 분쟁"
    for text in (it["title"], it.get("summary") or it.get("body") or ""):
        hits = [(m.start(), n) for n, rx in (("앵커PE", FUND_NAME), ("라인게임즈", LINEGAMES), ("라인야후", LY), ("카카오게임즈", KAKAO)) if (m := rx.search(text))]
        if hits:
            return "앵커PE" if any(n == "앵커PE" for _, n in hits) else min(hits)[1]
    return "기타"


def on_topic(it: dict) -> bool:
    """앵커·룽고가 안 나오는 기사는 라인게임즈 이야기가 제목에 드러난 것만 본다(실적·신작 기사의 한 줄 언급 제외)."""
    if it["scope"] == "strong" or (it["scope"] == "weak" and LINEGAMES.search(it["title"])):
        return True
    if solo(it):
        it["scope"] = "solo"
        return True
    if peer(it):
        it["scope"] = "peer"
        return True
    return False


def fetch(it: dict) -> None:
    """본문 읽기. 원문 페이지에서 엉뚱한 제목·매체명을 가져오면 검색 결과 값으로 되돌린다."""
    title, press = it["title"], it.get("press")
    fetch_article(it)
    new = (it.get("title") or "").strip("\ufeff ")
    if not new or _sim(_bigrams(_norm_title(new)), _bigrams(_norm_title(title))) < 0.35:
        new = title
    it["title"] = re.sub(r"^\[더벨\]\s*", "", new.strip("\ufeff "))
    if "news.google.com" in it["url"]:
        it["press"] = press


def collect(cfg: dict, since: datetime, until: datetime, backfill: bool) -> list[dict]:
    found: dict[str, dict] = {}

    def add(it: dict, q: str):
        if not it.get("url") or it["pub_date"] > until.isoformat() or rule_excluded(it["title"]) or "공개된 기사입니다" in it["title"]:
            return
        cur = found.setdefault(it["url"], it)
        cur.setdefault("queries", []).append(q)

    ok = 0
    for q in cfg["backfill_queries" if backfill else "queries"] + cfg["industry_queries"]:
        try:
            res = sources.naver_search(q, since, 1000 if backfill else cfg["per_query_limit"])
            ok += 1
        except Exception as e:  # noqa: BLE001
            log.error("네이버 검색 실패 %s: %s", q, e)
            continue
        for it in res:
            add(it, q)
        log.info("  네이버 %-16s %4d건", q, len(res))
    if not ok:
        raise SystemExit("네이버 검색이 모두 실패해 저장하지 않고 끝냅니다.")
    for name, fn in sources.WEB_ENGINES.items():
        for q in cfg["web_queries"]:
            try:
                res = fn(q, since)
            except Exception as e:  # noqa: BLE001
                log.error("외부 검색 실패 %s %s: %s", name, q, e)
                continue
            for it in res:
                add(it, f"{name}:{q}")
            log.info("  %s %-16s %4d건", name, q, len(res))
    items = list(found.values())
    if backfill:   # 기간이 길면 양이 많아, 검색 요약문에 회사 이름이 보이는 기사만 본문을 읽는다
        items = [it for it in items if re.search(FUND.pattern + "|" + LINEGAMES.pattern, it["title"] + " " + it.get("description", ""), re.I)
                 or (PEER.search(it["title"] + " " + it.get("description", "")) and PEER_CASE.search(it["title"] + " " + it.get("description", ""))
                     and not NOT_MUST.search(it["title"])) or ((LY.search(it["title"]) or KAKAO.search(it["title"])) and EVENT.search(it["title"]))]
    for it in items:
        it["id"] = url_id(it["url"])
    return items


def merge_same_title(items: list[dict], cfg: dict) -> list[dict]:
    """제목이 거의 같은 기사(전재·같은 기사의 다른 주소)를 먼저 1건으로. 사흘 안의 기사끼리만 본다."""
    items.sort(key=lambda it: press_rank(it, cfg))
    kept: list[dict] = []
    for it in items:
        sig, day = _bigrams(_norm_title(it["title"])), datetime.fromisoformat(it["pub_date"])
        for k in kept:
            if "strong" in (it["scope"], k["scope"]) and it["press_name"] != k["press_name"]:
                continue          # 자사 기사는 매체가 다르면 제목이 같아도 모두 싣는다
            if abs((datetime.fromisoformat(k["pub_date"]) - day).days) <= 3 and _sim(sig, _bigrams(_norm_title(k["title"]))) >= 0.6:
                k["also"].append(ref(it))
                break
        else:
            it["also"] = []
            kept.append(it)
    return kept


PRESS_FIX = {"investchosun.com": "인베스트조선", "fomos.kr": "포모스", "biz.chosun.com": "조선비즈", "bizwatch.co.kr": "비즈워치", "thebell.co.kr": "더벨"}


def press_name(it: dict) -> str:
    for dom, name in PRESS_FIX.items():
        if dom in it["url"]:
            return name
    google = it.get("press") if "news.google.com" in it["url"] else None
    return (google or press_from_domain(it["url"]) or it.get("press") or "").split("|")[0].strip()


def ref(it: dict) -> dict:
    return {"press": it.get("press_name") or press_name(it), "url": it["url"], "title": it["title"]}


def press_rank(it: dict, cfg: dict) -> tuple:
    p = (it.get("press_name") or press_name(it)).replace(" ", "")
    major = cfg["major_press"]
    return (major.index(p) if p in major else len(major), 1 if "news.google.com" in it["url"] else 0,
            -len(it.get("body") or ""), it["pub_date"])


# ── AI 판정·요약 ────────────────────────────────
REVIEW_SCHEMA = {"type": "object", "properties": {"results": {"type": "array", "items": {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "keep": {"type": "boolean"},
        "reason": {"type": "string", "description": "판정 근거 40자 이내"},
        "section": {"type": "string", "enum": list(SECTIONS)},
        "importance": {"type": "integer", "description": "1~5. 소송·지분 변동을 직접 다루면 5, 배경으로 다루면 3"},
        "event": {"type": "string", "description": "이 기사가 다룬 사건을 날짜와 함께 한 줄로"},
        "summary": {"type": "string", "description": "keep=true일 때만. 180~230자, 굵은 문장 1개"},
    },
    "required": ["id", "keep", "reason", "section", "importance", "event"]}}}, "required": ["results"]}
REVIEW_GUIDE = """[작업] 기사마다 본문을 읽고 기준 2·3장에 따라 넣을지(keep) 정하고, 넣으면 기준 4장대로 요약한다.
- 섹션은 기준 2장에 따라 own, ref, anchor, industry 가운데 고른다.
- 요약의 모든 문장은 본문에 근거가 있어야 한다. 시스템이 본문과 대조해 근거 없는 문장은 지운다.
- 이름만 나오거나 지나가는 한 줄 언급이면 keep=false.
- 입력된 모든 id에 대해 답한다."""


def review(items: list[dict], cfg: dict) -> None:
    bs = cfg["review_batch_size"]

    def ask(batch: list[dict], note: str = "") -> dict:
        docs = [{"id": it["id"], "제목": it["title"], "언론사": it["press_name"], "발행": it["pub_date"][:10],
                 "본문": (it.get("body") or it.get("description") or "")[:cfg["max_body_chars"]]} for it in batch]
        try:
            out = llm.call_json("review", REVIEW_GUIDE + note, json.dumps(docs, ensure_ascii=False), REVIEW_SCHEMA, 1200 * len(batch) + 500)
            return {r["id"]: r for r in out.get("results", []) if r.get("id")}
        except Exception as e:  # noqa: BLE001
            log.error("AI 판정 실패(%d건): %s", len(batch), e)
            return {}

    for size in (bs, 1):                       # 묶음으로 한 번, 빠진 기사는 1건씩 한 번 더
        todo = [it for it in items if not it.get("review")]
        batches = [todo[i:i + size] for i in range(0, len(todo), size)]
        with ThreadPoolExecutor(max_workers=3) as pool:      # 호출 1건이 40초 안팎이라 3개씩 동시에
            for batch, res in zip(batches, pool.map(ask, batches)):
                for it in batch:
                    it["review"] = res.get(it["id"])
        log.info("AI 판정(%d건씩): 남은 기사 %d건", size, sum(1 for it in items if not it.get("review")))
    # 꼭 실을 기사인데 빠졌으면 요약만 다시 받는다
    for it in [x for x in items if x.get("review") and not x["review"].get("keep") and must(x)]:
        why = it["review"].get("reason", "")
        r = ask([it], "\n- 담당자가 싣기로 정한 기사다. keep=true로 두고 요약을 쓴다.").get(it["id"])
        it["review"] = dict(r, keep=True, reason="필수 주제(제목 기준)") if r and r.get("summary") else None
        log.info("필수 주제라 되살림: %s (AI 사유: %s)", it["title"][:40], why)
    for it in items:
        if it.get("review"):
            continue
        # AI가 응답하지 않아도 제목에 앵커·룽고가 나온 기사는 놓치지 않는다(본문 첫 문장들로 대신)
        if must(it) or (it["scope"] == "strong" and FUND.search(it["title"])):
            lead = re.split(r"(?<=다\.)\s+", (it.get("body") or it.get("description") or "").strip())
            it["review"] = {"keep": True, "reason": "AI 미판정(규칙으로 포함)", "importance": 4, "event": it["title"], "no_ai": True,
                            "section": "own" if it["scope"] == "strong" else "ref", "summary": " ".join(lead[:3])[:260]}


# ── 같은 사안은 1건만 ───────────────────────────
DUP_SCHEMA = {"type": "object", "properties": {"groups": {"type": "array", "items": {
    "type": "object", "properties": {"topic": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}}},
    "required": ["topic", "ids"]}}}, "required": ["groups"]}
DUP_GUIDE = """[작업] 같은 내용을 다룬 기사끼리 묶는다. 묶음마다 1건만 싣는다.
묶는 것:
- 같은 날의 같은 변론기일·같은 판결·같은 공시·같은 발표를 다룬 기사. 매체, 제목, 강조점, 발행일이 며칠 달라도 묶는다.
- 변론 예고 기사와 그 변론의 결과 기사, 같은 변론을 며칠 뒤 다시 정리한 기사.
- 같은 투자·증자 공시의 단신과, 그 배경·이유·기대 효과를 며칠에 걸쳐 풀어 쓴 해설 기사.
묶지 않는 것(반드시 따로 둔다):
- 변론 차수가 다른 기사(1차 변론과 2차 변론, 2차와 3차).
- 재판에서 새로 정해진 일(증인 채택, 문서 제출, 다음 기일 지정, 판결)을 전하는 기사와 이전 변론 기사.
- 증자 공시 기사와, 그 증자가 앵커PE·룽고 소송에 미치는 영향이나 주주 반발처럼 별개의 쟁점이 중심인 기사.
- 회사나 거래가 다른 기사(앵커PE의 A사 매각과 B사 투자, 라인야후 제재와 실적).
- 유상증자 결정과 유상증자 철회처럼 다른 결정. 소송 기사와 회사 실적·구조조정 기사.
배경 설명(소송 경위, 지분율)이 겹치는 것만으로는 묶지 않는다. 기사마다 ‘사건’에 적힌 날짜와 내용을 비교한다.
2건 이상인 묶음만 적는다. 한 id는 한 묶음에만 넣는다."""


def dedupe(new: list[dict], old: list[dict], cfg: dict) -> tuple[list[dict], list[tuple[dict, str]]]:
    """new 가운데 실을 기사와 (뺀 기사, 대표 제목). old(이미 실린 기사)와 겹치면 old를 남긴다."""
    if not new or len(new) + len(old) < 2:
        return new, []
    by_id = {x["id"]: x for x in old + new}
    old_ids = {x["id"] for x in old}
    rows = [{"id": x["id"], "발행": x["pub_date"][:10], "제목": x["title"], "사건": x.get("event", ""), "요약": x["summary"][:230]}
            for x in sorted(by_id.values(), key=lambda x: x["pub_date"])]
    groups: list[list[str]] = []
    try:
        out = llm.call_json("dedupe", DUP_GUIDE, json.dumps(rows, ensure_ascii=False), DUP_SCHEMA, 3000)
        groups = [g.get("ids", []) for g in out.get("groups", [])]
    except Exception as e:  # noqa: BLE001
        log.error("같은 사안 묶기 실패: %s", e)
    drop: dict[str, dict] = {}
    used: set = set()
    for ids in groups:
        ms = [by_id[i] for i in dict.fromkeys(ids) if i in by_id and i not in used]
        used |= {m["id"] for m in ms}
        if len(ms) < 2:
            continue
        ms.sort(key=lambda m: (m["id"] not in old_ids, press_rank(m, cfg)))
        best = ms[0]
        for m in ms[1:]:
            if m["id"] in old_ids:
                continue
            drop[m["id"]] = best
            best.setdefault("also", []).extend([ref(m)] + m.get("also", []))
    return [x for x in new if x["id"] not in drop], [(x, drop[x["id"]]["title"]) for x in new if x["id"] in drop]


def dedupe_by_week(records: list[dict], old: list[dict], cfg: dict):
    """발행일 순서로 일주일씩(최대 30건) 비교한다. 기간을 길게 한꺼번에 묶으면 다른 사건까지 합쳐지기 때문."""
    records.sort(key=lambda r: r["pub_date"])
    kept, dups, i = [], [], 0
    while i < len(records):
        end = datetime.fromisoformat(records[i]["pub_date"]) + timedelta(days=7)
        j = i
        while j < len(records) and j - i < 30 and datetime.fromisoformat(records[j]["pub_date"]) < end:
            j += 1
        cut = (datetime.fromisoformat(records[i]["pub_date"]) - timedelta(days=cfg["repeat_days"])).isoformat()
        near = [r for r in old + kept if r["pub_date"] >= cut]
        ok, ng = dedupe(records[i:j], near, cfg)
        kept += ok
        dups += ng
        i = j
    return kept, dups


def lengthen(records: list[dict], src: dict, cfg: dict) -> None:
    """실을 기사 가운데 요약이 너무 짧은 것은 한 번 더 써서, 더 충실하고 근거가 있으면 바꾼다."""
    short = [r for r in records if len(r["summary"]) < 165 and len(src[r["id"]].get("body") or "") > 600]
    for i in range(0, len(short), 4):
        part = short[i:i + 4]
        docs = [{"id": r["id"], "제목": r["title"], "본문": src[r["id"]]["body"][:cfg["max_body_chars"]]} for r in part]
        guide = REVIEW_GUIDE + "\n- 이 기사들은 이미 싣기로 했다. keep=true로 두고 요약만 다시 쓴다. 요약은 네 문장, 최소 180자, 최대 230자."
        try:
            out = llm.call_json("review", guide, json.dumps(docs, ensure_ascii=False), REVIEW_SCHEMA, 1200 * len(part) + 500)
        except Exception as e:  # noqa: BLE001
            log.error("요약 다시 쓰기 실패: %s", e)
            continue
        res = {x.get("id"): x for x in out.get("results", [])}
        for r in part:
            tmp = dict(src[r["id"]], review={"keep": True, "summary": (res.get(r["id"]) or {}).get("summary") or ""})
            verify_summaries([tmp], cfg)
            new = to_curly_quotes(ensure_one_bold(plain_style(tmp["review"]["summary"].strip()))) if tmp["review"]["summary"] else ""
            if len(r["summary"]) < len(new) <= 290:
                r["summary"] = new


# ── 저장 ────────────────────────────────────────
def to_record(it: dict) -> dict:
    r = it["review"]
    r["section"] = resolve_section(it)
    tags = ["AI 미판정"] if r.get("no_ai") else ([] if it.get("body_ok") else ["본문 미확보"])
    return {"id": it["id"], "title": to_curly_quotes(it["title"]), "url": it["url"], "press": it["press_name"], "press_name": it["press_name"],
            "reporter": it.get("reporter", ""), "pub_date": it["pub_date"], "date_label": date_label(datetime.fromisoformat(it["pub_date"])),
            "section": r["section"], "subsection": topic(it), "importance": r.get("importance", 3), "event": r.get("event", ""),
            "summary": to_curly_quotes(ensure_one_bold(plain_style((r.get("summary") or it.get("description") or "").strip()))),
            "reason": r.get("reason", ""), "tags": tags, "series": None, "also": it.get("also", [])}


def ex(it: dict, stage: str, reason: str) -> dict:
    return {"title": it["title"], "url": it["url"], "press": it.get("press_name") or press_name(it), "pub_date": it["pub_date"],
            "section": (it.get("review") or {}).get("section") or it.get("section") or "ref", "stage": stage, "reason": reason}


def day_file(day: str) -> dict:
    return read_json(DAYS / f"{day}.json", {"date": day, "items": [], "excluded": []})


def save_day(data: dict) -> None:
    order = list(SECTIONS)
    data["items"].sort(key=lambda r: (order.index(r["section"]), -r["importance"], r["pub_date"]))
    data["generated_at"] = now_kst().isoformat(timespec="minutes")
    write_json(DAYS / f"{data['date']}.json", data)


def update_index(cfg: dict) -> None:
    files = sorted((p for p in DAYS.glob("*.json") if re.fullmatch(r"\d{4}-\d\d-\d\d", p.stem)), reverse=True)
    recent = (now_kst() - timedelta(days=14)).strftime("%Y-%m-%d")     # 기사 없는 옛날 날짜는 목록에서 뺀다
    files = [p for p in files if read_json(p, {}).get("items") or (p.stem >= recent and read_json(p, {}).get("window"))]
    write_json(DATA / "index.json", {"dates": [p.stem for p in files], "counts": {p.stem: len(read_json(p, {}).get("items", [])) for p in files},
                                     "updated": now_kst().isoformat(timespec="minutes"), "sections": SECTIONS, "keywords": cfg["keywords"]})


def take_retry(day: str) -> list[dict]:
    """오늘 파일에서 AI 판정을 못 받은 기사를 꺼낸다(오후 재실행 때 다시 판정)."""
    path = DAYS / f"{day}.json"
    data = read_json(path, {"items": [], "excluded": []})
    hold = [r for r in data["items"] if "AI 미판정" in r.get("tags", [])]
    fail = [e for e in data["excluded"] if e.get("reason", "").startswith("AI 응답 없음")]
    if not hold and not fail:
        return []
    data["items"] = [r for r in data["items"] if r not in hold]
    data["excluded"] = [e for e in data["excluded"] if e not in fail]
    write_json(path, data)
    return [{"id": url_id(x["url"]), "title": x["title"], "url": x["url"], "press": x.get("press", ""), "pub_date": x["pub_date"],
             "description": (x.get("summary") or "").replace("**", ""), "naver_url": None, "lang": "ko", "queries": ["재판정"]} for x in hold + fail]


def process(cfg: dict, state: dict, items: list[dict], since: datetime, until: datetime, day: str, backfill: bool) -> None:
    now = now_kst()
    files = sorted(DAYS.glob("????-??-??.json"))
    published = [r for p in files for r in read_json(p, {}).get("items", [])]
    known = {r["url"] for r in published} | {x["url"] for r in published for x in r.get("also", [])}
    known |= {e["url"] for p in files for e in read_json(p, {}).get("excluded", []) if e.get("stage") == "담당자"}
    n_all = len(items)
    items = [it for it in items if it["url"] not in known and (backfill or "재판정" in it["queries"] or it["url"] not in state["seen"])]
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(fetch, items))
    for it in items:
        it["press_name"] = press_name(it)
        it["scope"] = relevant(" ".join([it["title"], it.get("description", ""), it.get("body", "")]))
    cands = merge_same_title([it for it in items if on_topic(it)], cfg)
    log.info("수집 %d건 → 신규 %d건 → 관련 회사가 함께 나온 기사 %d건", n_all, len(items), len(cands))
    # 대진 수집과 무료 AI 한도를 같이 쓰므로 판정 건수를 제한한다(자사 → 비슷한 사건·앵커 → 나머지 순)
    cands.sort(key=lambda it: ({"strong": 0, "peer": 1, "weak": 1}.get(it["scope"], 2), it["pub_date"]))
    cands, over = cands[:cfg["max_candidates"]], cands[cfg["max_candidates"]:]
    if over:
        log.warning("판정 한도(%d건) 초과로 %d건은 제외 목록에만 남김", cfg["max_candidates"], len(over))
    llm.DEADLINE[0] = time.time() + cfg["ai_minutes"] * 60     # 넘으면 판정된 것까지만 저장하고 나머지는 다음 실행 때
    review(cands, cfg)
    failed = [it for it in cands if not it.get("review")]
    verify_summaries([it for it in cands if it.get("review")], cfg)
    trim_long_summaries([it for it in cands if it.get("review")], cfg)
    records = [to_record(it) for it in cands if (it.get("review") or {}).get("keep")]
    excluded = [ex(it, "판정", it["review"].get("reason", "")) for it in cands if it.get("review") and not it["review"].get("keep")]
    excluded += [ex(it, "판정", "AI 응답 없음 — 다음 실행 때 다시 판정") for it in failed]
    excluded += [ex(it, "판정", "하루 판정 한도 초과") for it in over]

    cut = (since - timedelta(days=cfg["repeat_days"])).strftime("%Y-%m-%d")
    old = [r for r in published if r["pub_date"][:10] >= cut]
    before = {r["id"]: len(r.get("also", [])) for r in old}
    llm.DEADLINE[0] = time.time() + 480
    own = [r for r in records if r["section"] == "own"]          # 자사는 같은 내용이어도 모두 싣는다
    rest, dups = dedupe_by_week([r for r in records if r["section"] != "own"], [r for r in old if r["section"] != "own"], cfg)
    records = own + rest
    lengthen(records, {it["id"]: it for it in cands}, cfg)
    excluded += [ex(r, "중복", "같은 내용: " + t[:60]) for r, t in dups]
    log.info("AI 호출 %s", {k: v for k, v in llm.STATS.items() if k != "errors"})
    log.info("게재 %d건, 중복 %d건, 제외 %d건, 판정 실패 %d건", len(records), len(dups), len(excluded) - len(dups), len(failed))

    def slot(x: dict) -> str:
        return x["pub_date"][:10] if backfill else day

    touched = {slot(x) for x in records + excluded} | (set() if backfill else {day})
    for d in sorted(touched):
        data = day_file(d)
        data["items"] += [r for r in records if slot(r) == d]
        have = {e["url"] for e in data["excluded"]}
        data["excluded"] += [e for e in excluded if slot(e) == d and e["url"] not in have]
        if not backfill:
            data["window"] = {"from": since.isoformat(timespec="minutes"), "to": until.isoformat(timespec="minutes")}
            data["stats"] = {"collected": n_all, "new": len(items), "candidates": len(cands), "ai": dict(llm.STATS)}
        save_day(data)
    grown = {r["id"]: r["also"] for r in old if len(r.get("also", [])) > before[r["id"]]}   # 이미 실린 기사에 같은 내용 보도 덧붙이기
    for p in files:
        data = read_json(p, {})
        if any(r["id"] in grown for r in data.get("items", [])):
            for r in data["items"]:
                r["also"] = grown.get(r["id"], r.get("also", []))
            write_json(p, data)

    bad = {it["url"] for it in failed}
    stamp = now.strftime("%Y-%m-%d")
    state["seen"].update({it["url"]: stamp for it in items if it["url"] not in bad})
    keep_from = (now - timedelta(days=cfg["seen_retention_days"])).strftime("%Y-%m-%d")
    state["seen"] = {u: d for u, d in state["seen"].items() if d >= keep_from}
    state["last_run"] = now.isoformat(timespec="seconds")
    if not backfill:
        state["last_window_end"] = until.isoformat(timespec="minutes")
    write_json(STATE, state)
    update_index(cfg)



def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="YYYY-MM-DD부터 지난 기사 채우기")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    cfg, state, now = settings(), read_json(STATE, {"seen": {}}), now_kst()
    h, m = map(int, cfg["cutoff_time"].split(":"))
    if a.since:
        since, until = datetime.fromisoformat(a.since).replace(tzinfo=KST), now
    else:
        until = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if until > now:
            until -= timedelta(days=1)
        last = state.get("last_window_end")
        if last and datetime.fromisoformat(last) >= until:
            again = take_retry(day=until.strftime("%Y-%m-%d"))
            if not again:
                log.info("오늘 분은 이미 처리됨 — 건너뜀")
                return
            log.info("AI가 응답하지 않아 남은 기사 %d건을 다시 판정", len(again))
            process(cfg, state, again, until - timedelta(days=1), until, until.strftime("%Y-%m-%d"), False)
            return
        since = datetime.fromisoformat(last) if last else until - timedelta(days=1)
    day = until.strftime("%Y-%m-%d")
    log.info("수집 범위 %s ~ %s", since, until)

    items = collect(cfg, since - timedelta(hours=0 if a.since else cfg["lookback_hours"]), until, bool(a.since))
    if not a.since:
        process(cfg, state, items, since, until, day, False)
        return
    # 지난 기사 채우기: 2주씩 나눠 처리하고 그때마다 저장한다(중간에 멈춰도 앞부분은 남음)
    items.sort(key=lambda it: it["pub_date"])
    start = since
    while start < until:
        end = start + timedelta(days=14)
        part = [it for it in items if start.isoformat() <= it["pub_date"] < end.isoformat()]
        log.info("── %s부터 2주: 후보 %d건", start.strftime("%m-%d"), len(part))
        if part:
            process(cfg, state, part, start, min(end, until), day, True)
        start = end

if __name__ == "__main__":
    main()
