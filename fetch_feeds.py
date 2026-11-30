#!/usr/bin/env python3
"""피나케스 수집기 — 한국 커뮤니티 인기글/핫딜을 모아 조회·추천·댓글 수와 함께 정리한다.

- 소스별 '베스트/인기' 목록을 병렬로 수집 (약 200건 목표)
- 제목 토큰 유사도로 같은 사건을 묶어 중복 제거
- 소스별 상한 + 커뮤니티 골고루 섞기 (한 곳이 상단을 독점하지 않도록)
- AI 요약은 사용하지 않는다 (제목 클릭 시 원문으로 바로 이동하므로 불필요)
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

from lxml import etree, html

KST = timezone(timedelta(hours=9))
TARGET_ITEMS = 200

# 커뮤니티 편중 완화
SOURCE_CAP = 25         # 한 소스가 200건 중 차지할 수 있는 최대 건수
SOURCE_FLOOR = 5        # 한 소스가 최소한 이만큼은 목록에 보이게 (조회수가 없어도)
DIVERSITY_WINDOW = 10   # 최근 N건 안에서
DIVERSITY_MAX = 3       # 같은 소스는 최대 이 건까지만
DIVERSITY_RUN = 2       # 같은 소스 연속 배치 최대 개수

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "identity",
}

NSFW_KEYWORDS = [
    "ㅇㅎ", "후방", "19금", "17금", "야스", "섹스", "성관계", "누드", "음란",
    "약혐", "극혐", "성매매", "성범죄", "성폭행",
    "성인배우", "av배우", "야동", "야한", "노출", "몸매", "비키니", "속옷",
]

POLITICS_KEYWORDS = [
    "대통령", "국회", "의원", "정당", "민주당", "국민의힘", "국힘", "조국", "이재명",
    "윤석열", "한동훈", "탄핵", "총선", "대선", "정치", "여당", "야당", "국정",
    "비례", "공천", "검찰", "특검", "계엄", "보수", "진보", "페미",
]

STOPWORDS = {
    "ㅋㅋ", "ㅋㅋㅋ", "ㅎㅎ", "ㅎㅎㅎ", "진짜", "레전드", "근황", "논란", "충격",
    "이유", "결말", "실화", "미친", "대박", "속보", "단독", "펌", "오늘", "현재",
    "요즘", "갑자기", "결국", "이거", "저거", "그냥", "무슨", "어떻게", "사람들",
    "한국", "우리", "있는", "없는", "하는", "되는", "같은", "대한", "관련",
}


# ---------------------------------------------------------------- helpers
def fetch(url: str, timeout: int = 20, referer: str | None = None) -> bytes:
    headers = dict(HEADERS)
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
    if body[:2] == b"\x1f\x8b":
        try:
            body = gzip.decompress(body)
        except Exception:
            pass
    return body


def to_doc(url: str, timeout: int = 20) -> html.HtmlElement:
    raw = fetch(url, timeout=timeout)
    text = raw.decode("utf-8", "ignore") if is_utf8(raw) else raw.decode("cp949", "ignore")
    return html.fromstring(text)


def is_utf8(raw: bytes) -> bool:
    m = re.search(rb'charset=["\']?([\w-]+)', raw[:3000], re.I)
    if m:
        return m.group(1).lower() in (b"utf-8", b"utf8")
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def clean_text(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text.replace("\u200b", "")).strip()


def parse_int(text: str | None) -> int:
    """'1,234' '5.9만' '1.2천' '20.9 k' 같은 표기를 정수로."""
    if not text:
        return 0
    s = clean_text(text).replace(",", "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*(억|만|천|[kKmM])?", s)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2)
    if unit == "억":
        num *= 100_000_000
    elif unit == "만":
        num *= 10_000
    elif unit == "천":
        num *= 1_000
    elif unit in ("k", "K"):
        num *= 1_000
    elif unit in ("m", "M"):
        num *= 1_000_000
    return int(num)


COMMENT_SUFFIX = re.compile(r"\s*(?:\[(\d{1,4})\]|\((\d{1,4})\))\s*$")


def comments_in_title(title: str) -> int:
    m = COMMENT_SUFFIX.search(title.strip())
    if not m:
        return 0
    return int(m.group(1) or m.group(2))


def strip_comments(title: str) -> str:
    return COMMENT_SUFFIX.sub("", title.strip()).strip()


def make_id(url: str) -> str:
    return hashlib.md5(url.encode("utf-8")).hexdigest()[:12]


def clean_title(title: str) -> str:
    """목록 마크업이 제목에 섞여 들어온 꼬리표를 걷어낸다."""
    t = clean_text(title)
    t = re.sub(r"\s*답글추천\s*\+?\s*\d*\s*$", "", t)
    t = re.sub(r"\s*\[?\d{1,4}\]?\s*답글추천.*$", "", t)
    t = COMMENT_SUFFIX.sub("", t).strip()
    return t


def item(source, source_id, category, title, url, views, likes, comments, time_label) -> dict:
    raw_title = clean_text(title)
    comment_count = int(comments or 0) or comments_in_title(raw_title)
    return {
        "id": make_id(url),
        "category": category,
        "source": source,
        "source_id": source_id,
        "title": clean_title(raw_title),
        "url": url,
        "views": int(views or 0),
        "likes": int(likes or 0),
        "comments": comment_count,
        "time_label": clean_text(time_label) or "오늘",
    }


# ---------------------------------------------------------------- 클리앙
def fetch_clien(board: str, source: str, source_id: str, category: str, limit: int,
               popular: bool = True) -> list[dict]:
    url = f"https://www.clien.net/service/board/{board}"
    if popular:
        url += "?od=T33"
    doc = to_doc(url)
    out = []
    for row in doc.xpath("//div[contains(@class,'list_item') and contains(@class,'symph_row')]"):
        href = row.xpath(f".//a[contains(@href,'/service/board/{board}/')]/@href")
        title_el = row.xpath(".//a[@data-role='list-title-text']")
        title = clean_text(title_el[0].text_content()) if title_el else clean_text(" ".join(
            row.xpath(".//span[contains(@class,'subject_fixed')]//text() | "
                      ".//span[contains(@class,'list_subject')]//a//text()")))
        if not href or not title or title.startswith("공지"):
            continue
        link = "https://www.clien.net" + href[0].split("?")[0]
        views = parse_int("".join(row.xpath(".//span[contains(@class,'hit')]/text()")))
        likes = parse_int("".join(row.xpath(".//div[contains(@class,'list_symph')]//text()")))
        comments = parse_int(row.xpath(".//span[contains(@class,'rSymph05')]//text()")[0]
                             if row.xpath(".//span[contains(@class,'rSymph05')]//text()") else "")
        time_str = clean_text("".join(row.xpath(".//span[contains(@class,'timestamp')]/text()")))
        out.append(item(source, source_id, category, title, link, views, likes, comments, time_str))
        if len(out) >= limit:
            break
    return out


def fetch_clien_park() -> list[dict]:
    return fetch_clien("park", "클리앙", "clien", "issue", 40)


def fetch_clien_jirum() -> list[dict]:
    return fetch_clien("jirum", "클리앙 알뜰", "clien_deal", "deal", 40, popular=False)


def fetch_clien_use() -> list[dict]:
    return fetch_clien("use", "클리앙 사용기", "clien_use", "issue", 25)


# ---------------------------------------------------------------- 보배드림
def fetch_bobae(code: str, source: str, source_id: str, category: str, limit: int) -> list[dict]:
    doc = to_doc(f"https://www.bobaedream.co.kr/list?code={code}")
    out = []
    for row in doc.xpath("//tr[@itemtype='http://schema.org/Article']"):
        a = row.xpath(".//a[contains(@class,'bsubject')]")
        if not a:
            continue
        title = clean_text(a[0].text_content())
        href = a[0].get("href", "")
        if not title or not href:
            continue
        link = href if href.startswith("http") else "https://www.bobaedream.co.kr" + href
        views = parse_int("".join(row.xpath(".//td[contains(@class,'count')]//text()")))
        likes = parse_int("".join(row.xpath(".//td[contains(@class,'recomm')]//text()")))
        comments = parse_int("".join(row.xpath(".//span[contains(@class,'totreply')]//text()")))
        date_str = clean_text("".join(row.xpath(".//td[contains(@class,'date')]/text()")))
        out.append(item(source, source_id, category, title, link, views, likes, comments, date_str))
        if len(out) >= limit:
            break
    return out


def fetch_bobae_best() -> list[dict]:
    return fetch_bobae("best", "보배드림", "bobae", "issue", 35)


def fetch_bobae_humor() -> list[dict]:
    return fetch_bobae("humor", "보배드림", "bobae", "issue", 25)


# ---------------------------------------------------------------- 웃긴대학
def fetch_humoruniv() -> list[dict]:
    doc = to_doc("https://web.humoruniv.com/board/humor/list.html?table=pds")
    out = []
    for row in doc.xpath("//tr[starts-with(@id,'li_chk_pds-')]"):
        a = row.xpath(".//td[contains(@class,'li_sbj')]//a")
        if not a:
            continue
        title = clean_text(a[0].text_content())
        href = a[0].get("href", "")
        if not title or not href:
            continue
        link = href if href.startswith("http") else "https://web.humoruniv.com/board/humor/" + href.lstrip("/")
        views = parse_int("".join(row.xpath(".//td[contains(@class,'li_und')][1]/text()")))
        likes = parse_int("".join(row.xpath(".//td[contains(@class,'li_und')][2]//text()")))
        date_str = clean_text("".join(row.xpath(".//td[contains(@class,'li_date')]/text()")))
        out.append(item("웃긴대학", "humoruniv", "issue", title, link, views, likes, 0, date_str))
        if len(out) >= 30:
            break
    return out


# ---------------------------------------------------------------- SLR클럽
def fetch_slrclub() -> list[dict]:
    doc = to_doc("https://www.slrclub.com/bbs/zboard.php?id=hot_article")
    out = []
    for row in doc.xpath("//tr[.//a[contains(@href,'no=')]]"):
        a = row.xpath(".//td[contains(@class,'sbj')]//a")
        if not a:
            continue
        title = clean_text(a[0].text_content())
        href = a[0].get("href", "")
        if not title or not href:
            continue
        link = href if href.startswith("http") else "https://www.slrclub.com" + href
        views = parse_int("".join(row.xpath(".//td[contains(@class,'list_click')]/text()")))
        likes = parse_int("".join(row.xpath(".//td[contains(@class,'list_vote')]/text()")))
        date_str = clean_text("".join(row.xpath(".//td[contains(@class,'list_date')]/text()")))
        out.append(item("SLR클럽", "slr", "issue", title, link, views, likes, 0, date_str))
        if len(out) >= 35:
            break
    return out


# ---------------------------------------------------------------- 다모앙
def fetch_damoang(board: str, source: str, source_id: str, category: str, limit: int) -> list[dict]:
    doc = to_doc(f"https://damoang.net/{board}")
    out = []
    for a in doc.xpath("//a[contains(@class,'hover:bg-accent')]"):
        href = a.get("href", "")
        if not re.search(rf"/{board}/\d+$", href):
            continue
        title_el = a.xpath(".//span[contains(@class,'post-title')]")
        title = clean_text(title_el[0].text_content()) if title_el else ""
        if not title:
            continue
        link = href if href.startswith("http") else "https://damoang.net" + href
        likes = parse_int("".join(a.xpath(".//div[contains(@class,'w-[60px]')][1]//text()")))
        views = parse_int("".join(a.xpath(".//span[contains(@class,'md:w-[50px]')][1]//text()")))
        date_str = clean_text("".join(a.xpath(".//span[contains(@class,'md:w-[70px]')][1]//text()")))
        out.append(item(source, source_id, category, title, link, views, likes, 0, date_str))
        if len(out) >= limit:
            break
    return out


def fetch_damoang_free() -> list[dict]:
    return fetch_damoang("free", "다모앙", "damoang", "issue", 40)


def fetch_damoang_deal() -> list[dict]:
    return fetch_damoang("economy", "다모앙 알뜰", "damoang_deal", "deal", 25)


# ---------------------------------------------------------------- 인벤 핫벤
def fetch_inven_hot() -> list[dict]:
    doc = to_doc("https://hot.inven.co.kr/")
    out = []
    for row in doc.xpath("//div[contains(@class,'list-common') and contains(@class,'con')]"):
        a = row.xpath(".//a[contains(@href,'/board/')]")
        if not a:
            continue
        link = a[0].get("href", "")
        if not re.search(r"/\d{5,}$", link):
            continue
        title = clean_text(" ".join(row.xpath("./div[contains(@class,'title')]//text()")))
        # rank prefix 제거 ("12 제목")
        title = re.sub(r"^\d{1,3}\s+", "", title)
        if not title:
            continue
        views = parse_int("".join(row.xpath("./div[contains(@class,'hits')]//text()")))
        likes = parse_int("".join(row.xpath("./div[contains(@class,'reco')]//text()")))
        date_str = clean_text("".join(row.xpath("./div[contains(@class,'date')]//text()")))
        out.append(item("인벤", "inven", "issue", title, link, views, likes, 0, date_str))
        if len(out) >= 40:
            break
    return out


# ---------------------------------------------------------------- 딴지일보
def fetch_ddanzi() -> list[dict]:
    doc = to_doc("https://www.ddanzi.com/free")
    out = []
    for row in doc.xpath("//tr[.//a[contains(@href,'/free/')]]"):
        a = row.xpath(".//td[contains(@class,'title')]//a[contains(@href,'/free/')]")
        if not a:
            continue
        href = a[0].get("href", "")
        if not re.search(r"/free/\d+$", href):
            continue
        no_td = clean_text("".join(row.xpath(".//td[contains(@class,'no')]/text()")))
        if no_td.startswith("공지"):
            continue
        title = clean_text("".join(a[0].xpath(".//text()")))
        if not title:
            continue
        comments = parse_int("".join(row.xpath(".//span[contains(@class,'talk')]//text()")))
        likes = parse_int("".join(row.xpath(".//td[contains(@class,'voteNum')]//text()")))
        views = parse_int("".join(row.xpath(".//td[contains(@class,'hit')]//text()")))
        date_str = clean_text("".join(row.xpath(".//td[contains(@class,'time')]//text()")))
        out.append(item("딴지일보", "ddanzi", "issue", title, href, views, likes, comments, date_str))
        if len(out) >= 35:
            break
    return out


# ---------------------------------------------------------------- 아카라이브
def fetch_arca(board: str, source: str, source_id: str, category: str, limit: int) -> list[dict]:
    doc = to_doc(f"https://arca.live/b/{board}?sort=popular")
    out = []
    seen: set[str] = set()
    anchors = [a for a in doc.xpath("//a[contains(@class,'vrow') or contains(@class,'title')]")
               if re.search(rf"/b/{board}/(\d+)", a.get("href") or "")]
    # 제목 링크를 우선순위로
    anchors.sort(key=lambda a: 0 if "title" in (a.get("class") or "") else 1)
    for a in anchors:
        if "notice" in (a.get("class") or ""):
            continue
        m = re.search(rf"/b/{board}/(\d+)", a.get("href") or "")
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        title_el = a.xpath(".//span[contains(@class,'title')] | .//span[contains(@class,'col-title')]")
        title = clean_text(title_el[0].text_content()) if title_el else clean_text(a.text_content())
        if not title:
            continue
        holder = a
        parent = a.getparent()
        while parent is not None:
            if "vrow" in (parent.get("class") or ""):
                holder = parent
                break
            parent = parent.getparent()
        link = f"https://arca.live/b/{board}/{m.group(1)}"
        views = parse_int("".join(holder.xpath(".//span[contains(@class,'col-view')]//text()")))
        likes = parse_int("".join(holder.xpath(".//span[contains(@class,'col-rate')]//text()")))
        comments = parse_int("".join(holder.xpath(".//span[contains(@class,'comment-count')]//text()")))
        if not comments:
            comments = comments_in_title(title)
        date_str = clean_text("".join(holder.xpath(".//time/@datetime"))) or \
            clean_text("".join(holder.xpath(".//span[contains(@class,'col-time')]//text()")))
        out.append(item(source, source_id, category, title, link, views, likes, comments, date_str))
        if len(out) >= limit:
            break
    return out


def fetch_arca_deal() -> list[dict]:
    return fetch_arca("hotdeal", "아카라이브 핫딜", "arca_deal", "deal", 30)


def fetch_arca_issue() -> list[dict]:
    return fetch_arca("issue", "아카라이브", "arca", "issue", 30)


# ---------------------------------------------------------------- 네이트판
def fetch_pann() -> list[dict]:
    doc = to_doc("https://pann.nate.com/talk/ranking")
    out = []
    for li in doc.xpath("//ul[contains(@class,'post_wrap')]/li"):
        hrefs = [x.get("href", "") for x in li.xpath(".//a[contains(@href,'/talk/')]")]
        talk = [h for h in hrefs if re.search(r"/talk/\d+$", h)]
        dt = li.xpath(".//dt")
        if not talk or not dt:
            continue
        title = clean_text(dt[0].text_content())
        if not title:
            continue
        text = clean_text(li.text_content())
        mv = re.search(r"조회\s*([\d,.만천억]+)", text)
        ml = re.search(r"추천\s*([\d,.만천억]+)", text)
        link = "https://pann.nate.com" + talk[0] if talk[0].startswith("/") else talk[0]
        out.append(item("네이트판", "pann", "issue", title, link,
                        parse_int(mv.group(1)) if mv else 0,
                        parse_int(ml.group(1)) if ml else 0,
                        comments_in_title(title), ""))
        if len(out) >= 30:
            break
    return out


# ---------------------------------------------------------------- 엠팍
def fetch_mlbpark() -> list[dict]:
    doc = to_doc("https://mlbpark.donga.com/mp/b.php?b=best&m=list", timeout=25)
    out = []
    for row in doc.xpath("//tr[.//a[contains(@href,'m=view')]]"):
        a = row.xpath(".//a[contains(@href,'m=view')]")
        tds = row.xpath("./td")
        if not a or len(tds) < 5:
            continue
        title = clean_text(tds[1].text_content())
        if not title:
            continue
        link = a[0].get("href", "")
        if not link.startswith("http"):
            link = "https://mlbpark.donga.com" + link
        views = parse_int(tds[-1].text_content())
        out.append(item("엠팍", "mlbpark", "issue", title, link, views, 0, 0,
                        clean_text(tds[-2].text_content())))
        if len(out) >= 20:
            break
    return out


# ---------------------------------------------------------------- 뽐뿌 RSS
def fetch_ppomppu() -> list[dict]:
    root = etree.fromstring(fetch("https://www.ppomppu.co.kr/rss.php?id=ppomppu"))
    out = []
    for it in root.xpath("//item")[:20]:
        title = clean_text(it.findtext("title"))
        link = clean_text(it.findtext("link"))
        if not title or not link:
            continue
        time_label = "오늘"
        pub = clean_text(it.findtext("pubDate"))
        if pub:
            try:
                time_label = parsedate_to_datetime(pub).astimezone(KST).strftime("%m-%d %H:%M")
            except Exception:
                pass
        out.append(item("뽐뿌", "ppomppu", "deal", title, link, 0, 0, 0, time_label))
    return out


# ---------------------------------------------------------------- 수집 실행
COLLECTORS = [
    ("클리앙", fetch_clien_park),
    ("클리앙 사용기", fetch_clien_use),
    ("클리앙 알뜰", fetch_clien_jirum),
    ("보배드림", fetch_bobae_best),
    ("보배드림 유머", fetch_bobae_humor),
    ("웃긴대학", fetch_humoruniv),
    ("SLR클럽", fetch_slrclub),
    ("다모앙", fetch_damoang_free),
    ("다모앙 알뜰", fetch_damoang_deal),
    ("인벤", fetch_inven_hot),
    ("딴지일보", fetch_ddanzi),
    ("아카라이브", fetch_arca_issue),
    ("아카라이브 핫딜", fetch_arca_deal),
    ("네이트판", fetch_pann),
    ("엠팍", fetch_mlbpark),
    ("뽐뿌", fetch_ppomppu),
]


def collect() -> tuple[list[dict], dict]:
    results: dict[str, list[dict] | Exception] = {}

    def run(pair):
        name, fn = pair
        try:
            return name, fn()
        except Exception as exc:  # noqa: BLE001
            return name, exc

    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, res in pool.map(run, COLLECTORS):
            results[name] = res

    items: list[dict] = []
    stats: dict[str, int | str] = {}
    for name, _ in COLLECTORS:
        res = results.get(name)
        if isinstance(res, Exception):
            stats[name] = f"err: {type(res).__name__}"
        else:
            stats[name] = len(res)
            items.extend(res)
    return items, stats


# ---------------------------------------------------------------- 분류·점수
def classify(it: dict) -> None:
    title = it["title"].lower()
    it["isNsfw"] = any(k in title for k in NSFW_KEYWORDS)
    it["isPolitics"] = any(k in title for k in POLITICS_KEYWORDS)
    it["isSensitive"] = it["isNsfw"] or it["isPolitics"]
    # 조회수 중심, 추천·댓글은 보조 가중치
    it["hotScore"] = round(
        it["views"] + it["likes"] * 30 + it["comments"] * 15, 1
    )
    it["_tokens"] = tokens_of(it["title"])


def tokens_of(title: str) -> set[str]:
    t = re.sub(r"\.(jpg|jpeg|png|gif|mp4|webp|manhwa|insta)", " ", title, flags=re.I)
    t = re.sub(r"^(펌\)|속보\)|단독\)|ㅇㅎ\??|약혐\)|후방\)|\[[^\]]+\])\s*", "", t)
    t = re.sub(r"[^\w가-힣\s]", " ", t).lower()
    words = [w for w in t.split() if len(w) >= 2 and w not in STOPWORDS]
    tokens = set(words)
    for w in words:
        if len(w) >= 4:
            for i in range(len(w) - 1):
                tokens.add(w[i : i + 2])
    return tokens


def similar(a: set[str], b: set[str]) -> bool:
    if not a or not b:
        return False
    inter = len(a & b)
    union = len(a | b)
    if union and inter / union >= 0.42:
        return True
    minimum = min(len(a), len(b))
    return minimum >= 4 and inter >= 4 and inter / minimum >= 0.6


def dedupe(items: list[dict]) -> list[dict]:
    for it in items:
        classify(it)
    # 점수 높은 글을 대표로 삼아 같은 사건을 하나로 묶는다
    ordered = sorted(items, key=lambda x: x["hotScore"], reverse=True)
    clusters: list[dict] = []
    for it in ordered:
        host = None
        for cl in clusters:
            if cl["category"] != it["category"]:
                continue
            if similar(cl["_tokens"], it["_tokens"]):
                host = cl
                break
        if host is None:
            clusters.append({"rep": it, "members": [it], "_tokens": set(it["_tokens"]),
                             "category": it["category"]})
        else:
            host["members"].append(it)
            host["_tokens"] |= it["_tokens"]

    out = []
    for cl in clusters:
        rep = dict(cl["rep"])
        rep.pop("_tokens", None)
        sources = []
        for m in cl["members"]:
            if m["source"] not in sources:
                sources.append(m["source"])
        rep["communities"] = sources
        rep["crossCount"] = len(sources)
        rep["related"] = [
            {"source": m["source"], "title": m["title"], "url": m["url"],
             "views": m["views"], "likes": m["likes"], "comments": m["comments"]}
            for m in cl["members"][1:4]
        ]
        rep["isNsfw"] = any(m["isNsfw"] for m in cl["members"])
        rep["isPolitics"] = any(m["isPolitics"] for m in cl["members"])
        rep["isSensitive"] = rep["isNsfw"] or rep["isPolitics"]
        rep["hotScore"] = round(rep["hotScore"] + (len(sources) - 1) * 300, 1)
        out.append(rep)
    out.sort(key=lambda x: x["hotScore"], reverse=True)
    return out


def cap_per_source(items: list[dict], cap: int) -> list[dict]:
    """소스별 상한. 점수 높은 순으로 정렬된 순서를 그대로 두고 초과분만 버린다."""
    used: dict[str, int] = {}
    out: list[dict] = []
    for it in items:
        n = used.get(it["source"], 0)
        if n >= cap:
            continue
        used[it["source"]] = n + 1
        out.append(it)
    return out


def diversify(items: list[dict], target: int, floor: int = SOURCE_FLOOR) -> list[dict]:
    """조회수(점수) 순서를 지키면서 여러 커뮤니티 글이 골고루 섞이게 재배열한다.

    매번 '남은 글 중 점수가 가장 높은 소스'를 고르되,
    같은 소스가 연속으로 붙지 않고(DIVERSITY_RUN),
    최근 DIVERSITY_WINDOW 건 안에서 DIVERSITY_MAX 건을 넘지 않게 한다.
    조회수를 안 보여 주는 소스도 목록에 최소 floor 건은 들어가도록 마지막 즈음에 채운다.
    """
    queues: dict[str, list[dict]] = {}
    for it in items:
        queues.setdefault(it["source"], []).append(it)
    pos: dict[str, int] = {src: 0 for src in queues}
    need = {src: min(floor, len(q)) for src, q in queues.items()}
    taken: dict[str, int] = {src: 0 for src in queues}
    out: list[dict] = []
    recent: list[str] = []

    while len(out) < target:
        pending = [src for src in queues if pos[src] < len(queues[src])]
        if not pending:
            break

        def allowed(src: str) -> bool:
            if len(recent) >= DIVERSITY_RUN and all(s == src for s in recent[-DIVERSITY_RUN:]):
                return False
            return recent[-(DIVERSITY_WINDOW - 1):].count(src) < DIVERSITY_MAX

        deficit = sum(max(0, need[src] - taken[src]) for src in pending)
        if target - len(out) <= deficit:
            # 남은 자리가 '최소 노출' 몫뿐이면 그 소스들을 돌아가며 채운다
            pool = [src for src in pending if need[src] > taken[src]]
            pool.sort(key=lambda s: (taken[s] / need[s], -queues[s][pos[s]]["hotScore"]))
            if len(pool) > 1 and recent and pool[0] == recent[-1]:
                pool[0], pool[1] = pool[1], pool[0]
            pick = pool[0]
        else:
            candidates = [src for src in pending if allowed(src)] or pending
            pick = max(candidates, key=lambda s: queues[s][pos[s]]["hotScore"])
        out.append(queues[pick][pos[pick]])
        pos[pick] += 1
        taken[pick] += 1
        recent.append(pick)
        if len(recent) > DIVERSITY_WINDOW * 2:
            recent = recent[-DIVERSITY_WINDOW:]
    return out


def main() -> None:
    raw, stats = collect()
    clusters = dedupe(raw)
    issue = [it for it in clusters if it["category"] == "issue"]
    deal = [it for it in clusters if it["category"] == "deal"]

    # 상한을 걸어도 200건이 안 차면 상한을 조금씩 풀어 목표 건수를 채운다
    cap = SOURCE_CAP
    while True:
        capped = cap_per_source(clusters, cap)
        if len(capped) >= TARGET_ITEMS or cap >= len(clusters):
            break
        cap += 5
    keep = diversify(capped, TARGET_ITEMS)

    payload = {
        "updated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "stats": stats,
        "raw_count": len(raw),
        "counts": {"total": len(keep), "issue": sum(1 for i in keep if i["category"] == "issue"),
                   "deal": sum(1 for i in keep if i["category"] == "deal")},
        "items": keep,
    }
    out = Path(__file__).parent / "data.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", out)
    print("raw", len(raw), "clusters", len(clusters), "kept", len(keep),
          "issue", len(issue), "deal", len(deal), "cap", cap)
    print("stats", stats)
    per_source: dict[str, int] = {}
    for it in keep:
        per_source[it["source"]] = per_source.get(it["source"], 0) + 1
    print("sources", dict(sorted(per_source.items(), key=lambda kv: -kv[1])))
    run = best = 1
    for a, b in zip(keep, keep[1:]):
        run = run + 1 if a["source"] == b["source"] else 1
        best = max(best, run)
    print("max_same_source_run", best)


if __name__ == "__main__":
    main()
