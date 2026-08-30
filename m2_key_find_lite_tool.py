import streamlit as st
import time
import re
import html
import hashlib
import hmac
import base64
import requests
import pandas as pd
from threading import Lock
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

# ==========================================
# 1. 설정
# ==========================================
AD_CUSTOMER_ID = st.secrets["AD_CUSTOMER_ID"]
AD_ACCESS_LICENSE = st.secrets["AD_ACCESS_LICENSE"]
AD_SECRET_KEY = st.secrets["AD_SECRET_KEY"]
SEARCH_CLIENT_ID = st.secrets["SEARCH_CLIENT_ID"]
SEARCH_CLIENT_SECRET = st.secrets["SEARCH_CLIENT_SECRET"]

AD_BASE = "https://api.searchad.naver.com"
AD_URI = "/keywordstool"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

STATUS = Counter()          # 응답 코드 집계 (진단용)
STATUS_LOCK = Lock()


def note(where, code):
    with STATUS_LOCK:
        STATUS[f"{where} {code}"] += 1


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


blog_throttle = Throttle(4)     # 블로그 검색: 초당 4회
web_throttle = Throttle(3)      # 자동완성·연관검색어: 초당 3회


# ==========================================
# 2. 키워드 출처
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


RELATED_PATTERNS = [
    re.compile(r'class="[^"]*(?:lst_related_srch|related_srch)[^"]*"(.*?)</ul>', re.S),
    re.compile(r'class="[^"]*keyword[^"]*"(.*?)</ul>', re.S),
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
# 3. 검색광고 API (검색량 조회 전용)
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


def fetch_volumes(keywords, progress=None, collect_related=False):
    """검색량 조회. collect_related면 광고 연관키워드도 함께 담습니다."""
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
        if progress:
            progress(min(1.0, (i + 5) / max(1, len(uniq))))
    return volumes, related


def get_blog_count(keyword):
    """블로그 발행량. 실패는 0이 아니라 None."""
    headers = {"X-Naver-Client-Id": SEARCH_CLIENT_ID,
               "X-Naver-Client-Secret": SEARCH_CLIENT_SECRET}
    for attempt in range(3):
        blog_throttle.wait()
        try:
            res = requests.get("https://openapi.naver.com/v1/search/blog.json",
                               headers=headers,
                               params={"query": keyword, "display": 1}, timeout=8)
            note("블로그검색", res.status_code)
            if res.status_code == 200:
                return res.json().get("total", 0)
            if res.status_code in (429, 500, 502, 503):
                time.sleep(1.0 * (attempt + 1))
                continue
            return None
        except Exception as e:
            note("블로그검색", type(e).__name__)
            time.sleep(0.5 * (attempt + 1))
    return None


def grade(ratio, vol, blog):
    if blog is None:
        return "조회실패"
    if vol < 100:
        return "검색량 부족"
    if ratio < 1:
        return "황금"
    if ratio < 5:
        return "좋음"
    if ratio < 20:
        return "보통"
    return "포화"


def parse_seeds(text):
    seeds, seen = [], set()
    for s in text.replace(",", "\n").replace("\t", "\n").split("\n"):
        s = " ".join(s.split()).lstrip("-•*0123456789. ").strip()
        if s and s not in seen:
            seen.add(s)
            seeds.append(s)
    return seeds


# ==========================================
# 4. 분석
# ==========================================
def run_analysis(seeds, sources, per_seed, min_vol, max_total):
    STATUS.clear()
    origin, found = {}, {}
    box = st.status("씨앗별 연관 검색어 수집 중…", expanded=True)
    bar = st.progress(0.0)

    for n, seed in enumerate(seeds):
        got = []
        if "연관검색어" in sources:
            rel = get_related_searches(seed)
            got += rel
            box.write(f"{seed} · 연관검색어 {len(rel)}개")
        if "자동완성" in sources:
            ac = get_autocomplete(seed)
            got += ac
            box.write(f"{seed} · 자동완성 {len(ac)}개")

        key = seed.replace(" ", "")
        origin.setdefault(key, seed)
        found.setdefault(key, True)
        for w in got[:per_seed]:
            k = w.replace(" ", "")
            origin.setdefault(k, seed)
            found.setdefault(k, True)
        bar.progress((n + 1) / len(seeds))
    bar.empty()

    # 광고 연관키워드는 선택했을 때만 (넓게 잡히는 대신 양이 많습니다)
    if "광고 연관키워드" in sources:
        _, extra = fetch_volumes(seeds, collect_related=True)
        top = sorted(extra.items(), key=lambda x: -x[1])[:per_seed * len(seeds)]
        for k, _ in top:
            origin.setdefault(k, seeds[0])
            found.setdefault(k, True)
        box.write(f"광고 연관키워드 {len(top)}개 추가")

    targets = list(found)
    box.update(label=f"후보 {len(targets)}개 확보", state="complete")

    st.write("검색량 조회 중…")
    bar2 = st.progress(0.0)
    volumes, _ = fetch_volumes(targets, progress=bar2.progress)
    bar2.empty()

    seed_keys = {s.replace(" ", "") for s in seeds}
    ranked = sorted(targets, key=lambda k: -volumes.get(k, 0))
    picked = [k for k in ranked if k in seed_keys]
    for k in ranked:
        if k in seed_keys:
            continue
        if volumes.get(k, 0) < min_vol:
            continue
        if len(picked) >= max_total:
            break
        picked.append(k)

    st.write(f"블로그 발행량 조회 중… ({len(picked)}개)")
    bar3 = st.progress(0.0)
    counts = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, (kw, cnt) in enumerate(zip(picked, ex.map(get_blog_count, picked))):
            counts[kw] = cnt
            bar3.progress((i + 1) / len(picked))
    bar3.empty()

    rows = []
    for kw in picked:
        v = volumes.get(kw, 0)
        blog = counts.get(kw)
        ratio = round(blog / v, 2) if (blog is not None and v) else None
        rows.append({"키워드": kw, "총검색량": v,
                     "블로그수": blog if blog is not None else "실패",
                     "경쟁률": ratio if ratio is not None else 9999,
                     "등급": grade(ratio if ratio is not None else 9999, v, blog),
                     "구분": "입력" if kw in seed_keys else "연관",
                     "씨앗키워드": origin.get(kw, "")})

    df = pd.DataFrame(rows)
    df["_f"] = (df["등급"] == "조회실패").astype(int)
    df = df.sort_values(["_f", "경쟁률", "총검색량"], ascending=[True, True, False])
    return df.drop(columns="_f").reset_index(drop=True)


# ==========================================
# 5. 화면
# ==========================================
st.set_page_config(page_title="네이버 키워드 분석기", layout="wide")
st.title("네이버 키워드 경쟁도 분석")

mode = st.radio("분석 방식", ["키워드 하나로 넓히기", "여러 키워드 한번에"],
                horizontal=True,
                captions=["키워드 하나의 연관어를 넓게 훑습니다",
                          "포토캡션 툴에서 뽑은 후보를 그대로 붙여넣습니다"])
single = mode.startswith("키워드 하나")

col_in, col_opt = st.columns([3, 1])
with col_in:
    if single:
        text = st.text_input("분석할 키워드", placeholder="예: 수지구청 카페")
    else:
        text = st.text_area("분석할 키워드 목록", height=200,
                            placeholder="수지구청 카페\n수지 조용한 카페\n풍덕천동 디저트")
    sources = st.multiselect(
        "연관어를 어디서 가져올까요",
        ["연관검색어", "자동완성", "광고 연관키워드"],
        default=["연관검색어", "자동완성"],
        help="연관검색어와 자동완성은 실제 검색 화면에 뜨는 말이라 주제에서 잘 벗어나지 않습니다. "
             "광고 연관키워드는 검색광고 API가 상권 단위로 넓게 주기 때문에 엉뚱한 지역이 섞입니다.",
    )

with col_opt:
    per_seed = st.number_input("키워드당 연관어", value=40 if single else 20, step=5, min_value=5)
    min_vol = st.number_input("최소 검색량", value=100, step=50, min_value=0)
    max_total = st.number_input("경쟁도 볼 최대 개수", value=150, step=50, min_value=10)

if st.button("분석 시작", type="primary"):
    seeds = parse_seeds(text)
    if not seeds:
        st.warning("키워드를 입력해 주세요.")
    elif single and len(seeds) > 1:
        st.warning("이 모드는 키워드 하나만 받습니다. 위에서 방식을 바꿔 주세요.")
    elif not sources:
        st.warning("연관어를 가져올 곳을 하나 이상 골라 주세요.")
    else:
        df = run_analysis(seeds, sources, int(per_seed), int(min_vol), int(max_total))
        st.session_state["result"] = df
        st.session_state["label"] = seeds[0]
        st.session_state["diag"] = dict(STATUS)

if "result" in st.session_state:
    df = st.session_state["result"]
    fails = int((df["등급"] == "조회실패").sum())
    st.success(f"분석 완료 · {len(df)}개")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("황금", int((df["등급"] == "황금").sum()))
    c2.metric("좋음", int((df["등급"] == "좋음").sum()))
    c3.metric("보통", int((df["등급"] == "보통").sum()))
    c4.metric("조회실패", fails)

    with st.expander(f"요청 진단 {'· 실패 있음' if fails else ''}", expanded=bool(fails)):
        diag = st.session_state.get("diag", {})
        if diag:
            st.dataframe(pd.DataFrame(sorted(diag.items()), columns=["요청 · 응답코드", "횟수"]),
                         use_container_width=True, hide_index=True)
        st.markdown(
            "- **200** 정상\n"
            "- **429** 짧은 시간에 너무 많이 불렀습니다. 개수를 줄이거나 잠시 뒤 다시 돌리세요.\n"
            "- **401 / 403** 키가 잘못됐거나 권한이 없습니다. secrets.toml을 확인하세요.\n"
            "- **400** 검색어에 API가 처리하지 못하는 문자가 있습니다.\n"
            "- **Timeout / ConnectionError** 네트워크 문제입니다."
        )

    seeds_in = sorted(df["씨앗키워드"].unique())
    pick = st.multiselect("씨앗 키워드로 걸러보기", seeds_in, default=seeds_in)
    only_ok = st.checkbox("조회 실패한 줄 숨기기", value=True)
    view = df[df["씨앗키워드"].isin(pick)] if pick else df
    if only_ok:
        view = view[view["등급"] != "조회실패"]

    st.dataframe(view, use_container_width=True, height=560)
    st.download_button("분석 결과 CSV 다운로드",
                       view.to_csv(index=False).encode("utf-8-sig"),
                       file_name=f"keywords_{st.session_state['label']}_{int(time.time())}.csv",
                       mime="text/csv", type="primary")
    st.caption("이 CSV를 포토캡션 툴 창에 끌어다 놓으면 키워드가 자동으로 채워집니다.")
