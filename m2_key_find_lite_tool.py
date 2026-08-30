import streamlit as st
import time
import hashlib
import hmac
import base64
import requests
import pandas as pd
from concurrent.futures import ThreadPoolExecutor

# ==========================================
# 1. API 설정
# ==========================================
AD_CUSTOMER_ID = st.secrets["AD_CUSTOMER_ID"]
AD_ACCESS_LICENSE = st.secrets["AD_ACCESS_LICENSE"]
AD_SECRET_KEY = st.secrets["AD_SECRET_KEY"]
SEARCH_CLIENT_ID = st.secrets["SEARCH_CLIENT_ID"]
SEARCH_CLIENT_SECRET = st.secrets["SEARCH_CLIENT_SECRET"]


# ==========================================
# 2. 기능 함수
# ==========================================
def get_autocomplete(keyword):
    url = "https://ac.search.naver.com/nx/ac"
    params = {"q": keyword, "con": 1, "frm": "nv", "ans": 2,
              "r_format": "json", "r_enc": "UTF-8", "st": 100}
    try:
        res = requests.get(url, params=params, timeout=5)
        items = res.json().get("items")
        if items:
            return [i[0] for i in items[0]]
    except Exception:
        pass
    return []


def get_ad_header(method, uri):
    timestamp = str(int(time.time() * 1000))
    message = f"{timestamp}.{method}.{uri}"
    digest = hmac.new(AD_SECRET_KEY.encode(), message.encode(), hashlib.sha256).digest()
    return {
        "Content-Type": "application/json; charset=UTF-8",
        "X-Timestamp": timestamp,
        "X-API-KEY": AD_ACCESS_LICENSE,
        "X-Customer": str(AD_CUSTOMER_ID),
        "X-Signature": base64.b64encode(digest).decode(),
    }


def to_int(v):
    if isinstance(v, str) and "<" in v:
        return 5
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def fetch_volumes(keywords, progress=None):
    BASE, URI = "https://api.searchad.naver.com", "/keywordstool"
    result, failed = {}, 0
    uniq = list({k.replace(" ", "") for k in keywords if k})

    for i in range(0, len(uniq), 5):
        chunk = uniq[i:i + 5]
        try:
            res = requests.get(
                BASE + URI,
                params={"hintKeywords": ",".join(chunk), "showDetail": "1"},
                headers=get_ad_header("GET", URI),
                timeout=10,
            )
            if res.status_code == 200:
                for item in res.json().get("keywordList", []):
                    result[item["relKeyword"]] = (
                        to_int(item.get("monthlyPcQcCnt")) + to_int(item.get("monthlyMobileQcCnt"))
                    )
            else:
                failed += 1
        except Exception:
            failed += 1
        time.sleep(0.12)
        if progress:
            progress(min(1.0, (i + 5) / max(1, len(uniq))))
    return result, failed


def get_blog_count(keyword):
    url = "https://openapi.naver.com/v1/search/blog.json"
    headers = {"X-Naver-Client-Id": SEARCH_CLIENT_ID,
               "X-Naver-Client-Secret": SEARCH_CLIENT_SECRET}
    try:
        res = requests.get(url, headers=headers,
                           params={"query": keyword, "display": 1}, timeout=5)
        return res.json().get("total", 0)
    except Exception:
        return 0


def grade(ratio, vol):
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
    """줄바꿈, 쉼표, 목록 기호가 섞여 있어도 키워드만 뽑아냅니다"""
    raw = text.replace(",", "\n").replace("\t", "\n").split("\n")
    seeds, seen = [], set()
    for s in raw:
        s = " ".join(s.split())
        s = s.lstrip("-•*0123456789. ").strip()
        if s and s not in seen:
            seen.add(s)
            seeds.append(s)
    return seeds


# ==========================================
# 3. 분석 실행 (두 모드가 함께 씁니다)
# ==========================================
def run_analysis(seeds, use_ac, min_vol, max_kw, pin_first=False):
    origin = {s: s for s in seeds}

    if use_ac:
        box = st.status("자동완성 키워드를 모으는 중…", expanded=False)
        with ThreadPoolExecutor(max_workers=5) as ex:
            for s, extra in zip(seeds, ex.map(get_autocomplete, seeds)):
                for k in extra:
                    origin.setdefault(k, s)
                box.write(f"{s} → {len(extra)}개")
        box.update(label=f"자동완성 포함 후보 {len(origin)}개", state="complete")

    targets = list(origin)[:int(max_kw)]
    if len(origin) > max_kw:
        st.info(f"후보 {len(origin)}개 중 앞에서 {max_kw}개만 분석합니다.")

    st.write("검색량을 가져오는 중…")
    bar = st.progress(0.0)
    volumes, failed = fetch_volumes(targets, progress=bar.progress)
    bar.empty()
    if failed:
        st.warning(f"검색량 조회 {failed}건이 실패했습니다. 잠시 후 다시 돌리면 채워집니다.")

    st.write("블로그 발행량을 가져오는 중…")
    bar2 = st.progress(0.0)
    counts = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        for i, (kw, cnt) in enumerate(zip(targets, ex.map(get_blog_count, targets))):
            counts[kw] = cnt
            bar2.progress((i + 1) / len(targets))
    bar2.empty()

    rows = []
    for kw in targets:
        vol = volumes.get(kw.replace(" ", ""), 0)
        blog = counts.get(kw, 0)
        ratio = round(blog / vol, 2) if vol else 9999
        rows.append({
            "키워드": kw,
            "총검색량": vol,
            "블로그수": blog,
            "경쟁률": ratio,
            "등급": grade(ratio, vol),
            "구분": "입력" if kw in seeds else "자동완성",
            "씨앗키워드": origin.get(kw, ""),
        })

    df = pd.DataFrame(rows)
    df = df[(df["총검색량"] >= min_vol) | (df["구분"] == "입력")]
    df = df.sort_values(["경쟁률", "총검색량"], ascending=[True, False])

    if pin_first and seeds:           # 단일 모드: 입력한 키워드를 맨 위로
        head = df[df["키워드"] == seeds[0]]
        tail = df[df["키워드"] != seeds[0]]
        df = pd.concat([head, tail])

    return df.reset_index(drop=True)


# ==========================================
# 4. 화면
# ==========================================
st.set_page_config(page_title="네이버 키워드 분석기", layout="wide")
st.title("네이버 키워드 경쟁도 분석")

mode = st.radio(
    "분석 방식",
    ["키워드 하나로 넓히기", "여러 키워드 한번에"],
    horizontal=True,
    captions=["키워드 하나를 넣고 자동완성으로 관련어까지 살펴봅니다",
              "포토캡션 툴에서 뽑은 후보 목록을 그대로 붙여넣습니다"],
)

col_in, col_opt = st.columns([3, 1])
single = mode.startswith("키워드 하나")

with col_in:
    if single:
        text = st.text_input("분석할 키워드", placeholder="예: 수지구청 카페")
    else:
        text = st.text_area(
            "분석할 키워드 목록",
            height=220,
            placeholder="수지구청 카페\n수지 조용한 카페\n풍덕천동 디저트\n용인 빈티지 카페\n\n한 줄에 하나씩. 쉼표나 번호가 섞여 있어도 됩니다.",
        )

with col_opt:
    use_ac = st.checkbox("자동완성으로 넓히기", value=single,
                         help="키워드마다 네이버 자동완성어를 함께 가져옵니다")
    min_vol = st.number_input("최소 검색량", value=100, step=50, min_value=0)
    max_kw = st.number_input("최대 분석 개수", value=300, step=50, min_value=10)

if st.button("분석 시작", type="primary"):
    seeds = parse_seeds(text)
    if not seeds:
        st.warning("키워드를 입력해 주세요.")
    elif single and len(seeds) > 1:
        st.warning("이 모드는 키워드 하나만 받습니다. 여러 개를 보시려면 위에서 방식을 바꿔 주세요.")
    else:
        if not single:
            st.write(f"입력한 키워드 **{len(seeds)}개**")
        with st.spinner("분석 중…"):
            df = run_analysis(seeds, use_ac, min_vol, max_kw, pin_first=single)
        st.session_state["result"] = df
        st.session_state["label"] = seeds[0]

# --- 결과 (다운로드를 눌러도 사라지지 않도록 따로 그립니다) ---
if "result" in st.session_state:
    df = st.session_state["result"]
    st.success(f"분석 완료 · {len(df)}개")

    c1, c2, c3 = st.columns(3)
    c1.metric("황금 키워드", int((df["등급"] == "황금").sum()))
    c2.metric("좋음", int((df["등급"] == "좋음").sum()))
    c3.metric("평균 검색량", f"{int(df['총검색량'].mean()):,}" if len(df) else "0")

    st.dataframe(df, use_container_width=True, height=520)

    st.download_button(
        "분석 결과 CSV 다운로드",
        df.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"keywords_{st.session_state['label']}_{int(time.time())}.csv",
        mime="text/csv",
        type="primary",
    )
    st.caption("이 CSV를 포토캡션 툴 창에 끌어다 놓으면 키워드가 자동으로 채워집니다.")
