# 하루 두 번 뉴스 브리핑

매일 아침 7시·저녁 7시(한국시간) 전에 국내 7개사(조선일보, 중앙일보, 한겨레, 경향신문, 한국경제, 연합뉴스, YTN)와
해외 3개사(NBC, CNN, ABC)의 새 기사를 모아, 비슷한 기사를 묶어 요약하는 공개 웹페이지입니다.

- 자동 실행: GitHub Actions (공개 저장소는 무료)
- 묶기·요약·번역: Google Gemini API **무료 등급**
- 웹페이지: GitHub Pages → `https://oori7.github.io/news-briefing/`

## 처음 한 번만 하는 설정

### 1. 저장소 만들기
GitHub에서 **New repository** → 이름 `news-briefing` → **Public** 선택 → Create.
이 폴더의 파일을 모두 올립니다(`.github/workflows/briefing.yml` 포함).

> 웹에서 폴더를 끌어다 올리면 이름이 점(.)으로 시작하는 `.github` 폴더가 빠질 수 있습니다.
> 그럴 땐 **Add file → Create new file**에서 파일 이름을 `.github/workflows/briefing.yml`로 적고 내용을 붙여넣으세요.

### 2. Gemini API 키 만들기 (무료 등급 유지)
1. https://aistudio.google.com 에 Google 계정으로 로그인 → **Get API key** → **Create API key** (새 프로젝트).
2. **결제(Billing)를 설정하지 마세요.** 결제 계정을 연결하지 않은 프로젝트는 무료 등급에만 머물고,
   무료 한도를 넘으면 요금 대신 요청 거부(429) 오류가 납니다.
3. 프로그램도 이중으로 막습니다: 한 번 실행에 Gemini 호출 최대 6회, 429를 한 번이라도 받으면 그 실행에서는 더 호출하지 않고
   요약 없이 언론사별 최신 기사만 게시합니다.

### 3. 키를 저장소에 등록
저장소 **Settings → Secrets and variables → Actions → New repository secret**
- Name: `GEMINI_API_KEY`
- Secret: 2번에서 만든 키

### 4. 웹페이지 켜기
**Settings → Pages → Build and deployment**: Source **Deploy from a branch**, Branch **main**, 폴더 **/docs** → Save.
몇 분 뒤 `https://oori7.github.io/news-briefing/` 에서 열립니다.

### 5. 첫 실행
**Actions** 탭 → (처음이면 워크플로 사용 허용) → **뉴스 브리핑 갱신** → **Run workflow**.
2~5분 뒤 페이지를 새로고침하면 새 판이 보입니다. 이후에는 매일 06:30·18:30(한국시간)에 자동 실행됩니다.

## 멈추기 / 다시 켜기
**Actions → 뉴스 브리핑 갱신 → ⋯ → Disable workflow** (다시 켤 때는 Enable workflow).

## 동작 방식
1. `scripts/feeds.json`의 언론사 RSS를 읽고, RSS가 없거나 막히면 Google 뉴스 RSS(`site:언론사주소`)로 대신 모읍니다.
   (중앙일보·YTN·CNN은 처음부터 Google 뉴스 RSS를 씁니다. 이 경우 링크는 Google 뉴스를 거쳐 원문으로 이동합니다.)
2. 직전 판 이후에 올라온 기사만 남기고, 최근 4개 판에 실린 링크는 뺍니다.
3. Gemini로 같은 사건 기사를 묶어 카테고리별 최대 10개 이슈를 고르고, 기사 본문 일부를 읽어
   국내는 한국어 400~500자, 해외는 영어 요약 + 한국어 번역을 만듭니다.
4. `docs/data/`에 저장하고 커밋하면 GitHub Pages에 바로 반영됩니다.

## 바꾸고 싶을 때
- 언론사 RSS 주소: `scripts/feeds.json`
- 실행 시각: `.github/workflows/briefing.yml`의 `cron` (UTC 기준, 한국시간 −9시간)
- 사용할 무료 모델: 워크플로 `env`에 `GEMINI_MODELS: "모델1,모델2"` 추가
