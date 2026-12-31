# 대진첨단소재 데일리 뉴스 모니터링

공유용 사이트 주소: https://daejin-daily.vercel.app/ (저장소에 올라가면 자동 반영)

매일 아침 네이버 뉴스(전체 키워드)와 구글·빙 뉴스(회사 및 CEO 키워드)에서 기사를 모으고, AI가 기준에 맞는 기사만 골라 (제목 링크 · [매체명] – 날짜 · 요약) 형식으로 정리해 웹사이트에 올립니다. fandom-news와 같은 구조입니다.

- 섹션: **[회사 및 CEO]** 대진첨단소재·유성준·케이이엠텍·하이소닉·에스앤알 / **[업계]** 상장폐지·거래정지·기술유출·지배구조·횡령·배임·오너리스크
- 수집 구간: 전날 08:30 ~ 오늘 08:30 (주말·공휴일 포함 매일)
- 회사 및 CEO 기사는 주가·증권 기사까지 건수 제한 없이 모두 게재, 업계 기사는 하루 20건 이내

## 처음 설정 (한 번만)

1. GitHub에서 새 저장소 만들기: 이름 `daejin-news`, **Public**
2. **Add file → Upload files** → 압축을 푼 `daejin-news` 폴더 안의 내용 전체를 끌어다 놓기 → Commit changes
   (`.github` 폴더가 꼭 같이 올라가야 합니다. 숨김 폴더라 안 보이면 “숨긴 항목 표시”를 켜세요)
3. **Settings → Secrets and variables → Actions → New repository secret** 3개 등록

   | Name | Value |
   |---|---|
   | `NAVER_CLIENT_ID` | 네이버 Client ID (fandom-news와 같은 값 사용 가능) |
   | `NAVER_CLIENT_SECRET` | 네이버 Client Secret (fandom-news와 같은 값 사용 가능) |
   | `GEMINI_API_KEY` | Gemini API 키 — **새 키 권장** (같은 키를 쓰면 fandom-news와 하루 무료 한도를 나눠 씀) |

   fandom-news에서 예전 개발자센터 키를 쓰고 있다면 **Variables**에 `NAVER_API_MODE` = `legacy`도 똑같이 추가합니다.
4. **Settings → Actions → General → Workflow permissions** → **Read and write permissions** → Save
5. **Settings → Pages → Build and deployment → Source** → **GitHub Actions**
6. **Actions → Daily monitor → Run workflow** → hours 칸에 `24` → Run
   10~20분 뒤 사이트 주소: `https://<GitHub아이디>.github.io/daejin-news/`

GitHub 예약 실행은 늦어지는 날이 있습니다. 제시간에 돌리려면 fandom-news처럼 cron-job.org에서 매일 08:30에 이 저장소의 `daily.yml` workflow를 호출하도록 작업을 하나 더 만드세요.

## 사이트 쓰는 법
- **일간/기간**: 기간을 고르면 여러 날을 한 화면에 모아 봅니다.
- **체크 → 「메일 형식으로 복사」**: 체크한 기사만 메일 양식으로 복사됩니다. 「머리말·섹션명 포함」을 끄면 기사만 복사됩니다.
- **삭제**: 잘못 들어간 기사는 기사 옆 「삭제」로 뺍니다(되돌리기 가능). 모든 화면에 반영하려면 「삭제 저장 설정」에 GitHub 키를 등록합니다.
- **점검 모드**: 주소 끝에 `#review`를 붙이면 「제외된 기사」 탭과 AI 판정 사유가 보입니다.

## 운영 중 손볼 때

| 하고 싶은 것 | 방법 |
|---|---|
| 검색어 추가·삭제 | `config/queries.yaml`에서 `- q: 검색어` 줄 수정 |
| 선별 기준 수정 | `config/criteria.md` 수정 (AI가 이 문서대로 판정) |
| 업계 하루 건수·수집 시각 | `config/settings.yaml`의 `section_caps`, `cutoff_time` (시각을 바꾸면 `.github/workflows/daily.yml`의 cron도 함께) |
| 빠진 기사 직접 추가 | Actions → **Manual edit** → action `add`, 기사 링크, 섹션 선택 |
| 잘못 들어간 기사 빼기 | 사이트에서 「삭제」 또는 Actions → **Manual edit** → action `remove` |
| AI 오류로 판정 못 받은 기사 재처리 | Actions → **Redo failed** |

## 참고
- 저장소가 Public이라 `config/criteria.md`와 검색어도 누구나 볼 수 있습니다. 대응 전략 등 내부 정보는 이 저장소에 적지 마세요. 사이트 자체는 검색엔진에 노출되지 않게 설정돼 있지만(noindex), 주소를 아는 사람은 볼 수 있습니다.
- 요약은 기사 본문에 있는 내용만 씁니다. 혐의·의혹은 기사에 쓰인 수준 그대로 옮기고, 본문과 대조해 근거 없는 문장은 자동으로 지웁니다.

## 앵커PE 모니터링(anchor 폴더)
같은 저장소에서 따로 도는 두 번째 사이트입니다. 화면은 `anchor/docs`, 검색어·매체 순위는 `anchor/config/settings.yaml`, 넣고 빼는 기준은 `anchor/config/criteria.md`에 있습니다. Daily monitor가 끝나면 `anchor.yml`이 이어서 실행됩니다. `anchor/backfill.txt`의 날짜를 바꿔 올리면 그날부터 지난 기사를 채웁니다.
