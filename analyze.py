"""
네이버 키워드 경쟁도 분석 (헤드리스)

키는 환경변수(= GitHub Secrets)에서 읽습니다.
결과는 results/latest.json 과 results/latest.csv 로 떨어집니다.

황금 키워드 판정은 "비율"이 아니라 "내 블로그가 실제로 상위에 들 수 있나"로 봅니다.
자세한 기준은 아래 judge() 주석에 있습니다.

사용:
    python scripts/analyze.py "대치동 미용실"
    python scripts/analyze.py --file keywords.txt --visitors 200
"""

import argparse
import base64
import csv
import hashlib
import hmac
import html
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from threading import Lock

import requests

# ==========================================
# 1. 설정
# ==========================================
AD_CUSTOMER_ID = os.environ.get("AD_CUSTOMER_ID", "")
AD_ACCESS_LICENSE = os.environ.get("AD_ACCESS_LICENSE", "")
AD_SECRET_KEY = os.environ.get("AD_SECRET_KEY", "")
SEARCH_CLIENT_ID = os.environ.get("SEARCH_CLIENT_ID", "")
SEARCH_CLIENT_SECRET = os.environ.get("SEARCH_CLIENT_SECRET", "")

AD_BASE = "https://api.searchad.naver.com"
AD_URI = "/keywordstool"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

KST = timezone(timedelta(hours=9))

STATUS = Counter()
STATUS_LOCK = Lock()


def note(where, code):
    with STATUS_LOCK:
        STATUS[f"{where} {code}"] += 1


def log(msg):
    print(msg, flush=True)


class Throttle:
    """초당 요청 수를 스레드 전체에서 제한합니다"""

    def __init__(self, per_sec):
        self.gap = 1.0 / per_sec
        self.lock = Lock()
        self.next_at = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            if now < self.next_at:
                time.sleep(self.next_at - now)
                now = self.next_at
            self.next_at = now + self.gap


blog_throttle = Throttle(4)
web_throttle = Throttle(3)


# ==========================================
# 2. 블로그 체급
# ==========================================
# 하루 방문자수로 "몇 개까지의 경쟁자를 넘어설 수 있나"를 정합니다.
#   soft = 이 정도 글 수까지는 잘 쓰면 상위권에 듭니다
#   hard = 여기까지가 현실적인 한계. 넘어가면 운에 맡기는 영역입니다
TIERS = [
    (300,   "작음",  800,   3000),
    (1000,  "중간",  3000,  10000),
    (10**9, "큼",    10000, 40000),
]


def tier_of(visitors):
    for limit, name, soft, hard in TIERS:
        if visitors < limit:
            return name, soft, hard
    return TIERS[-1][1], TIERS[-1][2], TIERS[-1][3]


# ==========================================
# 3. 키워드 출처
# ==========================================
def get_autocomplete(keyword):
    """네이버 자동완성어"""
    web_throttle.wait()
    try:
        res = requests.get(
            "https://ac.search.naver.com/nx/ac",
            params={"q": keyword, "con": 1, "frm": "nv", "ans": 2,
                    "r_format": "json", "r_enc": "UTF-8", "st": 100},
            headers={"User-Agent": UA, "Referer": "https://www.naver.com/"},
            timeout=6,
        )
        note("자동완성", res.status_code)
        if res.status_code != 200:
            return []
        items = res.json().get("items")
        return [i[0] for i in items[0]] if items else []
    except Exception as e:
        note("자동완성", type(e).__name__)
        return []


# 연관검색어 영역만 집어냅니다.
# 예전에는 class 에 keyword 가 들어가면 뭐든 긁었는데,
# 네이버 쇼핑·광고 영역에도 그런 클래스가 붙어서
# 싱가폴 식당 글에 "로켓프레시" 같은 게 딸려왔습니다.
RELATED_PATTERNS = [
    re.compile(r'class="[^"]*(?:lst_related_srch|related_srch)[^"]*"(.*?)</ul>', re.S),
    re.compile(r'class="[^"]*related_[a-z_]*keyword[^"]*"(.*?)</ul>', re.S),
]
ITEM_PATTERN = re.compile(r'<a[^>]*>(?:\s*<[^>]+>)*\s*([^<]{2,30})\s*<', re.S)


def get_related_searches(keyword):
    """검색 결과 화면에 뜨는 연관 검색어를 읽어옵니다"""
    out = []
    for url in ("https://m.search.naver.com/search.naver",
                "https://search.naver.com/search.naver"):
        web_throttle.wait()
        try:
            res = requests.get(url, params={"query": keyword},
                               headers={"User-Agent": UA,
                                        "Referer": "https://www.naver.com/"},
                               timeout=8)
            note("연관검색어", res.status_code)
            if res.status_code != 200:
                continue
            body = res.text
            for pat in RELATED_PATTERNS:
                for block in pat.findall(body):
                    for m in ITEM_PATTERN.findall(block):
                        w = html.unescape(m).strip()
                        if 1 < len(w) <= 30 and w not in out and not w.startswith("http"):
                            out.append(w)
                if out:
                    break
            if out:
                break
        except Exception as e:
            note("연관검색어", type(e).__name__)
    return out[:40]


# ==========================================
# 4. 검색광고 API
# ==========================================
def get_ad_header(method, uri):
    ts = str(int(time.time() * 1000))
    digest = hmac.new(AD_SECRET_KEY.encode(), f"{ts}.{method}.{uri}".encode(),
                      hashlib.sha256).digest()
    return {"Content-Type": "application/json; charset=UTF-8",
            "X-Timestamp": ts, "X-API-KEY": AD_ACCESS_LICENSE,
            "X-Customer": str(AD_CUSTOMER_ID),
            "X-Signature": base64.b64encode(digest).decode()}


def to_int(v):
    if isinstance(v, str) and "<" in v:
        return 5
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def fetch_volumes(keywords, collect_related=False):
    volumes, related = {}, {}
    uniq = list(dict.fromkeys(k.replace(" ", "") for k in keywords if k))
    for i in range(0, len(uniq), 5):
        chunk = uniq[i:i + 5]
        try:
            res = requests.get(AD_BASE + AD_URI,
                               params={"hintKeywords": ",".join(chunk), "showDetail": "1"},
                               headers=get_ad_header("GET", AD_URI), timeout=12)
            note("검색광고", res.status_code)
            if res.status_code == 200:
                for item in res.json().get("keywordList", []):
                    kw = item["relKeyword"]
                    v = to_int(item.get("monthlyPcQcCnt")) + to_int(item.get("monthlyMobileQcCnt"))
                    if kw in chunk:
                        volumes[kw] = v
                    elif collect_related:
                        related[kw] = v
            elif res.status_code == 429:
                time.sleep(1.5)
        except Exception as e:
            note("검색광고", type(e).__name__)
        time.sleep(0.2)
    return volumes, related


def inspect_blog(keyword):
    """
    블로그 발행량과, 상위 10개가 얼마나 최근 글인지를 한 번에 봅니다.
    display 를 10으로 올려도 호출 수는 같아서 공짜로 얻는 정보입니다.

    돌려주는 값: (총건수, 최근6개월_개수, 표본수)
    총건수가 None 이면 조회 실패입니다.
    """
    headers = {"X-Naver-Client-Id": SEARCH_CLIENT_ID,
               "X-Naver-Client-Secret": SEARCH_CLIENT_SECRET}
    cutoff = datetime.now(KST) - timedelta(days=182)
    for attempt in range(3):
        blog_throttle.wait()
        try:
            res = requests.get("https://openapi.naver.com/v1/search/blog.json",
                               headers=headers,
                               params={"query": keyword, "display": 10}, timeout=8)
            note("블로그검색", res.status_code)
            if res.status_code == 200:
                data = res.json()
                items = data.get("items", [])
                fresh = 0
                for it in items:
                    d = (it.get("postdate") or "").strip()
                    if len(d) == 8 and d.isdigit():
                        try:
                            when = datetime(int(d[:4]), int(d[4:6]), int(d[6:]), tzinfo=KST)
                            if when >= cutoff:
                                fresh += 1
                        except ValueError:
                            pass
                return data.get("total", 0), fresh, len(items)
            if res.status_code in (429, 500, 502, 503):
                time.sleep(1.0 * (attempt + 1))
                continue
            return None, 0, 0
        except Exception as e:
            note("블로그검색", type(e).__name__)
            time.sleep(0.5 * (attempt + 1))
    return None, 0, 0


# ==========================================
# 5. 판정
# ==========================================
def judge(vol, blog, fresh, sample, soft, hard):
    """
    "비율이 좋은가"가 아니라 "내가 실제로 상위에 올라갈 수 있나"로 봅니다.

    예전 기준은 블로그수/검색량 비율만 봤습니다. 그래서 검색량 10만에
    글이 1만 개인 키워드가 비율 0.1 로 황금이 됐습니다. 비율은 좋지만
    작은 블로그가 글 1만 개를 제치는 건 다른 문제입니다.

    그래서 두 가지를 곱합니다.
      상위권 확률  - 경쟁 글이 몇 개나 있는지 (절대 수치)
      검색량       - 올라갔을 때 들어오는 사람 수
    둘을 곱한 값이 기대노출이고, 이 숫자로 줄을 세웁니다.

    최근 글 비율도 반영합니다. 경쟁 글이 전부 몇 년 전 글이면 비집고
    들어갈 틈이 있고, 전부 이번 달 글이면 다들 달려드는 중이라 어렵습니다.
    """
    if blog is None:
        return {"등급": "조회실패", "역할": "버림", "기대노출": 0, "상위권확률": 0}

    # 경쟁 글 수로 보는 상위 10위 진입 확률
    if blog <= soft:
        p = 0.40
    elif blog <= hard:
        p = 0.12
    elif blog <= hard * 3:
        p = 0.02
    elif blog <= hard * 10:
        p = 0.004
    else:
        p = 0.001

    # 경쟁 글이 낡았으면 올려주고, 다들 지금 쓰는 중이면 내립니다
    if sample >= 5:
        rate = fresh / sample
        if rate <= 0.2:
            p *= 1.3
        elif rate >= 0.8:
            p *= 0.75

    expect = vol * p

    if vol < 100:
        return {"등급": "검색량 부족", "역할": "버림", "기대노출": round(expect),
                "상위권확률": round(p, 4)}

    # 등급 이름은 블로그 라이터가 읽을 수 있게 그대로 둡니다
    if blog <= soft and vol >= 300:
        g, role = "황금", "제목"
    elif blog <= soft:
        g, role = "좋음", "소제목"
    elif blog <= hard and vol >= 500:
        g, role = "좋음", "소제목"
    elif blog <= hard:
        g, role = "보통", "본문"
    elif vol >= 3000:
        # 상위권은 어렵지만 제목이나 본문에 넣어 두면 흘러드는 게 있습니다
        g, role = "보통", "본문"
    else:
        g, role = "포화", "태그"

    return {"등급": g, "역할": role, "기대노출": round(expect), "상위권확률": round(p, 4)}


# ==========================================
# 5-2. 입력 읽기
# ==========================================
# 키워드는 세 층입니다.
#   업체 - 업체가 못 박은 것. 숫자가 어떻든 무조건 글에 들어갑니다.
#   직접 - 내가 넣기로 한 것. 역시 반드시 들어갑니다.
#   씨앗 - 여기서 연관어를 발굴합니다. 쓸지 말지는 숫자가 정합니다.
SECTION_ALIASES = {
    "업체": "업체", "필수": "업체", "지정": "업체", "업체지정": "업체", "협찬": "업체",
    "직접": "직접", "내": "직접", "내키워드": "직접", "본인": "직접",
    "씨앗": "씨앗", "발굴": "씨앗", "탐색": "씨앗",
    "후보": "후보", "아이디어": "후보", "제안": "후보",
}
SECTION_RE = re.compile(r"^\[\s*([^\]]+?)\s*\]$")
# 목록 기호만 떼어냅니다. 뒤에 공백을 요구해서 "3M 테이프" 같은 건 안 건드립니다.
BULLET_RE = re.compile(r"^(?:[-•*]|\d+[.)])\s+")


def grams(word, n=2):
    w = word.replace(" ", "")
    return {w[i:i + n] for i in range(len(w) - n + 1)}


def make_relevance_gate(seeds):
    """
    발굴된 키워드가 글 주제와 상관있는지 봅니다.

    네이버가 돌려주는 연관검색어·자동완성에는 엉뚱한 게 섞입니다.
    글자 두 개가 겹치는지로 거릅니다. 싱가폴식당과 로켓프레시는
    겹치는 두 글자가 없어서 걸러지고, 성심당과 성심당층층크레페는
    "성심", "심당"이 겹쳐서 통과합니다.

    씨앗·업체·직접·후보 키워드는 이 문을 지나지 않습니다.
    직접 넣으신 것과 Claude 가 글을 읽고 고른 것은 이미 주제 안이니까요.
    """
    pool = set()
    for s in seeds:
        pool |= grams(s)
    if not pool:
        return lambda w: True, pool
    return (lambda w: bool(grams(w) & pool)), pool


def parse_input(text):
    """
    [업체]
    대치동 미용실
    무이헤어

    [직접]
    성현 디자이너

    [씨앗]
    남자 커트

    구역 표시 없이 쓰면 전부 씨앗입니다. 줄 앞에 ! 를 붙이면 업체,
    + 를 붙이면 직접으로도 넣을 수 있습니다.
    """
    out = {"업체": [], "직접": [], "씨앗": [], "후보": []}
    current = "씨앗"
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue

        m = SECTION_RE.match(s)
        if m:
            key = m.group(1).replace(" ", "")
            current = SECTION_ALIASES.get(key, "씨앗")
            continue

        bucket = current
        if s.startswith("!"):
            bucket, s = "업체", s[1:].strip()
        elif s.startswith("+"):
            bucket, s = "직접", s[1:].strip()

        # 한 줄에 쉼표로 여러 개를 적을 수 있습니다.
        # Run workflow 입력 칸이 "쉼표로 구분"이라고 안내하니 여기서도 받아야 합니다.
        for piece in s.split(","):
            piece = BULLET_RE.sub("", piece.strip())
            piece = " ".join(piece.split()).strip()
            if piece and piece not in out[bucket]:
                out[bucket].append(piece)
    return out


# ==========================================
# 6. 분석
# ==========================================
def run_analysis(groups, sources, per_seed, min_vol, max_total, soft, hard):
    origin, found = {}, {}

    # 업체 키워드와 직접 키워드는 그 자체로 좋은 씨앗이기도 합니다
    seeds = groups["씨앗"] or (groups["업체"] + groups["직접"])
    for extra_seed in groups["업체"] + groups["직접"]:
        if extra_seed not in seeds:
            seeds.append(extra_seed)

    # 후보는 글을 읽고 고른 키워드라 확장 없이 바로 검색량만 재면 됩니다.
    # 주제 판단은 이미 끝났으니 관련성 문도 지나지 않습니다.
    is_ok, gate_pool = make_relevance_gate(seeds + groups["후보"])
    dropped = []

    # 반드시 글에 들어가야 하는 키워드. 숫자로 걸러내지 않습니다.
    fixed_of = {}
    for kw in groups["업체"]:
        fixed_of[kw.replace(" ", "")] = "업체"
    for kw in groups["직접"]:
        fixed_of.setdefault(kw.replace(" ", ""), "직접")

    for seed in seeds:
        got = []
        if "연관검색어" in sources:
            rel = get_related_searches(seed)
            got += rel
            log(f"  {seed} · 연관검색어 {len(rel)}개")
        if "자동완성" in sources:
            ac = get_autocomplete(seed)
            got += ac
            log(f"  {seed} · 자동완성 {len(ac)}개")

        key = seed.replace(" ", "")
        origin.setdefault(key, seed)
        found.setdefault(key, True)
        kept = 0
        for w in got:
            if kept >= per_seed:
                break
            k = w.replace(" ", "")
            if k in found:
                continue
            if not is_ok(k):
                dropped.append(w)
                continue
            origin.setdefault(k, seed)
            found[k] = True
            kept += 1

    for w in groups["후보"]:
        k = w.replace(" ", "")
        origin.setdefault(k, "후보")
        found.setdefault(k, True)
    if groups["후보"]:
        log(f"  글에서 고른 후보 {len(groups['후보'])}개 추가")

    if "광고 연관키워드" in sources:
        _, extra = fetch_volumes(seeds, collect_related=True)
        top = sorted(extra.items(), key=lambda x: -x[1])[:per_seed * len(seeds)]
        added = 0
        for k, _ in top:
            if k in found:
                continue
            if not is_ok(k):
                dropped.append(k)
                continue
            origin.setdefault(k, seeds[0])
            found[k] = True
            added += 1
        log(f"  광고 연관키워드 {added}개 추가")

    if dropped:
        log(f"  주제와 멀어서 버림 {len(dropped)}개: {', '.join(dropped[:8])}"
            + (" 외" if len(dropped) > 8 else ""))

    targets = list(found)
    log(f"후보 {len(targets)}개 확보. 검색량 조회 중…")

    volumes, _ = fetch_volumes(targets)

    seed_keys = {s.replace(" ", "") for s in seeds}
    ranked = sorted(targets, key=lambda k: -volumes.get(k, 0))

    # 고정 키워드가 맨 앞. 검색량이 0이어도 빠지지 않습니다.
    picked = [k for k in fixed_of if k in found]
    for k in fixed_of:
        if k not in found:
            picked.append(k)
    picked += [k for k in ranked if k in seed_keys and k not in fixed_of]
    for k in ranked:
        if k in seed_keys or k in fixed_of:
            continue
        if volumes.get(k, 0) < min_vol:
            continue
        if len(picked) >= max_total:
            break
        picked.append(k)

    log(f"블로그 경쟁 상황 확인 중… ({len(picked)}개)")
    info = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for kw, got in zip(picked, ex.map(inspect_blog, picked)):
            info[kw] = got

    rows = []
    for kw in picked:
        v = volumes.get(kw, 0)
        blog, fresh, sample = info.get(kw, (None, 0, 0))
        verdict = judge(v, blog, fresh, sample, soft, hard)
        ratio = round(blog / v, 2) if (blog is not None and v) else 9999
        tag = fixed_of.get(kw)
        rows.append({
            "키워드": kw,
            "총검색량": v,
            "블로그수": blog if blog is not None else "실패",
            "경쟁률": ratio,
            "등급": verdict["등급"],
            # 고정 키워드는 쓸지 말지를 묻지 않습니다. 어디에 놓을지만 정합니다.
            "역할": "고정" if tag else verdict["역할"],
            "기대노출": verdict["기대노출"],
            "상위권확률": verdict["상위권확률"],
            "최근6개월": f"{fresh}/{sample}" if sample else "",
            "구분": tag or ("입력" if kw in seed_keys
                           else "후보" if origin.get(kw) == "후보" else "연관"),
            "씨앗키워드": origin.get(kw, ""),
        })

    # 고정 키워드를 맨 위로, 그 안에서는 업체가 먼저
    rank = {"업체": 0, "직접": 1}
    rows.sort(key=lambda r: (rank.get(r["구분"], 2), -r["기대노출"], r["경쟁률"]))
    return rows


def recommend(rows):
    """
    블로그 라이터에 그대로 넣을 수 있게 역할별로 추립니다.

    고정 키워드(업체 지정, 직접 지정)가 자리를 먼저 가져갑니다.
    업체가 요구한 키워드는 경쟁이 아무리 세도 글에 들어가야 하니까요.
    대신 그게 혼자서는 상위에 못 가는 키워드면, 승산 있는 발굴 키워드를
    제목에 같이 물려 줍니다. 업체 키워드로는 체면을 세우고
    발굴 키워드로는 실제 유입을 받는 구조입니다.
    """
    fixed = [r for r in rows if r["구분"] in ("업체", "직접")]
    company = [r for r in fixed if r["구분"] == "업체"]
    mine = [r for r in fixed if r["구분"] == "직접"]
    found = [r for r in rows if r["구분"] not in ("업체", "직접")
             and r["역할"] != "버림"]

    def of(*roles):
        return [r for r in found if r["역할"] in roles]

    # 고정 키워드는 아직 자리를 안 잡았습니다. 여기서 used 에 미리 넣으면
    # 아래 배치 단계에서 스스로 막혀 글에서 통째로 빠집니다.
    # 발굴 목록(found)에는 이미 고정 키워드가 없으니 겹칠 걱정도 없습니다.
    used = set()

    # 제목: 업체 키워드가 우선. 없으면 직접 지정, 그것도 없으면 발굴에서.
    title_fixed = (company or mine)[:2]
    used |= {r["키워드"] for r in title_fixed}

    # 고정 키워드만으로 제목이 제 몫을 하려면 두 가지가 다 필요합니다.
    # 상위에 오를 수 있어야 하고, 올라갔을 때 들어올 사람이 있어야 합니다.
    # 신규 브랜드명은 경쟁이 없어 1위는 쉽지만 검색하는 사람이 없고,
    # 큰 키워드는 검색량은 많지만 상위에 못 갑니다. 둘 다 보강이 필요합니다.
    weak = not any(r["상위권확률"] >= 0.20 and r["기대노출"] >= 100
                   for r in title_fixed)
    boost = None
    if weak:
        pool = [r for r in of("제목", "소제목") if r["키워드"] not in used]
        if pool:
            boost = pool[0]
            used.add(boost["키워드"])

    # 소제목: 남은 고정 키워드를 먼저 소화하고 발굴로 채웁니다
    subs = [r for r in fixed if r["키워드"] not in used][:3]
    used |= {r["키워드"] for r in subs}
    subs += [r for r in of("제목", "소제목")
             if r["키워드"] not in used][:max(0, 3 - len(subs))]
    used |= {r["키워드"] for r in subs}

    body = [r for r in of("본문", "소제목", "제목") if r["키워드"] not in used][:3]
    used |= {r["키워드"] for r in body}

    # 아직 남은 황금 키워드는 태그에 묻기 아깝습니다.
    # 경쟁이 약하니 각자 글 한 편을 가질 만합니다.
    nxt = [r for r in found
           if r["등급"] == "황금" and r["키워드"] not in used][:5]

    tags = [r["키워드"] for r in rows
            if r["역할"] != "버림" and r["키워드"] not in used][:15]

    def brief(r, why=""):
        out = {"키워드": r["키워드"], "구분": r["구분"], "검색량": r["총검색량"],
               "블로그수": r["블로그수"], "등급": r["등급"],
               "기대노출": r["기대노출"], "상위권확률": r["상위권확률"],
               "최근6개월": r["최근6개월"]}
        if why:
            out["메모"] = why
        return out

    # 업체 키워드 중 상위노출이 어려운 것을 짚어 둡니다.
    # 업체에 미리 말해 둘 수 있어야 하니까요.
    warn = [f"{r['키워드']} · 경쟁 글 {r['블로그수']:,}개, 상위권 가능성 {r['상위권확률']:.1%}"
            for r in company
            if isinstance(r["블로그수"], int) and r["상위권확률"] < 0.05]

    return {
        "제목": {
            "고정": [brief(r, "업체 지정" if r["구분"] == "업체" else "직접 지정")
                   for r in title_fixed],
            "보강": brief(boost, "고정 키워드만으로는 상위가 어려워 같이 넣습니다") if boost else None,
        },
        "소제목": [brief(r) for r in subs],
        "본문": [brief(r) for r in body],
        "태그": tags,
        "다음글감": [brief(r) for r in nxt],
        "업체키워드_주의": warn,
    }


# ==========================================
# 7. 실행
# ==========================================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("keyword", nargs="*", help="씨앗 키워드")
    ap.add_argument("--file", default="keywords.txt", help="키워드 목록 파일")
    ap.add_argument("--visitors", type=int, default=200, help="내 블로그 하루 방문자수")
    ap.add_argument("--per-seed", type=int, default=40)
    ap.add_argument("--min-vol", type=int, default=100)
    ap.add_argument("--max-total", type=int, default=150)
    ap.add_argument("--required", default="", help="업체 지정 키워드 (쉼표로 구분)")
    ap.add_argument("--candidates", default="", help="글에서 고른 후보 키워드 (쉼표로 구분)")
    ap.add_argument("--sources", default="연관검색어,자동완성")
    ap.add_argument("--out", default="results")
    args = ap.parse_args()

    missing = [n for n, v in [
        ("AD_CUSTOMER_ID", AD_CUSTOMER_ID), ("AD_ACCESS_LICENSE", AD_ACCESS_LICENSE),
        ("AD_SECRET_KEY", AD_SECRET_KEY), ("SEARCH_CLIENT_ID", SEARCH_CLIENT_ID),
        ("SEARCH_CLIENT_SECRET", SEARCH_CLIENT_SECRET)] if not v]
    if missing:
        log("키가 비어 있습니다: " + ", ".join(missing))
        log("저장소 Settings > Secrets and variables > Actions 에 넣어 주세요.")
        sys.exit(1)

    # Run workflow 에서 직접 넣은 값이 있으면 keywords.txt 는 보지 않습니다.
    # 둘을 합치면 파일에 남아 있던 예전 키워드가 따라 들어옵니다.
    typed = "\n".join(args.keyword).strip()
    required = args.required.strip()
    cands = args.candidates.strip()
    if typed or required or cands:
        parts = []
        if required:
            parts.append("[업체]\n" + required)
        if typed:
            parts.append("[씨앗]\n" + typed)
        if cands:
            parts.append("[후보]\n" + cands)
        text = "\n".join(parts)
        source = "Run workflow 입력"
    elif os.path.exists(args.file):
        text = open(args.file, encoding="utf-8").read()
        source = args.file
    else:
        text = ""
        source = "(없음)"
    groups = parse_input(text)
    if not any(groups.values()):
        log("분석할 키워드가 없습니다.")
        sys.exit(1)

    tier, soft, hard = tier_of(args.visitors)
    sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    log(f"키워드 출처: {source}")
    if groups["업체"]:
        log(f"업체 지정 (무조건 들어감): {', '.join(groups['업체'])}")
    if groups["직접"]:
        log(f"직접 지정: {', '.join(groups['직접'])}")
    log(f"씨앗: {', '.join(groups['씨앗']) or '(업체·직접 키워드를 씨앗으로 씁니다)'}")
    if groups["후보"]:
        log(f"후보 (글에서 고름): {', '.join(groups['후보'])}")
    log(f"블로그 체급: {tier} (하루 {args.visitors}명) · 경쟁 글 {soft:,}개까지 해볼 만함, {hard:,}개가 한계")
    log("")

    started = datetime.now(KST)
    rows = run_analysis(groups, sources, args.per_seed, args.min_vol,
                        args.max_total, soft, hard)
    rec = recommend(rows)

    os.makedirs(args.out, exist_ok=True)

    payload = {
        "생성시각": started.strftime("%Y-%m-%d %H:%M:%S KST"),
        "블로그체급": {"이름": tier, "하루방문자": args.visitors,
                   "해볼만한_경쟁글수": soft, "한계_경쟁글수": hard},
        "키워드입력": groups,
        "총개수": len(rows),
        "등급별": dict(Counter(r["등급"] for r in rows)),
        "추천": rec,
        "전체": rows,
        "요청진단": dict(STATUS),
    }
    with open(os.path.join(args.out, "latest.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    cols = ["키워드", "총검색량", "블로그수", "경쟁률", "등급", "역할", "기대노출",
            "상위권확률", "최근6개월", "구분", "씨앗키워드"]
    with open(os.path.join(args.out, "latest.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)

    log("")
    log(f"완료 · {len(rows)}개")
    log("")
    def show(prefix, r):
        b = f"{r['블로그수']:,}" if isinstance(r["블로그수"], int) else r["블로그수"]
        mark = {"업체": " [업체]", "직접": " [직접]"}.get(r["구분"], "")
        log(f"{prefix} {r['키워드']}{mark}  (검색량 {r['검색량']:,} · 경쟁 글 {b})")

    for r in rec["제목"]["고정"]:
        show("제목에 반드시", r)
    if rec["제목"]["보강"]:
        show("제목에 같이  ", rec["제목"]["보강"])
    for r in rec["소제목"]:
        show("소제목       ", r)
    for r in rec["본문"]:
        show("본문에 뿌릴 것", r)
    if rec["업체키워드_주의"]:
        log("")
        log("업체에 미리 말해 둘 것")
        for w in rec["업체키워드_주의"]:
            log(f"  {w} — 글에는 넣지만 이 키워드로 상위 노출은 기대하기 어렵습니다")
    if rec["다음글감"]:
        log("")
        log("다음 글 소재로 아까운 것들")
        for r in rec["다음글감"]:
            show(" ", r)


if __name__ == "__main__":
    main()
