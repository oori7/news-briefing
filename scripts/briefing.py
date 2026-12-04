#!/usr/bin/env python3
"""하루 두 번 뉴스 브리핑 생성기.

1) 언론사 RSS(실패하면 Google 뉴스 RSS)에서 지난 판 이후 새 기사만 모은다.
2) Gemini 무료 등급으로 비슷한 기사를 묶고(카테고리별 최대 10개) 요약·번역한다.
3) docs/data/editions/<id>.json 과 docs/data/index.json 을 쓴다.

외부 패키지 없이 파이썬 표준 라이브러리만 쓴다.
Gemini 호출은 한 번 실행에 최대 MAX_CALLS 번이며, 429(무료 한도 초과)를 받으면
재시도하지 않고 즉시 호출을 멈춘다. 요금이 나가지 않게 하는 핵심은
'결제 계정을 연결하지 않은 프로젝트의 API 키'를 쓰는 것이다(README 참고).
"""
import email.utils
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "docs", "data")
EDITIONS = os.path.join(DATA, "editions")
FEEDS = os.path.join(ROOT, "scripts", "feeds.json")

API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
# 무료 등급(Free of charge)으로 제공되는 모델만 순서대로 시도한다.
MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELS", "gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite").split(",") if m.strip()]
MAX_CALLS = int(os.environ.get("MAX_GEMINI_CALLS", "10"))
# 분야별 이슈 개수(카테고리마다 합계 8). 모자라면 다른 분야의 다음 순위 이슈로 채운다.
SECTIONS = [("경제", 3), ("정치", 2), ("사회", 1), ("연예·스포츠", 1), ("지구촌", 1)]
MAX_ISSUES = sum(n for _, n in SECTIONS)
SECTION_RULES = {
    False: """- 경제: 경제정책·금융·증시·환율·부동산·산업·기업·IT/과학기술·일자리 (어느 나라 이야기든 경제 주제면 경제)
- 정치: 한국 정치 — 대통령실·국회·정당·선거·정부 인사·외교안보·북한/남북관계·정치인 관련 수사와 재판
- 사회: 한국 사회 — 사건사고·재난·법원/검찰(정치인 외)·교육·노동·복지·보건·환경
- 연예·스포츠: 연예·방송·문화·스포츠
- 지구촌: 한국 밖 다른 나라에서 일어난 일 — 외국 정부·국제 분쟁·해외 사건 (경제 주제는 제외)""",
    True: """- 경제: 미국·세계 경제·기업·금융시장·기술 산업 (어느 나라 이야기든 경제 주제면 경제)
- 정치: 미국 정치 — 백악관·의회·대법원·선거·연방정부 정책
- 사회: 미국 사회 — 사건사고·재난·날씨 피해·보건·교육·이민 현장
- 연예·스포츠: 연예·방송·문화·스포츠
- 지구촌: 미국 밖 다른 나라에서 일어난 일 — 외국 정부·전쟁·국제 분쟁 (경제 주제는 제외)""",
}
MAX_ITEMS_PER_OUTLET = 60
UA = "Mozilla/5.0 (compatible; NewsBriefingBot/1.0; +https://github.com)"

log = lambda *a: print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 수집
def http_get(url, timeout=15, limit=3_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ko,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit), r.geturl()


def clean(text, n=None):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:n] if n else text


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError):
        d = None
    if d is None:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=KST)
    return d


def parse_feed(raw):
    """RSS 2.0 / Atom을 (title, link, published, desc) 목록으로."""
    root = ET.fromstring(raw)
    out = []
    strip = lambda t: t.split("}")[-1]
    for el in root.iter():
        tag = strip(el.tag)
        if tag not in ("item", "entry"):
            continue
        f = {"title": "", "link": "", "date": "", "desc": ""}
        for c in el:
            t = strip(c.tag)
            if t == "title":
                f["title"] = c.text or ""
            elif t == "link":
                f["link"] = (c.text or c.get("href") or "").strip() or f["link"]
            elif t in ("pubDate", "published", "updated", "date") and not f["date"]:
                f["date"] = c.text or ""
            elif t in ("description", "summary", "encoded") and not f["desc"]:
                f["desc"] = c.text or ""
        out.append((clean(f["title"]), f["link"], parse_date(f["date"]), clean(f["desc"], 400)))
    return out


def google_news_url(domain, foreign):
    q = urllib.parse.quote(f"site:{domain} when:1d")
    if foreign:
        return f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    return f"https://news.google.com/rss/search?q={q}&hl=ko&gl=KR&ceid=KR:ko"


def collect(cfg, foreign, start, end, seen):
    items, report = [], {}

    def take(src, rows, used):
        kept = 0
        for title, link, pub, desc in rows:
            if not title or not link or pub is None or link in seen:
                continue
            if not (start < pub <= end + timedelta(minutes=5)):
                continue
            seen.add(link)
            items.append({"id": f"{'f' if foreign else 'd'}{len(items)}", "outlet": src["outlet"],
                          "title": title, "url": link, "pub": pub, "desc": desc, "via": used})
            kept += 1
            if kept >= MAX_ITEMS_PER_OUTLET:
                break
        return kept

    for src in cfg:
        kept, used = 0, None
        for url in src["feeds"]:
            try:
                raw, _ = http_get(url)
                rows = parse_feed(raw)
            except Exception as e:  # noqa: BLE001
                log(f"  ! {src['outlet']} RSS 실패 {url}: {e}")
                continue
            if rows:
                used = "rss"
                kept += take(src, rows, "rss")
                if kept:
                    break
        # RSS가 막혔거나, 열려도 이번 기간의 새 기사가 0건이면 Google 뉴스로 한 번 더
        if not kept:
            try:
                raw, _ = http_get(google_news_url(src["domain"], foreign))
                rows = [(re.sub(r"\s+-\s+[^-]+$", "", t), l, d, de)  # 제목 끝 " - 언론사명" 제거
                        for t, l, d, de in parse_feed(raw)]
                used = "google"
                kept = take(src, rows, "google")
            except Exception as e:  # noqa: BLE001
                log(f"  ! {src['outlet']} Google 뉴스 실패: {e}")
        report[src["outlet"]] = f"{kept}건({'RSS' if used == 'rss' else 'Google 뉴스' if used else '실패'})"
        log(f"  {src['outlet']}: {report[src['outlet']]}")
    return items, report


def article_text(url, n=1800):
    """기사 본문 일부(og:description + 본문 문단). 실패하면 빈 문자열."""
    if "news.google.com" in url:
        return ""
    try:
        raw, _ = http_get(url, timeout=12, limit=1_500_000)
    except Exception:  # noqa: BLE001
        return ""
    page = raw.decode("utf-8", "ignore")
    page = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", page)
    m = re.search(r'(?is)<meta[^>]+(?:property|name)=["\'](?:og:description|description)["\'][^>]+content=["\']([^"\']+)', page)
    parts = [clean(m.group(1))] if m else []
    for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", page):
        t = clean(p)
        if len(t) > 40:
            parts.append(t)
        if sum(map(len, parts)) > n:
            break
    return " ".join(parts)[:n]


# ---------------------------------------------------------------- Gemini
class QuotaStop(Exception):
    pass


calls = 0
dead_models = set()
stopped = None  # 한 번 멈추면 이번 실행에서는 더 이상 호출하지 않는다


def gemini(prompt):
    """JSON을 돌려받는 Gemini 호출. 429면 QuotaStop으로 즉시 중단."""
    global stopped
    if stopped:
        raise QuotaStop(stopped)
    try:
        return _gemini(prompt)
    except QuotaStop as e:
        if "429" in str(e) or "상한" in str(e):
            stopped = str(e)  # 한도 문제면 이번 실행에서 더 이상 호출하지 않음
        raise


MIN_GAP = 13          # 초. 무료 등급 분당 5회 제한을 넘지 않게 호출 간격 유지
MAX_ATTEMPTS = 16     # 실패 포함 전체 요청 상한(안전장치)
attempts = 0
last_call = 0.0


def parse_json_text(data):
    """응답에서 JSON 본문을 꺼낸다(생각 부분 제외, ``` 울타리 제거, 앞뒤 잡음 무시)."""
    cand = (data.get("candidates") or [{}])[0]
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    text = re.sub(r"^\s*```(?:json)?|```\s*$", "", text.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise ValueError(f"JSON 아님 (finishReason={cand.get('finishReason')}): {text[:200]!r}")


def _post(model, prompt):
    global attempts, last_call
    if attempts >= MAX_ATTEMPTS:
        raise QuotaStop(f"실행당 요청 상한 {MAX_ATTEMPTS}회 도달")
    wait = MIN_GAP - (time.time() - last_call)
    if wait > 0:
        time.sleep(wait)
    attempts += 1
    last_call = time.time()
    body = json.dumps({
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }).encode()
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=body, headers={"Content-Type": "application/json", "x-goog-api-key": API_KEY})
    with urllib.request.urlopen(req, timeout=240) as r:
        return json.load(r)


def _gemini(prompt):
    """성공한 응답만 MAX_CALLS에 센다. 일시 오류(500/503/시간초과)는 같은 모델로 한 번 더."""
    global calls
    if not API_KEY:
        raise QuotaStop("GEMINI_API_KEY 없음")
    for model in MODELS:
        if model in dead_models:
            continue
        for retry in range(2):
            if calls >= MAX_CALLS:
                raise QuotaStop(f"실행당 호출 상한 {MAX_CALLS}회 도달")
            try:
                data = _post(model, prompt)
                calls += 1
                return parse_json_text(data)
            except urllib.error.HTTPError as e:
                msg = e.read()[:300].decode("utf-8", "ignore")
                if e.code == 429:
                    raise QuotaStop(f"무료 한도 초과(429) — {model}")
                log(f"  ! Gemini {model} HTTP {e.code}: {msg}")
                if e.code in (400, 403, 404):
                    dead_models.add(model)  # 이 키로 못 쓰는 모델 → 다음 무료 모델
                    break
                time.sleep(15)              # 500/503: 잠시 뒤 재시도
            except (TimeoutError, urllib.error.URLError) as e:
                log(f"  ! Gemini {model} 연결 실패: {e}")
            except (ValueError, KeyError, IndexError) as e:
                calls += 1                  # 응답은 받았으므로 사용량으로 센다
                log(f"  ! Gemini {model} 응답 형식 오류: {e}")
                break                       # 같은 모델 재시도 대신 다음 모델
    raise QuotaStop("사용 가능한 무료 모델 없음")


def cluster(items, foreign):
    """후보 이슈를 넉넉히(최대 20개) 받아 분야를 붙인다. 분야별 개수 맞추기는 pick_by_quota가 한다."""
    lines = "\n".join(f'{it["id"]}\t{it["outlet"]}\t{it["title"]}\t{it["desc"][:160]}' for it in items)
    lang = "영어" if foreign else "한국어"
    names = ", ".join(n for n, _ in SECTIONS)
    prompt = f"""다음은 지난 몇 시간 동안 새로 올라온 {'미국' if foreign else '한국'} 언론사 기사 목록이다(id, 언론사, 제목, 설명).
같은 사건·주제를 다룬 기사끼리 묶어 이슈를 만들고, 각 이슈에 분야(section)를 하나 붙여라.
분야는 다음 중 하나만 쓴다: {names}
{SECTION_RULES[foreign]}
- 후보 이슈를 최대 20개 고르되, 분야마다 있으면 다음 개수 이상 찾아라: 경제 5, 정치 3, 사회 3, 연예·스포츠 2, 지구촌 2.
- 뉴스 가치가 큰 순서로 정렬한다. 여러 언론사가 함께 다룬 이슈를 우선하고, 운세·날씨 예보·광고성 기사·사진만 있는 기사는 빼라.
- 각 이슈 제목은 {lang}로 짧게(예: '한국 대선 결과').
- 목록에 있는 id만 쓰고, 한 기사는 한 이슈에만 넣는다. 이슈당 기사는 최대 8개.
JSON만 출력: {{"issues":[{{"title":"...","section":"경제","ids":["d1","d4"]}}]}}

{lines}"""
    res = gemini(prompt)
    valid = {it["id"] for it in items}
    allowed = {n for n, _ in SECTIONS}
    out, used = [], set()
    for iss in (res.get("issues") or [])[:20]:
        ids = [i for i in iss.get("ids", []) if i in valid and i not in used][:8]
        sec = str(iss.get("section", "")).strip()
        if sec == "연예" or sec == "스포츠":
            sec = "연예·스포츠"
        if ids and sec in allowed:
            used.update(ids)
            out.append({"title": str(iss.get("title", "")).strip(), "section": sec, "ids": ids})
    return out


def pick_by_quota(issues):
    """분야별 정해진 개수만큼 고르고, 모자란 만큼 남은 이슈 중 순위가 높은 것으로 채운다."""
    chosen, short = [], []
    for sec, n in SECTIONS:
        got = [i for i in issues if i["section"] == sec][:n]
        chosen += got
        if len(got) < n:
            short.append(sec)
    rest = [i for i in issues if i not in chosen]
    chosen += rest[:MAX_ISSUES - len(chosen)]
    order = {sec: k for k, (sec, _) in enumerate(SECTIONS)}
    chosen.sort(key=lambda i: (order[i["section"]], issues.index(i)))
    return chosen, short


def summarize(issues, by_id, foreign):
    blocks = []
    for n, iss in enumerate(issues):
        arts = []
        for i in iss["ids"][:5]:
            it = by_id[i]
            body = it.get("text") or it["desc"]
            arts.append(f'- [{it["outlet"]}] {it["title"]}\n  {body}')
        blocks.append(f"### 이슈 {n}: {iss['title']}\n" + "\n".join(arts))
    if foreign:
        rule = ('각 이슈마다 "title"(영어 대표 제목), "title_ko"(한국어 제목), "summary"(영어 450~550자, '
                '언론사별로 무엇을 보도했는지 종합), "summary_ko"(summary의 충실한 한국어 번역)를 써라.')
        shape = '{"issues":[{"n":0,"title":"...","title_ko":"...","summary":"...","summary_ko":"..."}]}'
    else:
        rule = ('각 이슈마다 "title"(한국어 대표 제목)과 "summary"(한국어 400~500자, '
                '"○○일보는 …라고 전했다"처럼 언론사별 보도 내용을 종합)를 써라.')
        shape = '{"issues":[{"n":0,"title":"...","summary":"..."}]}'
    prompt = f"""아래 이슈별 기사 발췌만 근거로 요약하라.
{rule}
- 발췌에 없는 사실·숫자·배경지식을 덧붙이지 마라. 정보가 적으면 짧게 쓰고 제목만 확인된 기사라고 밝혀라.
- 원문 문장을 그대로 길게 옮기지 말고 자기 말로 다시 써라. 직접 인용은 짧게, 이슈당 1개까지.
JSON만 출력: {shape}

{chr(10).join(blocks)}"""
    res = gemini(prompt)
    got = {int(x.get("n", -1)): x for x in res.get("issues", []) if isinstance(x, dict)}
    return got


# ---------------------------------------------------------------- 조립
def fmt_pub(d, foreign):
    if foreign:
        et = d.astimezone(timezone(timedelta(hours=-5)))  # 표기용 미 동부(표준시)
        return et.strftime("%b %-d, %-I:%M %p ET")
    return d.astimezone(KST).strftime("%-m/%-d %H:%M")


def source_row(it, foreign):
    row = {"outlet": it["outlet"], "title": it["title"], "url": it["url"], "published": fmt_pub(it["pub"], foreign)}
    if it["via"] == "google":
        row["via"] = "Google 뉴스 링크(원문으로 이동)"
    return row


def fallback_issues(items, foreign):
    """Gemini를 못 쓸 때: 언론사별 최신 기사 1개씩을 RSS 설명과 함께 보여준다."""
    out, outlets = [], []
    for it in sorted(items, key=lambda x: x["pub"], reverse=True):
        if it["outlet"] in outlets:
            continue
        outlets.append(it["outlet"])
        iss = {"title": it["title"], "summary": it["desc"] or "(요약 없음 — 출처에서 원문을 확인하세요)",
               "sources": [source_row(it, foreign)]}
        if foreign:
            iss["title_ko"], iss["summary_ko"] = "", ""
        out.append(iss)
    return out[:MAX_ISSUES]


def build_category(items, foreign, notes):
    """(이슈 목록, 분야 부족 안내문)을 돌려준다."""
    name = "해외" if foreign else "국내"
    if not items:
        return [], ""
    by_id = {it["id"]: it for it in items}
    try:
        issues, short = pick_by_quota(cluster(items, foreign))
        for iss in issues:  # 본문 일부 가져오기(이슈당 최대 4건)
            for i in iss["ids"][:4]:
                by_id[i]["text"] = article_text(by_id[i]["url"])
        summ = summarize(issues, by_id, foreign)
    except QuotaStop as e:
        notes.append(f"{name}: Gemini 사용 중단({e}). 요약 없이 언론사별 최신 기사만 표시합니다.")
        return fallback_issues(items, foreign), ""
    out = []
    for n, iss in enumerate(issues):
        s = summ.get(n, {})
        row = {"section": iss["section"], "title": s.get("title") or iss["title"], "summary": s.get("summary", ""),
               "sources": [source_row(by_id[i], foreign) for i in iss["ids"]]}
        if foreign:
            row["title_ko"], row["summary_ko"] = s.get("title_ko", ""), s.get("summary_ko", "")
        out.append(row)
    fill = ""
    if short and len(out) >= MAX_ISSUES:
        fill = f"이번 시간대에 {', '.join(short)} 기사가 부족해 다른 분야 이슈로 채웠습니다."
    elif short:
        fill = f"이번 시간대에 {', '.join(short)} 기사가 부족했습니다."
    return out, fill


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def main():
    now = datetime.now(KST)
    mode = os.environ.get("MODE", "scheduled")  # scheduled(정기) | ondemand(새로 업데이트 버튼·수동 실행)
    index = load_json(os.path.join(DATA, "index.json"), {"editions": []})
    if mode == "ondemand":
        slot, ed_id, label = "ondemand", f"{now:%Y-%m-%d-%H%M}", f"수시 {now:%H:%M}"
    else:
        sched = os.environ.get("SCHEDULE", "").split()
        if len(sched) >= 2 and sched[1].isdigit():
            # 실행을 건 cron의 UTC 시(19~23시 = 한국 아침, 그 외 = 저녁)로 판을 정한다 → 늦게 시작해도 정확
            slot = "am" if 19 <= int(sched[1]) <= 23 else "pm"
        else:
            slot = "am" if now.hour < 12 else "pm"
        ed_id = f"{now:%Y-%m-%d}-{slot}"
        label = "아침 7시" if slot == "am" else "저녁 7시"
        # 정기 실행은 하루 두 시각 × (본 실행 + 예비 실행). 이번 판이 이미 있으면 예비 실행은 할 일이 없다.
        if any(e["id"] == ed_id for e in index["editions"]):
            log(f"[{ed_id}] 이미 만들어진 판이라 건너뜀")
            return

    # 직전 판(정기·수시 모두) 이후 기사만 모은다
    prev = sorted([e for e in index["editions"] if e["id"] != ed_id],
                  key=lambda e: e.get("collected_iso") or e["collected_at"])
    start = now - timedelta(hours=13)
    if prev and prev[-1].get("collected_iso"):
        last = datetime.fromisoformat(prev[-1]["collected_iso"])
        if now - last < timedelta(hours=48):  # 실행이 한 번 빠져도 그 사이 기사를 놓치지 않게
            start = last
    seen = set()
    for e in prev[-4:]:
        for c in ("domestic", "foreign"):
            for iss in load_json(os.path.join(EDITIONS, f"{e['id']}.json"), {}).get(c, []):
                seen.update(s["url"] for s in iss.get("sources", []))

    cfg = load_json(FEEDS, {})
    log(f"[{ed_id}] 기간 {start:%m-%d %H:%M} ~ {now:%m-%d %H:%M} KST")
    notes = []
    dom_items, dom_rep = collect(cfg["domestic"], False, start, now, seen)
    for_items, for_rep = collect(cfg["foreign"], True, start, now, seen)
    domestic, dom_fill = build_category(dom_items, False, notes)
    foreign, for_fill = build_category(for_items, True, notes)

    missing = [o for o, r in {**dom_rep, **for_rep}.items() if r.startswith("0건")]
    if missing:
        notes.append("이번 시간대에 새 기사를 찾지 못한 언론사: " + ", ".join(missing))
    via_google = [o for o, r in {**dom_rep, **for_rep}.items() if "Google" in r and not r.startswith("0건")]
    if via_google:
        notes.append("Google 뉴스 RSS로 수집한 언론사(링크가 Google 뉴스를 거쳐 원문으로 이동): " + ", ".join(via_google))

    edition = {"id": ed_id, "date": f"{now:%Y-%m-%d}", "slot": slot,
               "collected_at": f"{now:%Y-%m-%d %H:%M} KST",
               "window": f"{start:%m/%d %H:%M} ~ {now:%m/%d %H:%M} KST",
               "note": " / ".join(notes), "fill_note": {"domestic": dom_fill, "foreign": for_fill},
               "domestic": domestic, "foreign": foreign}
    os.makedirs(EDITIONS, exist_ok=True)
    with open(os.path.join(EDITIONS, f"{ed_id}.json"), "w", encoding="utf-8") as f:
        json.dump(edition, f, ensure_ascii=False, indent=1)

    entry = {"id": ed_id, "date": edition["date"], "slot": slot, "label": label,
             "count": len(domestic) + len(foreign), "collected_at": edition["collected_at"],
             "collected_iso": now.isoformat(timespec="seconds")}
    index["editions"] = [e for e in index["editions"] if e["id"] != ed_id] + [entry]
    with open(os.path.join(DATA, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)
    log(f"완료: 국내 {len(domestic)} · 해외 {len(foreign)} 이슈, Gemini 호출 {calls}회")


if __name__ == "__main__":
    main()
