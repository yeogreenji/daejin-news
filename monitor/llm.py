"""AI 판정·요약. 기본은 Gemini API 무료 등급, 설정에서 Claude(유료)로 바꿀 수 있음.

호출 수를 최소화하려고 모두 '묶음' 단위로 보낸다.
- 1차 선별: 기사 수십 건을 한 번에 (제목·요약문)
- 2차 판정·요약: 본문 여러 건을 한 번에
- 중복 점검: 하루 1번
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time

import requests

from .common import load_text, settings

log = logging.getLogger(__name__)

SECTION_ENUM = ["own", "industry"]

# 섹션 안 정렬 순서
SUBSECTIONS = {
    "own": ["own"],
    "industry": ["listing", "tech_leak", "crime", "governance"],
}
SUB_DESC = """subsection 값:
- own: 회사 및 CEO(대진첨단소재·유성준 대표·케이이엠텍(하이소닉)·에스앤알이 기사에 실제로 나오는 기사)
- listing: 상장폐지·거래정지(상장적격성 실질심사, 개선기간, 정리매매, 효력정지 가처분, 거래재개, 거래소 제도)
- tech_leak: 기술유출(산업기술·국가핵심기술·영업비밀 유출 수사·재판·제도). 해킹·사이버 보안 사고·개인정보 유출은 기술유출이 아니다(keep=false)
- crime: 횡령·배임(상장사·기업 경영진의 횡령·배임 수사·재판·공시, 배임죄 제도)
- governance: 지배구조·오너리스크(최대주주·경영권 변동, 지배구조 제도, 오너·대표의 사법 리스크)"""

ALL_SUBS = [s for v in SUBSECTIONS.values() for s in v]


class QuotaExceeded(RuntimeError):
    """무료 한도 소진 — 남은 기사는 AI 없이 처리."""


class ServerBusy(RuntimeError):
    """모델 서버 과부하(5xx)가 계속됨 — 다른 모델로 넘겨서 시도."""


# 실행 진단용 집계(결과 파일에 저장)
STATS = {"calls": 0, "ok": 0, "parse_fail": 0, "rate_wait": 0, "quota_day": 0, "errors": []}


# ── 공급자 공통 호출 ─────────────────────────────
_lock = threading.Lock()
_last_call = [0.0]


def _pace(interval: float) -> None:
    """분당 호출 제한을 넘지 않도록 호출 간격 유지."""
    with _lock:
        wait = _last_call[0] + interval - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def _criteria() -> str:
    return ("당신은 PR 에이전시의 뉴스 모니터링 담당자입니다. 아래 기준을 엄격히 따릅니다.\n\n"
            + load_text("criteria.md"))


EXHAUSTED: set = set()   # 오늘 하루 한도가 바닥난 모델


def call_json(task: str, guide: str, user: str, schema: dict, max_tokens: int) -> dict:
    cfg = settings()
    provider = cfg.get("ai_provider", "gemini")
    if provider != "gemini":
        _pace(cfg.get("call_interval_sec", 5))
        models = cfg["models"][provider]
        return _claude(models.get(task, models["review"]), _criteria(), guide, user, schema, max_tokens)
    # 지정 모델 → 한도가 바닥나면 다른 무료 모델로 넘어가며 시도
    gm = cfg["models"]["gemini"]
    order = [gm.get(task, gm["review"])] + cfg.get("gemini_fallback_models",
                                                      ["gemini-flash-lite-latest", "gemini-flash-latest"])
    tried, busy = [], False
    for model in order:
        if model in EXHAUSTED or model in tried:
            continue
        tried.append(model)
        _pace(cfg.get("call_interval_sec", 5))
        try:
            return _gemini(model, _criteria() + "\n\n" + guide, user, schema, max_tokens)
        except QuotaExceeded as e:
            if "시간 예산" in str(e):
                raise
            log.warning("모델 %s 오늘 한도 소진 → 다른 모델로 전환", model)
            EXHAUSTED.add(model)
            STATS.setdefault("exhausted", []).append(model)
        except ServerBusy:
            log.warning("모델 %s 서버 과부하 지속 → 다른 모델로 시도", model)
            busy = True
    if busy:
        raise RuntimeError("모든 모델 서버 과부하(5xx) — 이 묶음은 나중에 다시 시도")
    raise QuotaExceeded("모든 무료 모델 한도 소진")


def _to_gemini_schema(s: dict) -> dict:
    """JSON Schema → Gemini responseSchema(OpenAPI 부분집합)."""
    out = {}
    for k, v in s.items():
        if k == "type":
            out["type"] = v.upper()
        elif k == "properties":
            out["properties"] = {pk: _to_gemini_schema(pv) for pk, pv in v.items()}
        elif k == "items":
            out["items"] = _to_gemini_schema(v)
        elif k in ("enum", "required", "description"):
            out[k] = v
    return out


DEADLINE = [None]          # run_daily가 시작할 때 설정 — 이 시각이 지나면 AI 호출 중단
_THINKING = {"mode": "low"}  # 'low' → 거부되면 'off'(설정 안 보냄)


def _retry_delay(text: str, default: float) -> float:
    m = re.search(r'"retryDelay":\s*"(\d+)(?:\.\d+)?s"', text)
    return min(float(m.group(1)) + 1, 90) if m else default


def _gemini(model: str, system: str, user: str, schema: dict, max_tokens: int) -> dict:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY 환경변수가 없습니다.")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen = {
        "responseMimeType": "application/json",
        "responseSchema": _to_gemini_schema(schema),
        "maxOutputTokens": min(max(max_tokens * 3, 8192), 32768),
        "temperature": 0.2,
    }
    server_err = 0
    for attempt in range(4):
        if DEADLINE[0] and time.time() > DEADLINE[0]:
            raise QuotaExceeded("AI 처리 시간 예산 초과")
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": dict(gen)}
        if _THINKING["mode"] == "low":
            # 판정·요약에는 긴 '생각'이 필요 없어 속도를 위해 최소화(지원 안 하는 모델이면 자동 해제)
            body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "low"}
        STATS["calls"] += 1
        t0 = time.time()
        try:
            r = requests.post(url, headers={"x-goog-api-key": key}, json=body, timeout=120)
        except requests.RequestException as e:
            log.warning("Gemini 연결 오류/시간 초과, 재시도 %d: %s", attempt + 1, e)
            STATS["errors"].append(f"연결 오류: {str(e)[:80]}")
            time.sleep(5)
            continue
        STATS.setdefault("seconds", 0)
        STATS["seconds"] += round(time.time() - t0)
        if r.status_code == 400 and "thinking" in r.text.lower() and _THINKING["mode"] == "low":
            log.warning("thinkingConfig 미지원 → 해제 후 재시도")
            _THINKING["mode"] = "off"
            continue
        if r.status_code == 429:
            msg = r.text
            if "PerDay" in msg or "per day" in msg.lower():
                STATS["quota_day"] += 1
                STATS["errors"].append("429 하루 한도: " + msg[:150])
                raise QuotaExceeded("Gemini 하루 무료 한도 소진")
            STATS["rate_wait"] += 1
            wait = _retry_delay(msg, 20)
            log.warning("Gemini 분당 한도, %ds 대기", wait)
            time.sleep(wait)
            continue
        if r.status_code >= 500:
            STATS["errors"].append(f"{r.status_code} 서버 오류")
            server_err += 1
            if server_err >= 3:          # 같은 모델이 계속 과부하면 기다리지 말고 다른 모델로
                raise ServerBusy(f"{model} {r.status_code}")
            time.sleep(10 * 2 ** (server_err - 1))   # 10초 → 20초
            continue
        if r.status_code == 404 and model != "gemini-flash-latest":
            log.warning("모델 %s 없음 → gemini-flash-latest로 대체", model)
            STATS["errors"].append(f"모델 없음: {model}")
            return _gemini("gemini-flash-latest", system, user, schema, max_tokens)
        if r.status_code != 200:
            STATS["errors"].append(f"{r.status_code}: {r.text[:200]}")
            raise RuntimeError(f"Gemini 오류 {r.status_code}: {r.text[:300]}")
        data = r.json()
        try:
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
            out = json.loads(_strip_fence(text))
            STATS["ok"] += 1
            return out
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            STATS["parse_fail"] += 1
            fr = (data.get("candidates") or [{}])[0].get("finishReason", "?")
            log.warning("Gemini 응답 해석 실패(finishReason=%s), 재시도 %d: %s", fr, attempt + 1, e)
            if len(STATS["errors"]) < 30:
                STATS["errors"].append(f"해석 실패 finishReason={fr}")
            if attempt >= 1:   # 두 번 연속 실패면 묶음을 쪼개도록 넘김
                break
    if STATS["rate_wait"] >= 6 and STATS["ok"] == 0:
        raise QuotaExceeded("Gemini 분당 한도가 풀리지 않음")
    raise RuntimeError("Gemini 응답을 받지 못했습니다")


def _strip_fence(t: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", t.strip())


def _claude(model: str, criteria: str, guide: str, user: str, schema: dict, max_tokens: int) -> dict:
    import anthropic  # 유료 옵션을 쓸 때만 필요
    client = anthropic.Anthropic(max_retries=4)
    tool = {"name": "result", "description": "결과", "input_schema": schema}
    system = [{"type": "text", "text": criteria, "cache_control": {"type": "ephemeral"}},
              {"type": "text", "text": guide}]
    for attempt in range(3):
        try:
            msg = client.messages.create(
                model=model, max_tokens=max_tokens, system=system, tools=[tool],
                tool_choice={"type": "tool", "name": "result"},
                messages=[{"role": "user", "content": user}])
            for b in msg.content:
                if b.type == "tool_use":
                    return b.input
        except anthropic.APIError as e:
            log.warning("Claude 오류, 재시도 %d: %s", attempt + 1, e)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("Claude 호출 실패")


# ── 1차: 제목·요약문 일괄 선별 ───────────────────
TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "decision": {"type": "string", "enum": ["include", "maybe", "exclude"]},
                    "section": {"type": "string", "enum": SECTION_ENUM},
                    "importance": {"type": "integer", "description": "1~5"},
                    "reason": {"type": "string", "description": "20자 이내"},
                },
                "required": ["id", "decision", "section", "importance", "reason"],
            },
        }
    },
    "required": ["results"],
}

TRIAGE_GUIDE = """[작업] 1차 선별. 제목과 요약문(본문 앞부분)만 보고 판단한다.
- include: 기준상 포함이 확실
- maybe: 본문을 봐야 판단 가능 (특히 회사 키워드로 검색됐는데 요약문에 회사 이름이 안 보이는 경우, 제도·기획 기사일 가능성이 있는 경우)
- exclude: 기준상 제외가 확실 (기업·상장사와 무관한 횡령·배임 사건, 정치권 공방, 단순 주가 기사, 가상자산·ETF 상장폐지, 지자체·경찰 단순 사건 단신, 동명이인,공개매수·자회사 지분 매입·사모펀드의 상장폐지 추진 관측, 대기업·중견기업 오너의 횡령·배임 판결, 대기업 내부통제·감사조직 개편·공시 제재금·주주환원·연말 결산 기획, 거래정지 상태인 다른 회사의 신사업·투자·유상증자·신주발행 소송, 방산 장비 밀반출 수사, 국가핵심기술 보유 기업의 매각·인수 승인, 정부의 사이버 침해 대응 조직, 중대재해 소식 등)
  단, 대진첨단소재·유성준 대표·케이이엠텍(하이소닉)·에스앤알이 나오는 기사는 주가·증권·공시 기사나 부정적 논조의 기사라도
  exclude하지 않고 include 또는 maybe로 두며 section은 own으로 한다.
  이름만 같은 다른 인물·회사인지는 2차 본문 판정에서 가린다(제목·요약문만으로 명백한 동명이인일 때만 exclude).
importance: 5=대진첨단소재·유성준·케이이엠텍을 직접 다룬 기사, 4=회사 상황과 직접 맞닿는 업계 기사(배터리·협력사 기술유출 사건과 판결, 영업비밀·국가핵심기술 판단, 상장폐지 효력정지 가처분·정리매매, 거래소 상장폐지 제도 변경, 대표 재판 중인 코스닥사의 경영권 분쟁·횡령·배임 고소), 3=참고할 만한 코스닥·중소 상장사 사례·제도·기획 기사, 1~2=관련성이 약한 소식(대기업 일반 지배구조 포함). 영업비밀 성립 요건(비밀관리성)으로 유무죄가 갈린 사례, 기술유출 양형·재판 통계, 산업기술보호법 개정안, 기술유출 수사 절차 변화는 4로 준다. 업계 섹션은 건수가 아니라 사건과의 관련성으로 고른다. 설문·통계 해설, 종합 경제정책, 다른 회사의 경영권 분쟁, 칼럼·기고, 주가 전망은 2 이하로 준다. 3점은 꼭 참고할 기사에만 준다.
reason은 판단 근거를 20자 이내로. 입력된 모든 id에 대해 빠짐없이 답한다."""


def triage(items: list[dict]) -> dict[str, dict]:
    lines = [json.dumps({
        "id": it["id"], "title": it["title"], "snippet": it["description"][:200],
        "lang": it.get("lang", "ko"), "검색어": ",".join(it.get("queries", []))[:50],
        "섹션힌트": ",".join(it.get("section_hints", [])), "동일보도수": it.get("cluster_size", 1),
    }, ensure_ascii=False) for it in items]
    out = call_json("triage", TRIAGE_GUIDE, "다음 기사들을 1차 선별하세요.\n" + "\n".join(lines),
                    TRIAGE_SCHEMA, max_tokens=70 * len(items) + 800)
    return {r["id"]: r for r in out.get("results", []) if "id" in r}


# ── 2차: 본문 판정 + 요약 (여러 건 묶음) ───────────
REVIEW_ITEM = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "keep": {"type": "boolean"},
        "reason": {"type": "string", "description": "판정 근거 40자 이내"},
        "section": {"type": "string", "enum": SECTION_ENUM},
        "subsection": {"type": "string", "enum": ALL_SUBS},
        "importance": {"type": "integer", "description": "1~5"},
        "kind": {"type": "string", "enum": ["news", "trend", "interview", "column", "disclosure"]},
        "press": {"type": "string", "description": "언론사명(한글 공식 표기, 영문 매체는 영문)"},
        "press_release_guess": {"type": "boolean", "description": "자사가 낸 보도자료 기사로 보이면 true"},
        "must_include": {"type": "boolean", "description": "반드시 실어야 할 핵심 기사면 true (드물게)"},
        "summary": {"type": "string", "description": "keep=true일 때만. 기사 종류와 관계없이 180~230자(4~5줄). 기사에 없는 평가·전망 금지. 기준 8번 준수"},
    },
    "required": ["id", "keep", "reason", "section", "subsection", "importance", "kind", "press"],
}
REVIEW_SCHEMA = {"type": "object", "properties": {"results": {"type": "array", "items": REVIEW_ITEM}},
                 "required": ["results"]}

REVIEW_GUIDE = """[작업] 2차 판정. 기사마다 본문을 읽고 클리핑 포함 여부(keep)를 최종 결정하고, 포함이면 요약을 쓴다.
- 회사 및 CEO(own): 대진첨단소재·유성준 대표·케이이엠텍(하이소닉)·에스앤알이 본문에 실제로 나오면 keep=true, section=own으로 둔다. 주가·증권·공시 기사, 부정적 논조의 기사, 다른 주제 기사에서 사례로 언급된 경우도 포함한다. 이름만 같은 다른 인물·회사(대진첨단소재·케이이엠텍·이차전지·기술유출과 연결이 없는 ‘유성준’, 다른 ‘에스앤알’)이거나 문장 설명 없이 종목명·숫자만 나열된 시세표, 브랜드평판 순위·조사 대상 명단처럼 여러 회사를 나열한 문장에 이름만 들어 있는 기사면 keep=false.
- 업계(industry): 기준 4장 '업계' 기준으로 판단한다. 회사가 놓인 상황(대표의 기술유출 형사재판, 상장폐지 효력정지 가처분, 거래정지, 감사의견 거절, 횡령·배임 고소, 경영권 분쟁)과 같은 종류의 사례·판결·제도 기사만 포함한다. 대기업 그룹의 일반 지배구조 기사(총수 승계·지주사·준법감시위·대표 인선·주주환원), 상장사·기업과 무관한 횡령·배임(공무원·지자체·정치인·학교·조합·개인), 정치권 공방, 단순 주가 기사, 가상자산·ETF 상장폐지, 자진 상장폐지, 해킹·정보보안 기사, 공정거래 조사·인수가 논란은 keep=false. 공개매수·자회사 지분 매입·사모펀드의 상장폐지 추진 관측, 대기업·중견기업 오너의 횡령·배임 판결, 대기업 내부통제·감사조직 개편·공시 제재금·주주환원·연말 결산 기획, 거래정지 상태인 다른 회사의 신사업·투자·유상증자·신주발행 소송, 방산 장비 밀반출 수사, 국가핵심기술 보유 기업의 매각·인수 승인, 정부의 사이버 침해 대응 조직, 중대재해 소식도 keep=false. 판단이 서지 않으면 ‘대진첨단소재 임원·변호인이 기술유출 재판 대응이나 상장 유지 대응에 참고할 내용이 있는가’를 묻고, 없으면 keep=false. [선별 기준] 업계 기사는 회사의 현재 상황과 관련 있거나 회사가 참고할 만하면 keep=true로 둔다. 대상은 다음 여섯 종류다: ① 기술유출·영업비밀 침해 형사사건의 압수수색·기소·판결(협력사·도면·이직 직원, 법인 양벌규정, 국가핵심기술·영업비밀 해당 여부, 무죄·집행유예 사유) ② 영업비밀·산업기술 보호 법령·양형기준·수사 절차의 개정·발의·발표 ③ 상장폐지 효력정지 가처분의 신청·결정, 정리매매, 상장적격성 실질심사 결정, 거래소 상장폐지 제도 개편 ④ 코스닥·중소 상장사 대표의 횡령·배임 기소·판결로 상장 유지가 문제 된 사례 ⑤ 수사·재판·상장폐지 위기에 놓인 다른 기업의 언론 대응을 보여 주는 기사(기업인의 무죄·불기소·영장 기각과 그 뒤 회사 입장, 수사 장기화로 인한 기업 피해, 거래정지·상장폐지 위기 기업 대표의 인터뷰·주주 대상 약속, 회사 측 반박이 중심인 기획 기사 — 회사 쪽 논조여도 포함) ⑥ 다른 상장사가 회사와 같은 절차를 밟는 소식(거래정지와 기간 변경, 상장적격성 실질심사 대상 결정, 개선기간 부여, 감사의견 거절, 관리종목 지정, 가처분에 따른 상장폐지 유예 등 거래소·법원 결정은 짧은 공시 기사여도 포함). 여섯 종류에 들면 넣고, 사건과 무관한 기사와 같은 사안의 중복만 keep=false. 설문조사·통계 해설, 해당 내용이 한 단락뿐인 정부 종합 경제정책 기사, 다른 회사의 경영권 분쟁, 칼럼·기고·법무법인 안내 글, 보안주·관련주·주가 전망, 이미 보도된 사건에서 새 내용 없이 같은 입장만 되풀이한 단신, 지방의회·단체의 촉구 성명, 한 주·하루 소식을 여러 건 모은 기사(주간 브리핑·뉴스 모음), 증시 수익률·시황이 중심이고 제도 내용은 한두 단락뿐인 기사, 협회·단체·조합·비상장 개인회사의 횡령·배임·입찰 분쟁은 keep=false. 받는 사람이 기사를 고르거나 고칠 수 없으니, 그대로 고객사에 나가도 되는 기사만 남긴다.
- 수사·재판 기사의 요약은 혐의·의혹·주장을 기사에 쓰인 수준 그대로 옮긴다. '혐의를 받는다'를 단정으로 바꾸지 않고, 누구의 주장인지(검찰·거래소·회사 측·투자자 등) 기사대로 밝힌다. 회사 측 입장·반론이 본문에 있으면 요약에 반드시 넣는다.
- 여러 소식을 모은 기사는 제목 기사와 다른 꼭지의 내용을 요약에 섞지 않는다. 제목 꼭지가 기준 미달이면 keep=false.
- 굵게 표시: 모든 기사(섹션 무관)의 요약에서 가장 중요한 핵심 사실 문장 딱 1개만 **굵게** 표시한다(0개·2개 이상 금지). 회사 및 CEO 기사는 대진첨단소재·유성준 대표·케이이엠텍에 관한 핵심 문장을 고른다.
- '○일 밝혔다', '○일 발표했다', '○일 전했다'처럼 발표 시점·경로만 알리는 문장은 요약에 넣지 않는다. 그 안의 핵심 사실만 바로 쓰고, 날짜 자체가 의미 있는 정보(선고일·심리기일·거래재개일·시행일 등)일 때만 날짜를 남긴다.
- 본문의 명백한 오탈자·띄어쓰기 오류를 그대로 옮기지 않는다. 다만 숫자·고유명사는 본문 그대로 쓴다.
- 요약 안에서 연도·날짜가 서로 맞는지 확인한다.
- 본문을 가져오지 못해 요약문만 있는 경우, 확인 가능한 범위에서만 요약하고 지어내지 않는다.
- 요약은 기본 한 단락이고, 줄바꿈이 필요하면 한 번만 나눈다. 입력된 모든 id에 대해 답한다.
- 요약 분량은 기준 8번을 반드시 지킨다: 기사 종류와 관계없이 180~230자(4~5줄)이며 이보다 길게 쓰지 않는다. 누가 무엇을 했는지와 결과를 먼저 쓰고 핵심 근거나 향후 절차 하나만 덧붙인다. 배경 설명과 부수 수치는 빼고, 기사에 없는 평가·전망·의미 부여 문장("~할 전망이다", "~로 평가할 수 있다", "~시사점을 제공한다" 등)으로 채우지 않는다.
- 요약의 모든 문장은 기사 본문에 근거가 있어야 한다. 기준 문서의 회사 설명은 판단용 배경지식일 뿐이니 요약에 옮겨 쓰지 않는다. 회사 간 관계(자회사·계열사·관계사·최대주주)는 본문에 그 표현이 있을 때만 쓴다. 시스템이 요약을 본문과 대조해 근거 없는 문장은 자동으로 지운다.
- 본문이 한두 문장뿐이라 요약할 사실이 없는 기사만 keep=false, reason="내용 부족"으로 둔다. 짧은 단신이라도 판결·결정·신청 같은 사실이 있으면 2~3줄로 써서 포함한다. 회사 및 CEO 기사는 짧아도 포함한다.
- 업계 섹션은 건수가 아니라 사건과의 관련성으로 고른다. 회사 및 CEO 기사는 빠뜨리지 않되, 업계 기사는 importance를 엄격하게 매긴다(3점은 아껴서). 중요도 3 미만은 싣지 않는다:
  5 = 대진첨단소재·유성준 대표·케이이엠텍(하이소닉)·에스앤알을 직접 다룬 기사
  4 = 회사 상황과 직접 맞닿는 업계 기사(배터리·이차전지 분야나 대기업 협력사의 기술유출 사건, 기술유출 판결의 무죄·집행유예·실형과 영업비밀·국가핵심기술 판단 기준, 상장폐지 효력정지 가처분 인용·기각과 정리매매 보류·재개, 거래소 상장폐지 제도 변경, 대표가 형사재판을 받는 코스닥 상장사의 상장 유지·경영권 분쟁·횡령·배임 고소 사례)
  3 = 그 밖에 참고할 만한 코스닥·중소 상장사 사례, 제도·기획 기사
  2 이하 = 관련성 기준을 통과하지 못하거나 간접적인 기사 → keep=false
  업계 기사의 대부분은 3이다. 관련성 기준이 애매하면 keep=false.
- press_release_guess는 대진첨단소재·케이이엠텍이 낸 입장문·보도자료 기사로 보이면 true.
- must_include=true는 아주 드물게만: 회사에 대한 법원·거래소·검찰의 결정, 상장폐지 제도 변경처럼 회사 상황을 직접 바꾸는 발표. 하루 0~2건이 정상.
""" + SUB_DESC


def review_batch(items: list[dict], max_chars: int, force: bool = False, note: str = "",
                 task: str = "review") -> dict[str, dict]:
    docs = []
    for it in items:
        docs.append({
            "id": it["id"], "제목": it["title"], "언론사(추정)": it.get("press") or "",
            "발행": it["pub_date"], "언어": it.get("lang", "ko"), "검색어": it.get("queries", []),
            "동일보도수": it.get("cluster_size", 1), "1차판단": it.get("triage", {}).get("reason", ""),
            "본문확보": it.get("body_ok", False),
            "본문": (it.get("body") or it.get("description") or "")[:max_chars],
        })
    user = json.dumps(docs, ensure_ascii=False)
    if force:
        user += "\n※ 담당자가 직접 추가한 기사다. keep=true로 두고 요약을 작성한다."
    if note:
        user += "\n※ " + note
    out = call_json(task, REVIEW_GUIDE, user, REVIEW_SCHEMA, max_tokens=1400 * len(items) + 500)
    return {r["id"]: r for r in out.get("results", []) if "id" in r}


# ── 3차: 전날·당일 게재분과 같은 사안인지 한 번에 점검 ──────
DEDUPE_SCHEMA = {
    "type": "object",
    "properties": {
        "drop": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "빼야 할 오늘 후보의 id"},
                    "same_as": {"type": "string", "description": "겹치는 기사 제목"},
                },
                "required": ["id", "same_as"],
            },
        }
    },
    "required": ["drop"],
}

DEDUPE_GUIDE = """[작업] 중복 점검.
'이미 게재'는 최근 며칠 동안 사이트에 올라간 기사다. '오늘 후보' 중
1) 이미 게재된 기사와 같은 발표·같은 사건을 다루는 기사(매체·제목이 달라도 같은 사안이면 중복).
   단, 이미 게재된 기사에 없던 새로운 사실(후속 절차, 판결·결정, 상대방 공식 입장·반론)이 핵심인 기사는 남긴다.
2) 오늘 후보끼리 같은 발표·같은 사건을 다루는 기사는 매체가 몇 곳이든 대표 1건만 남긴다. 주요 매체(종합일간지·경제지·통신사) 기사를 우선 남기고,
   주요 매체가 여럿이면 혐의·결정 내용과 당사자 반론이 함께 담긴 쪽을 남긴다.
   다른 기사에 없는 별개의 사건이 중심인 기사만 따로 남긴다.
'같은 사안 의심 쌍'은 시스템이 본문 단어가 많이 겹친다고 찾은 쌍이다. 쌍마다 같은 사건인지 반드시 판단한다.
'전날 게재분과 같은 사안 의심'은 시스템이 최근 게재 기사와 겹친다고 찾은 오늘 후보다. 항목마다 기존 기사와
같은 발표·같은 사건인지 반드시 판단한다. 같은 사안이면 오늘 후보를 뺀다.
남기는 경우는 기존 기사에 없던 새로운 사실(후속 절차, 판결·결정, 공식 입장·반론, 새 당사자)이 기사의 중심이거나
단신을 넘어선 기획·분석으로 확장된 경우뿐이다.
회사 및 CEO 섹션(대진첨단소재·유성준·케이이엠텍·에스앤알) 기사는 이 점검 대상이 아니다. 같은 사안이어도 빼지 않는다.
뺄 쪽은 중요도·정보량이 낮은 기사다. 해당이 없으면 빈 배열."""


GROUP_SCHEMA = {
    "type": "object",
    "properties": {
        "groups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "같은 사안을 한 줄로"},
                    "ids": {"type": "array", "items": {"type": "string"}, "description": "같은 사안을 다룬 기사 id 2개 이상"},
                },
                "required": ["topic", "ids"],
            },
        }
    },
    "required": ["groups"],
}

GROUP_GUIDE = """[작업] 같은 사안 묶기.
아래 기사 목록에서 같은 발표·같은 사건·같은 법안·같은 조사 결과를 다룬 기사끼리 묶는다.
- 매체, 제목 표현, 강조점이 달라도 같은 날의 같은 압수수색·같은 판결·같은 정부 발표·같은 법안 발의·같은 설문조사면 한 묶음이다.
- 한 기사가 두 사건을 함께 다루면, 다른 기사에 없는 사건이 중심일 때만 따로 둔다.
- 같은 주제(예: 기술유출)라도 사건·발표가 서로 다르면 묶지 않는다.
- 2건 이상인 묶음만 적는다. 어느 기사를 남길지는 정하지 않는다(시스템이 고른다)."""


def group_events(items: list[dict]) -> list[list[str]]:
    """같은 사안을 다룬 기사 id 묶음 목록. 대표 기사는 호출한 쪽이 매체 순위로 고른다."""
    if len(items) < 2:
        return []
    user = json.dumps([{"id": r["id"], "title": r["title"], "press": r.get("press", ""),
                        "lead": (r.get("summary") or "")[:200]} for r in items], ensure_ascii=False)
    out = call_json("review", GROUP_GUIDE, user, GROUP_SCHEMA, max_tokens=2000)
    ids = {r["id"] for r in items}
    groups, used = [], set()
    for g in out.get("groups", []):
        g_ids = [i for i in dict.fromkeys(g.get("ids", [])) if i in ids and i not in used]
        if len(g_ids) >= 2:
            groups.append(g_ids)
            used.update(g_ids)
    return groups


def dedupe(today: list[dict], recent: list[dict], pairs: list[tuple[str, str]] | None = None,
           cross: list[dict] | None = None) -> list[dict]:
    if not today:
        return []
    fmt = lambda r: {"title": r["title"], "press": r.get("press", ""), "lead": (r.get("summary") or "")[:160]}
    user = json.dumps({
        "이미 게재": [fmt(r) for r in recent],
        "오늘 후보": [{"id": r["id"], **fmt(r), "importance": r.get("importance", 3)} for r in today],
        "같은 사안 의심 쌍": [list(p) for p in (pairs or [])],
        "전날 게재분과 같은 사안 의심": cross or [],
    }, ensure_ascii=False)
    out = call_json("review", DEDUPE_GUIDE, user, DEDUPE_SCHEMA, max_tokens=2000)
    ids = {r["id"] for r in today}
    return [d for d in out.get("drop", []) if d.get("id") in ids]
