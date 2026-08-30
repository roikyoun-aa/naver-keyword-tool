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

AD_BASE = "https://api.searchad.naver.com"
AD_URI = "/keywordstool"


# ==========================================
# 2. 기본 함수
# ==========================================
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


def fetch_related(seed):
    """씨앗 키워드 하나로 연관 키워드를 전부 받아옵니다. {키워드: 월검색량}"""
    try:
        res = requests.get(
            AD_BASE + AD_URI,
            params={"hintKeywords": seed.replace(" ", ""), "showDetail": "1"},
            headers=get_ad_header("GET", AD_URI),
            timeout=15,
        )
        if res.status_code != 200:
            return {}, res.status_code
        out = {}
        for item in res.json().get("keywordList", []):
            out[item["relKeyword"]] = (
                to_int(item.get("monthlyPcQcCnt")) + to_int(item.get("monthlyMobileQcCnt"))
            )
        return out, 200
    except Exception:
        return {}, 0


def fetch_volumes(keywords):
    """연관 목록에 없던 키워드의 검색량만 따로 채웁니다 (5개씩)"""
    result = {}
    uniq = [k for k in dict.fromkeys(keywords) if k]
    for i in range(0, len(uniq), 5):
        chunk = [k.replace(" ", "") for k in uniq[i:i + 5]]
        try:
            res = requests.get(
                AD_BASE + AD_URI,
                params={"hintKeywords": ",".join(chunk), "showDetail": "1"},
                headers=get_ad_header("GET", AD_URI),
                timeout=10,
            )
            if res.status_code == 200:
                for item in res.json().get("keywordList", []):
                    result[item["relKeyword"]] = (
                        to_int(item.get("monthlyPcQcCnt")) + to_int(item.get("monthlyMobileQcCnt"))
                    )
        except Exception:
            pass
        time.sleep(0.12)
    return result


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
# 3. 분석 실행
# ==========================================
def run_analysis(seeds, per_seed, min_vol, use_ac, max_total):
    vol = {}          # 키워드 -> 검색량
    origin = {}       # 키워드 -> 어느 씨앗에서 나왔는지
    seed_keys = set()
    errors = []

    # --- 1) 씨앗마다 연관 키워드 수집 ---
    box = st.status("씨앗 키워드별 연관 검색어를 모으는 중…", expanded=True)
    bar = st.progress(0.0)

    for n, seed in enumerate(seeds):
        rel, code = fetch_related(seed)
        if not rel:
            errors.append(seed)
            box.write(f"❌ {seed} — 연관 검색어를 받지 못했습니다 (코드 {code})")
        else:
            picked = sorted(rel.items(), key=lambda x: -x[1])
            picked = [(k, v) for k, v in picked if v >= min_vol][:per_seed]
            for k, v in picked:
                vol.setdefault(k, v)
                origin.setdefault(k, seed)
            box.write(f"{seed} — 연관 {len(rel)}개 중 {len(picked)}개 채택")

        # 씨앗 자체는 검색량과 상관없이 항상 포함
        key = seed.replace(" ", "")
        seed_keys.add(key)
        origin[key] = seed
        vol.setdefault(key, rel.get(key, 0))

        bar.progress((n + 1) / len(seeds))
        time.sleep(0.25)

    bar.empty()

    # --- 2) 자동완성 추가 (선택) ---
    if use_ac:
        extra = []
        with ThreadPoolExecutor(max_workers=5) as ex:
            for seed, words in zip(seeds, ex.map(get_autocomplete, seeds)):
                for w in words:
                    k = w.replace(" ", "")
                    if k not in vol:
                        extra.append(k)
                        origin.setdefault(k, seed)
        if extra:
            filled = fetch_volumes(extra)
            for k in extra:
                vol[k] = filled.get(k, 0)
            box.write(f"자동완성에서 {len(extra)}개 추가")

    box.update(label=f"후보 {len(vol)}개 확보", state="complete")

    # --- 3) 개수 제한 (씨앗은 항상 남깁니다) ---
    ordered = sorted(vol.items(), key=lambda x: -x[1])
    targets = [k for k, _ in ordered if k in seed_keys]
    for k, _ in ordered:
        if k not in seed_keys and len(targets) < max_total:
            targets.append(k)

    if len(vol) > len(targets):
        st.info(f"후보 {len(vol)}개 중 검색량 상위 {len(targets)}개만 경쟁도를 봅니다.")

    # --- 4) 블로그 발행량 ---
    st.write(f"블로그 발행량 조회 중… ({len(targets)}개)")
    bar2 = st.progress(0.0)
    counts = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        for i, (kw, cnt) in enumerate(zip(targets, ex.map(get_blog_count, targets))):
            counts[kw] = cnt
            bar2.progress((i + 1) / len(targets))
    bar2.empty()

    # --- 5) 표 ---
    rows = []
    for kw in targets:
        v = vol.get(kw, 0)
        blog = counts.get(kw, 0)
        ratio = round(blog / v, 2) if v else 9999
        rows.append({
            "키워드": kw,
            "총검색량": v,
            "블로그수": blog,
            "경쟁률": ratio,
            "등급": grade(ratio, v),
            "구분": "입력" if kw in seed_keys else "연관",
            "씨앗키워드": origin.get(kw, ""),
        })

    if errors:
        st.warning("연관 검색어를 받지 못한 키워드: " + ", ".join(errors)
                   + " · 잠시 후 다시 돌리면 채워집니다.")

    df = pd.DataFrame(rows).sort_values(["경쟁률", "총검색량"], ascending=[True, False])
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
    captions=["키워드 하나의 연관 검색어를 넓게 훑습니다",
              "포토캡션 툴에서 뽑은 후보를 그대로 붙여넣습니다"],
)
single = mode.startswith("키워드 하나")

col_in, col_opt = st.columns([3, 1])

with col_in:
    if single:
        text = st.text_input("분석할 키워드", placeholder="예: 수지구청역")
    else:
        text = st.text_area(
            "분석할 키워드 목록",
            height=220,
            placeholder="수지구청 카페\n수지 조용한 카페\n풍덕천동 디저트\n용인 빈티지 카페\n\n한 줄에 하나씩. 번호나 쉼표가 섞여 있어도 됩니다.",
        )

with col_opt:
    per_seed = st.number_input("키워드당 연관어", value=80 if single else 40,
                               step=10, min_value=5,
                               help="씨앗 하나에서 검색량 상위 몇 개까지 가져올지")
    min_vol = st.number_input("최소 검색량", value=100, step=50, min_value=0)
    max_total = st.number_input("경쟁도 볼 최대 개수", value=400, step=50, min_value=10,
                                help="블로그 발행량 조회는 키워드당 1회라 개수가 곧 시간입니다")
    use_ac = st.checkbox("자동완성도 추가", value=False)

if st.button("분석 시작", type="primary"):
    seeds = parse_seeds(text)
    if not seeds:
        st.warning("키워드를 입력해 주세요.")
    elif single and len(seeds) > 1:
        st.warning("이 모드는 키워드 하나만 받습니다. 여러 개를 보시려면 위에서 방식을 바꿔 주세요.")
    else:
        st.write(f"씨앗 키워드 **{len(seeds)}개** · 예상 후보 최대 {len(seeds) * per_seed:,}개")
        df = run_analysis(seeds, int(per_seed), int(min_vol), use_ac, int(max_total))
        st.session_state["result"] = df
        st.session_state["label"] = seeds[0]

# --- 결과 ---
if "result" in st.session_state:
    df = st.session_state["result"]
    st.success(f"분석 완료 · {len(df)}개")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("황금", int((df["등급"] == "황금").sum()))
    c2.metric("좋음", int((df["등급"] == "좋음").sum()))
    c3.metric("보통", int((df["등급"] == "보통").sum()))
    c4.metric("평균 검색량", f"{int(df['총검색량'].mean()):,}" if len(df) else "0")

    seeds_in = sorted(df["씨앗키워드"].unique())
    pick = st.multiselect("씨앗 키워드로 걸러보기", seeds_in, default=seeds_in)
    view = df[df["씨앗키워드"].isin(pick)] if pick else df

    st.dataframe(view, use_container_width=True, height=560)

    st.download_button(
        "분석 결과 CSV 다운로드",
        view.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"keywords_{st.session_state['label']}_{int(time.time())}.csv",
        mime="text/csv",
        type="primary",
    )
    st.caption("이 CSV를 포토캡션 툴 창에 끌어다 놓으면 키워드가 자동으로 채워집니다.")
