# EV Level 3: unattended collection, analysis and report generation
import os
import math
import time
import requests
import pandas as pd
import numpy as np
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

def display(obj):
    print(obj.to_string() if hasattr(obj, "to_string") else obj)

START_TIME = time.perf_counter()
url = "https://apis.data.go.kr/B552584/EvCharger/getChargerInfo"
ROWS = 5000
key = os.environ.get("EV_API_KEY", "").strip()
if not key:
    raise SystemExit("EV_API_KEY secret missing")

# 지역코드는 제공된 OpenAPI 활용가이드 v1.25 기준.
# 전국 합계에서 누락 지역/미분류 데이터가 감지되면 배포하지 않는다.
REGIONS = ("11", "12", "26", "27", "28", "30", "31", "36", "41",
           "43", "44", "47", "48", "50", "51", "52")
REGION_ATTEMPTS = 3
VERIFY_ROUNDS = 3

def fetch_page(page, region=None, rows=ROWS):
    params = {"serviceKey": key, "pageNo": page,
              "numOfRows": rows, "dataType": "XML"}
    if region is not None:
        params["zcode"] = region
    label = region or "ALL"
    for attempt in range(5):
        try:
            r = requests.get(url, params=params, timeout=120)
            print(f"Region {label}, page {page}, rows={rows}, attempt={attempt+1}: HTTP {r.status_code}", flush=True)
            root = ET.fromstring(r.content)
            code = (root.findtext(".//resultCode") or "").strip()
            if r.status_code == 200 and code in ("00", "0"):
                if root.findtext(".//totalCount") is not None:
                    return root
        except (requests.RequestException, ET.ParseError) as exc:
            # 인증키가 포함될 수 있는 요청 URL이나 예외의 원문은 출력하지 않는다.
            print(f"Region {label}, page {page}: {type(exc).__name__}", flush=True)
        if attempt < 4:
            time.sleep(5 * 2**attempt)
    raise RuntimeError(f"Region {label}, page {page}: retry limit reached") from None

def api_total(root):
    try:
        total = int(root.findtext(".//totalCount"))
    except (TypeError, ValueError):
        raise RuntimeError("Invalid API totalCount") from None
    if total < 0:
        raise RuntimeError("Negative API totalCount")
    return total

def probe(region=None):
    return api_total(fetch_page(1, region, rows=10))

def collect_region(region):
    first = fetch_page(1, region)
    total = api_total(first)
    pages = max(1, math.ceil(total / ROWS))
    records = []
    seen = set()
    for page in range(1, pages + 1):
        root = first if page == 1 else fetch_page(page, region)
        if api_total(root) != total:
            raise RuntimeError("Regional total changed during collection")
        items = root.findall(".//items/item")
        if len(items) != min(ROWS, max(0, total-(page-1)*ROWS)):
            raise RuntimeError("Regional page count mismatch")
        for item in items:
            row = {c.tag: c.text for c in item}
            if (row.get("zcode") or "").strip() != region:
                raise RuntimeError("API regional filter mismatch")
            ident = tuple((row.get(c) or "").strip() for c in ("statId", "chgerId"))
            if not all(ident):
                raise RuntimeError("Missing charger identifier")
            if ident in seen:
                raise RuntimeError("Repeated identifier: unstable pagination")
            seen.add(ident)
            records.append(row)
        print(f"Region {region} [{page}/{pages}] {len(records):,}/{total:,}", flush=True)
        time.sleep(1)
    if len(records) != total:
        raise RuntimeError("Regional total count mismatch")
    return records, total

def collect_region_retry(region):
    for attempt in range(REGION_ATTEMPTS):
        try:
            return collect_region(region)
        except RuntimeError as exc:
            print(f"Region {region}, collection attempt {attempt+1}: {exc}", flush=True)
            if attempt == REGION_ATTEMPTS-1:
                raise
            time.sleep(15 * (attempt+1))

def collect():
    initial_total = probe()
    if initial_total <= 0:
        raise RuntimeError("Empty nationwide API response")
    print(f"Initial nationwide API count: {initial_total:,}", flush=True)

    # 정상적으로 수집된 지역은 메모리에 보관한다.
    collected = {region: collect_region_retry(region) for region in REGIONS}
    for round_no in range(1, VERIFY_ROUNDS+1):
        before = probe()
        current = {region: probe(region) for region in REGIONS}
        after = probe()
        changed = [r for r in REGIONS if collected[r][1] != current[r]]
        print(f"Verification {round_no}: nationwide {before:,} -> {after:,}; "
              f"regional sum {sum(current.values()):,}; changed regions {changed}", flush=True)
        if not changed and before == after == sum(current.values()):
            rows = []
            seen = set()
            for region in REGIONS:
                for row in collected[region][0]:
                    ident = tuple((row.get(c) or "").strip() for c in ("statId", "chgerId"))
                    if ident in seen:
                        raise RuntimeError("Cross-region duplicate identifier")
                    seen.add(ident)
                    rows.append(row)
            if len(rows) != after or len(seen) != after:
                raise RuntimeError("Nationwide unique identifier count mismatch")
            print(f"Nationwide verification passed: {len(rows):,}", flush=True)
            return pd.DataFrame(rows), initial_total, after
        if round_no < VERIFY_ROUNDS:
            # 변경 지역만 다시 수집하고 다음 라운드에서 전국 합계를 재검증한다.
            for region in changed:
                collected[region] = collect_region_retry(region)
            time.sleep(15)
    raise RuntimeError("Regional/nationwide totals could not be reconciled")

try:
    df, total_count, latest_total = collect()
except RuntimeError as exc:
    print(f"Collection failed: {exc}", flush=True)
    raise SystemExit("Collection failed; previous website retained") from None
COLLECTED_AT = datetime.now(ZoneInfo("Asia/Seoul")).isoformat()
COLLECT_TIME = time.perf_counter() - START_TIME
required = {"statId","chgerId","statNm","busiNm","busiId","stat","statUpdDt",
            "output","delYn","kind","kindDetail","chgerType","parkingFree",
            "limitYn","limitDetail","trafficYn"}
if not required.issubset(df.columns):
    raise RuntimeError("Required API fields missing")

# ==========================================
# 03-1. 중복 데이터 자동 검증
# ==========================================

PREPROCESS_START = time.perf_counter()

ID_COLS = ["statId", "chgerId"]

# 원본 데이터 보존
df_raw = df.copy()

# 중복 식별자를 가진 모든 행 추출
df_duplicates = df_raw[
    df_raw.duplicated(
        subset=ID_COLS,
        keep=False
    )
].copy()

df_duplicates = df_duplicates.sort_values(ID_COLS)

# 완전히 동일한 행의 중복 건수
exact_duplicates = df_raw.duplicated().sum()

# 식별자 기준 중복 건수
id_duplicates = df_raw.duplicated(
    subset=ID_COLS
).sum()

# 동일 ID지만 내용이 다른 중복 건수
different_duplicates = id_duplicates - exact_duplicates

print("=" * 50)
print("중복 데이터 품질 검증")
print("=" * 50)

print("원본 데이터:", f"{len(df_raw):,}건")
print("식별자 기준 중복:", f"{id_duplicates:,}건")
print("완전히 동일한 중복:", f"{exact_duplicates:,}건")
print("내용이 다른 중복:", f"{different_duplicates:,}건")
print("중복 관련 전체 행:", f"{len(df_duplicates):,}건")

# 중복 데이터 상세 확인
display(
    df_duplicates[
        [
            "statId",
            "chgerId",
            "statNm",
            "busiNm",
            "stat",
            "statUpdDt",
            "output",
            "delYn"
        ]
    ].head(20)
)

# ==========================================
# 03-2. 중복 데이터 처리 자동화
# ==========================================

# 완전히 동일한 중복 제거
df_clean = df_raw.drop_duplicates().copy()

# 충전 상태 관련 변수
state_cols = [
    "stat", "statUpdDt", "lastTsdt",
    "lastTedt", "nowTsdt"
]

state_cols = [
    c for c in state_cols
    if c in df_clean.columns
]

# 충전 상태 이외의 변수
static_cols = [
    c for c in df_clean.columns
    if c not in state_cols
]

# 내용이 다른 중복 데이터 추출
conflicts = df_clean[
    df_clean.duplicated(
        subset=ID_COLS,
        keep=False
    )
].copy()

remove_indices = []
review_indices = []

for ids, group in conflicts.groupby(ID_COLS):

    # 충전 상태 외 정보의 일치 여부 확인
    static_same = (
        len(group[static_cols].drop_duplicates()) == 1
    )

    # 상태 갱신 일시 변환
    timestamps = pd.to_datetime(
        group["statUpdDt"],
        format="%Y%m%d%H%M%S",
        errors="coerce"
    )

    # 최신 상태를 명확하게 선택할 수 있는지 확인
    valid_latest = (
        timestamps.notna().all()
        and timestamps.eq(timestamps.max()).sum() == 1
    )

    if static_same and valid_latest:

        latest_idx = timestamps.idxmax()

        remove_indices.extend(
            idx for idx in group.index
            if idx != latest_idx
        )

    else:
        review_indices.extend(group.index.tolist())

# 판단이 어려운 중복은 별도 보존
df_duplicate_review = df_clean.loc[
    review_indices
].copy()

# 자동 처리 가능한 중복 제거
df_clean = df_clean.drop(index=remove_indices)

# 검토 대상은 분석용 데이터에서 잠정 제외
df_clean = df_clean.drop(
    index=review_indices
).reset_index(drop=True)

# 최종 중복 검증
remaining_duplicates = df_clean.duplicated(
    subset=ID_COLS
).sum()

print("=" * 50)
print("중복 데이터 처리 결과")
print("=" * 50)

print("원본 데이터:", f"{len(df_raw):,}건")
print("완전 동일 중복 제거:", f"{exact_duplicates:,}건")
print("최신 상태 기준 중복 제거:", len(remove_indices))
print("추가 검토 대상 행:", len(df_duplicate_review))
print("최종 정제 데이터:", f"{len(df_clean):,}건")
print("잔여 중복:", remaining_duplicates)

assert remaining_duplicates == 0, "잔여 중복 확인 필요"

print("중복 처리 검증 통과")

if not df_duplicate_review.empty:
    display(df_duplicate_review)

import numpy as np
# ==========================================
# STEP 04. 파생변수 11개 자동 생성
# ==========================================

DERIVE_START = time.perf_counter()

# 정제 데이터 복사
df_ev = df_clean.copy()

# 01. 충전기 상태 매핑
status_map = {
    "0": "알 수 없음",
    "1": "통신 이상",
    "2": "충전 대기",
    "3": "충전 중",
    "4": "운영 중지",
    "5": "점검 중",
    "6": "예약 중",
    "9": "상태 미확인"
}

df_ev["충전기상태"] = (
    df_ev["stat"].map(status_map)
    .fillna("확인 필요")
)

# 02. 충전기 종류 매핑
charger_map = {
    "01": "DC차데모",
    "02": "AC완속",
    "03": "DC차데모+AC3상",
    "04": "DC콤보",
    "05": "DC차데모+DC콤보",
    "06": "DC차데모+AC3상+DC콤보",
    "07": "AC3상",
    "08": "DC콤보(완속)",
    "09": "NACS",
    "10": "DC콤보+NACS",
    "11": "DC콤보2(버스전용)"
}

charger_code = (
    df_ev["chgerType"]
    .fillna("")
    .astype(str)
    .str.strip()
    .str.zfill(2)
)

df_ev["충전기종류"] = (
    charger_code.map(charger_map)
    .fillna("확인 필요")
)

# 03. 시설 코드 정규화
df_ev["시설코드_정규화"] = df_ev["kind"]

normalize_mask = (
    df_ev["kind"].eq("BO")
    & df_ev["kindDetail"].eq("B001")
)

df_ev.loc[
    normalize_mask, "시설코드_정규화"
] = "B0"

# 04. 시설 유형 재분류
type_map = {
    "A0": "공공·행정 기반형",
    "J0": "공공·행정 기반형",
    "C0": "관광·문화·체험형",
    "D0": "관광·문화·체험형",
    "E0": "상업·생활 밀착형",
    "I0": "상업·생활 밀착형",
    "B0": "이동·차량 관리형",
    "F0": "이동·차량 관리형",
    "G0": "이동·차량 관리형",
    "H0": "주거 기반형"
}

df_ev["EV_Type"] = (
    df_ev["시설코드_정규화"]
    .map(type_map)
    .fillna("확인 필요")
)

# 05. 주차료 구분
df_ev["주차료구분"] = (
    df_ev["parkingFree"]
    .map({"Y": "무료", "N": "유료"})
    .fillna("확인 필요")
)

# 06. 이용 제한 구분
df_ev["이용제한구분"] = (
    df_ev["limitYn"]
    .map({
        "Y": "이용 제한 있음",
        "N": "이용 제한 없음"
    })
    .fillna("확인 필요")
)

# 07. 삭제 구분
df_ev["삭제구분"] = (
    df_ev["delYn"]
    .map({"Y": "삭제", "N": "미삭제"})
    .fillna("확인 필요")
)

# 08. 편의 제공 구분
df_ev["편의제공구분"] = (
    df_ev["trafficYn"]
    .map({
        "Y": "편의 제공",
        "N": "편의 미제공"
    })
    .fillna("확인 필요")
)

# 09. 출력 정보 검증
output_text = (
    df_ev["output"]
    .fillna("")
    .astype(str)
    .str.strip()
)

output_num = pd.to_numeric(
    output_text, errors="coerce"
)

df_ev["출력정보검증"] = np.select(
    [
        output_text.eq(""),
        output_num.isna()
    ],
    [
        "출력 정보 결측",
        "출력 정보 오류"
    ],
    default="정상"
)

# 10. 이용 제한 정보 검증
limit_text = (
    df_ev["limitDetail"]
    .fillna("")
    .astype(str)
    .str.strip()
)

limit_compact = limit_text.str.replace(
    " ", "", regex=False
)

restricted = df_ev["limitYn"].eq("Y")

df_ev["제한정보검증"] = np.select(
    [
        restricted & limit_text.eq(""),
        restricted & limit_text.isin(["-", "."]),
        restricted & limit_compact.isin([
            "없음",
            "제한없음",
            "해당사항없음"
        ])
    ],
    [
        "제한 사유 누락",
        "기호만 입력",
        "정보 불일치 후보"
    ],
    default="검토 조건 미해당"
)

# 11. 충전속도 분류
dc_codes = [
    "01", "03", "04", "05", "06", "10"
]

slow_codes = [
    "02", "07", "08"
]

df_ev["충전속도분류"] = np.select(
    [
        charger_code.eq("11"),
        output_text.eq(""),
        output_num.isna(),
        charger_code.isin(dc_codes)
            & output_num.ge(50),
        charger_code.isin(dc_codes)
            & output_num.lt(50),
        charger_code.isin(slow_codes)
            & output_num.ge(50)
    ],
    [
        "버스 전용",
        "출력 정보 결측",
        "출력 정보 오류",
        "급속 분석 대상",
        "DC 호환 저출력 검토",
        "AC·완속 고출력 검토"
    ],
    default="기타 저출력"
)

# 숫자형 출력 변수: 분석 계산용 보조변수
df_ev["output_num"] = output_num

# 미삭제 데이터 추출
df_active = df_ev[
    df_ev["삭제구분"].eq("미삭제")
].copy()

# 급속 분석 대상 추출
df_fast = df_active[
    df_active["충전속도분류"].eq("급속 분석 대상")
].copy()

# 이용 제한 없는 급속 분석 대상
df_fast_public = df_fast[
    df_fast["이용제한구분"].eq("이용 제한 없음")
].copy()

# 처리 시간 측정
DERIVE_TIME = time.perf_counter() - DERIVE_START

print("=" * 50)
print("파생변수 자동 생성 결과")
print("=" * 50)

print("정제 데이터:", f"{len(df_ev):,}")
print("파생변수 생성: 11개")
print("시설 코드 정규화:", f"{normalize_mask.sum():,}")
print("미삭제 데이터:", f"{len(df_active):,}")
print("급속 분석 대상:", f"{len(df_fast):,}")
print("이용 제한 없는 급속:", f"{len(df_fast_public):,}")
print("파생변수 생성 소요시간:", round(DERIVE_TIME, 2), "초")

print("\n[시설 유형별 분포]")
display(df_active["EV_Type"].value_counts())

print("\n[충전속도별 분포]")
display(df_active["충전속도분류"].value_counts())

print("\n[이용 제한 정보 검증]")
display(df_active["제한정보검증"].value_counts())

print("\n[출력 정보 검증]")
display(df_active["출력정보검증"].value_counts())

print("\n[삭제 여부 확인]")
display(df_ev["삭제구분"].value_counts())



# ==========================================
# STEP 05. 13가지 분석 지표 자동 집계
# ==========================================

ANALYSIS_START = time.perf_counter()

# 분석 결과 저장용 딕셔너리
analysis_results = {}

# 건수 교차표 생성 함수
def count_table(data, rows, cols):

    return pd.crosstab(
        index=[data[c] for c in rows],
        columns=[data[c] for c in cols],
        margins=True,
        margins_name="총합계"
    )

# 행 합계 비율 생성 함수
def row_percentage(table):

    return table.div(
        table["총합계"].replace(0, np.nan),
        axis=0
    ).mul(100).round(2)


# ------------------------------------------
# 01. 시설 유형별 충전기 수 및 평균 출력
# ------------------------------------------

analysis_results["01_시설별_공급현황"] = (
    df_active.groupby("EV_Type")
    .agg(
        충전기수=("statId", "size"),
        평균출력=("output_num", "mean")
    )
    .round(2)
)


# ------------------------------------------
# 02. 시설 유형별 충전속도 분류
# ------------------------------------------

analysis_results["02_충전속도분포"] = count_table(
    df_active,
    ["EV_Type"],
    ["충전속도분류"]
)

analysis_results["02_충전속도비율"] = row_percentage(
    analysis_results["02_충전속도분포"]
)


# ------------------------------------------
# 03. 시설 유형별 이용 제한 현황
# ------------------------------------------

analysis_results["03_이용제한현황"] = count_table(
    df_active,
    ["EV_Type"],
    ["이용제한구분"]
)

analysis_results["03_이용제한비율"] = row_percentage(
    analysis_results["03_이용제한현황"]
)


# ------------------------------------------
# 04. 시설 유형별 주차료 현황
# ------------------------------------------

analysis_results["04_주차료현황"] = count_table(
    df_active,
    ["EV_Type"],
    ["주차료구분"]
)

analysis_results["04_주차료비율"] = row_percentage(
    analysis_results["04_주차료현황"]
)


# ------------------------------------------
# 05. 사업자명별 충전기 수 및 평균 출력
# ------------------------------------------

operator_summary = (
    df_active.groupby("busiNm", dropna=False)
    .agg(
        충전기수=("statId", "size"),
        평균출력=("output_num", "mean")
    )
    .sort_values("충전기수", ascending=False)
    .round(2)
)

analysis_results["05_사업자별_전체현황"] = (
    operator_summary
)

analysis_results["05_사업자별_TOP10"] = (
    operator_summary.head(10)
)


# ------------------------------------------
# 06. 주요 사업자별 충전기 상태
# ------------------------------------------

top10_names = operator_summary.head(10).index

df_top10 = df_active[
    df_active["busiNm"].isin(top10_names)
]

analysis_results["06_사업자별_충전상태"] = count_table(
    df_top10,
    ["busiNm"],
    ["충전기상태"]
)

analysis_results["06_사업자별_상태비율"] = row_percentage(
    analysis_results["06_사업자별_충전상태"]
)


# ------------------------------------------
# 07. 사업자별 출력 정보 결측
# ------------------------------------------

output_quality = df_active.assign(
    출력결측=df_active["출력정보검증"].eq(
        "출력 정보 결측"
    ).astype(int)
)

output_summary = (
    output_quality.groupby("busiNm", dropna=False)
    .agg(
        전체충전기수=("statId", "size"),
        출력결측수=("출력결측", "sum")
    )
)

output_summary["결측률_pct"] = (
    output_summary["출력결측수"]
    / output_summary["전체충전기수"]
    * 100
).round(2)

analysis_results["07_사업자별_출력결측"] = (
    output_summary.sort_values(
        "출력결측수",
        ascending=False
    )
)


# ------------------------------------------
# 08. 사업자별 이용 제한 정보 검증
# ------------------------------------------

analysis_results["08_제한정보_전체검증"] = count_table(
    df_active,
    ["busiNm"],
    ["제한정보검증"]
)

df_restricted = df_active[
    df_active["이용제한구분"].eq("이용 제한 있음")
]

analysis_results["08_제한등록_품질검증"] = count_table(
    df_restricted,
    ["busiNm"],
    ["제한정보검증"]
)

analysis_results["08_제한등록_검토비율"] = row_percentage(
    analysis_results["08_제한등록_품질검증"]
)

df_limit_review = df_active[
    df_active["제한정보검증"].ne("검토 조건 미해당")
].copy()


# ------------------------------------------
# 09. 사업자 코드 및 사업자명 비교
# ------------------------------------------

analysis_results["09_사업자코드_명칭비교"] = (
    df_active.groupby(
        ["busiId", "busiNm"],
        dropna=False
    )
    .size()
    .to_frame("충전기수")
)

analysis_results["09_사업자코드별_규모"] = (
    df_active.groupby("busiId", dropna=False)
    .agg(
        충전기수=("statId", "size"),
        명칭수=("busiNm", "nunique")
    )
    .sort_values("충전기수", ascending=False)
)

analysis_results["09_볼트업_명칭현황"] = (
    df_active[df_active["busiId"].eq("LU")]
    .groupby("busiNm", dropna=False)
    .size()
    .to_frame("충전기수")
    .sort_values("충전기수", ascending=False)
)


# ------------------------------------------
# 10. 이용 제한 없는 급속충전기 현황
# ------------------------------------------

analysis_results["10_급속_주차료현황"] = count_table(
    df_fast_public,
    ["EV_Type"],
    ["주차료구분"]
)

analysis_results["10_급속_접근성및출력"] = (
    df_fast_public.groupby(
        ["EV_Type", "주차료구분"]
    )
    .agg(
        충전기수=("statId", "size"),
        평균출력=("output_num", "mean")
    )
    .round(2)
)


# ------------------------------------------
# 11. 급속충전기 편의 제공 현황
# ------------------------------------------

analysis_results["11_편의제공_건수"] = count_table(
    df_fast,
    ["EV_Type"],
    ["편의제공구분"]
)

analysis_results["11_편의제공_비율"] = row_percentage(
    analysis_results["11_편의제공_건수"]
)


# ------------------------------------------
# 12. 시설 유형 및 편의 제공별 충전 상태
# ------------------------------------------

analysis_results["12_편의별_충전상태"] = count_table(
    df_fast,
    ["EV_Type", "편의제공구분"],
    ["충전기상태"]
)

analysis_results["12_편의별_상태비율"] = row_percentage(
    analysis_results["12_편의별_충전상태"]
)

# 편의 제공 여부 전체 비교
analysis_results["12_전체_편의별상태"] = count_table(
    df_fast,
    ["편의제공구분"],
    ["충전기상태"]
)

analysis_results["12_전체_편의별비율"] = row_percentage(
    analysis_results["12_전체_편의별상태"]
)


# ------------------------------------------
# 13. 급속충전기 세부 시설 유형 분석
# ------------------------------------------

analysis_results["13_세부시설유형"] = (
    df_fast.groupby(
        ["EV_Type", "kindDetail"],
        dropna=False
    )
    .size()
    .to_frame("충전기수")
)


# ------------------------------------------
# 분석 결과 출력
# ------------------------------------------

ANALYSIS_TIME = (
    time.perf_counter() - ANALYSIS_START
)

print("=" * 50)
print("13가지 분석 지표 자동 집계 완료")
print("=" * 50)

for name, table in analysis_results.items():
    print(f"{name}: {table.shape[0]}행")

print("=" * 50)
print("분석 주제: 13가지")
print("생성된 결과표:", len(analysis_results), "개")
print("자동 분석 소요시간:",
      round(ANALYSIS_TIME, 2), "초")

print("\n[시설 유형별 공급 현황]")
display(
    analysis_results["01_시설별_공급현황"]
)

print("\n[볼트업 사업자명 현황]")
display(
    analysis_results["09_볼트업_명칭현황"]
)

print("\n[급속충전기 편의 제공 비율]")
display(
    analysis_results["11_편의제공_비율"]
)

print("\n[편의 제공 여부별 충전 상태]")
display(
    analysis_results["12_편의별_상태비율"]
)

print("\n[편의 제공 여부 전체 비교]")
display(
    analysis_results["12_전체_편의별비율"]
)



# ==========================================
# STEP 06. 분석 결과 자동 검증
# ==========================================

VALIDATION_START = time.perf_counter()

validation_records = []

def validate(name, expected, actual):

    validation_records.append({
        "검증항목": name,
        "기준값": expected,
        "집계값": actual,
        "검증결과": (
            "PASS"
            if expected == actual
            else "FAIL"
        )
    })


# 01. 원본 및 정제 데이터 검증

validate(
    "중복 처리 후 전체 건수",
    len(df_raw) - exact_duplicates
    - len(remove_indices)
    - len(review_indices),
    len(df_ev)
)

validate(
    "정제 후 잔여 중복",
    0,
    df_ev.duplicated(
        subset=["statId", "chgerId"]
    ).sum()
)

validate(
    "삭제 여부 분류 건수",
    len(df_ev),
    df_ev["삭제구분"].value_counts().sum()
)


# 02. 피벗 분석 결과 검증

validate(
    "01 시설별 공급현황",
    len(df_active),
    analysis_results[
        "01_시설별_공급현황"
    ]["충전기수"].sum()
)

validate(
    "02 충전속도 분포",
    len(df_active),
    analysis_results[
        "02_충전속도분포"
    ]["총합계"].iloc[-1]
)

validate(
    "03 이용 제한 현황",
    len(df_active),
    analysis_results[
        "03_이용제한현황"
    ]["총합계"].iloc[-1]
)

validate(
    "04 주차료 현황",
    len(df_active),
    analysis_results[
        "04_주차료현황"
    ]["총합계"].iloc[-1]
)

validate(
    "05 사업자별 전체 현황",
    len(df_active),
    analysis_results[
        "05_사업자별_전체현황"
    ]["충전기수"].sum()
)

validate(
    "06 주요 사업자 충전 상태",
    len(df_top10),
    analysis_results[
        "06_사업자별_충전상태"
    ]["총합계"].iloc[-1]
)

validate(
    "07 출력 정보 결측",
    df_active["출력정보검증"]
    .eq("출력 정보 결측").sum(),
    analysis_results[
        "07_사업자별_출력결측"
    ]["출력결측수"].sum()
)

validate(
    "08 이용 제한 검토 대상",
    len(df_limit_review),
    df_active["제한정보검증"]
    .ne("검토 조건 미해당").sum()
)

validate(
    "08 사업자별 제한 정보 전체 집계",
    len(df_active),
    analysis_results[
        "08_제한정보_전체검증"
    ]["총합계"].iloc[-1]
)

validate(
    "08 이용 제한 등록 데이터 집계",
    len(df_restricted),
    analysis_results[
        "08_제한등록_품질검증"
    ]["총합계"].iloc[-1]
)

validate(
    "09 사업자 코드 및 명칭",
    len(df_active),
    analysis_results[
        "09_사업자코드_명칭비교"
    ]["충전기수"].sum()
)

validate(
    "10 이용 제한 없는 급속",
    len(df_fast_public),
    analysis_results[
        "10_급속_주차료현황"
    ]["총합계"].iloc[-1]
)

validate(
    "11 급속 편의 제공 현황",
    len(df_fast),
    analysis_results[
        "11_편의제공_건수"
    ]["총합계"].iloc[-1]
)

validate(
    "12 편의별 충전 상태",
    len(df_fast),
    analysis_results[
        "12_편의별_충전상태"
    ]["총합계"].iloc[-1]
)

validate(
    "13 급속 세부 시설 유형",
    len(df_fast),
    analysis_results[
        "13_세부시설유형"
    ]["충전기수"].sum()
)


# 검증 결과표 생성

validation_df = pd.DataFrame(
    validation_records
)

passed = validation_df[
    "검증결과"
].eq("PASS").sum()

failed = validation_df[
    "검증결과"
].eq("FAIL").sum()

VALIDATION_TIME = (
    time.perf_counter() - VALIDATION_START
)

print("=" * 50)
print("자동 데이터 검증 결과")
print("=" * 50)

display(validation_df)

print("전체 검증 항목:", len(validation_df))
print("검증 통과:", passed)
print("검증 실패:", failed)
print("검증 소요시간:",
      round(VALIDATION_TIME, 2), "초")

if failed > 0:
    raise RuntimeError(
        "집계 불일치 발생: 결과 생성 중단"
    )

print("전체 집계 검증 통과")



# ==========================================
# STEP 07. Excel 분석 결과 자동 생성
# ==========================================

import os
import openpyxl

from openpyxl.styles import (
    Font,
    PatternFill,
    Alignment
)

EXPORT_START = time.perf_counter()

# 검증 실패 시 파일 생성 방지
assert failed == 0, "검증 실패: 파일 생성 중단"

# 결과물 저장 폴더
RUN_DATE = datetime.now(
    ZoneInfo("Asia/Seoul")
).strftime("%Y%m%d_%H%M%S")

OUTPUT_DIR = "reports"

os.makedirs(OUTPUT_DIR, exist_ok=True)

EXCEL_PATH = os.path.join(
    OUTPUT_DIR,
    "EV_자동분석결과.xlsx"
)

# ------------------------------------------
# 01. 핵심 지표 요약
# ------------------------------------------

summary_df = pd.DataFrame({
    "분석항목": [
        "API 원본 데이터",
        "최종 정제 데이터",
        "완전 동일 중복 제거",
        "최신 상태 기준 중복 제거",
        "추가 검토 대상 행",
        "미삭제 데이터",
        "삭제 등록 데이터",
        "고유 충전소 ID",
        "시설 코드 정규화",
        "시설 유형 확인 필요",
        "급속 분석 대상",
        "이용 제한 없는 급속",
        "출력 정보 결측",
        "이용 제한 정보 검토 대상",
        "분석 주제",
        "자동 생성 결과표",
        "검증 항목",
        "검증 통과",
        "검증 실패"
    ],

    "결과": [
        len(df_raw),
        len(df_ev),
        exact_duplicates,
        len(remove_indices),
        len(df_duplicate_review),
        len(df_active),
        df_ev["삭제구분"].eq("삭제").sum(),
        df_ev["statId"].nunique(),
        normalize_mask.sum(),
        df_active["EV_Type"].eq("확인 필요").sum(),
        len(df_fast),
        len(df_fast_public),
        df_active["출력정보검증"]
            .eq("출력 정보 결측").sum(),
        len(df_limit_review),
        13,
        len(analysis_results),
        len(validation_df),
        passed,
        failed
    ]
})

# ------------------------------------------
# 02. 실행 기록
# ------------------------------------------

run_log = pd.DataFrame({
    "항목": [
        "수집 완료 일시",
        "최초 API 응답 건수",
        "최종 API 응답 건수",
        "수집 중 건수 변화",
        "API 수집 전체 경과시간(초)",
        "파생변수 생성 시간(초)",
        "분석 집계 시간(초)",
        "검증 시간(초)",
        "파생변수·집계·검증 합계(초)",
        "수집 완전성 주의사항"
    ],

    "기록": [
        COLLECTED_AT,
        total_count,
        latest_total,
        latest_total - total_count,
        round(COLLECT_TIME, 2),
        round(DERIVE_TIME, 2),
        round(ANALYSIS_TIME, 2),
        round(VALIDATION_TIME, 2),
        round(
            DERIVE_TIME
            + ANALYSIS_TIME
            + VALIDATION_TIME, 2
        ),
        "페이지별 전체 건수·식별자 검증 통과. "
        "동일 시점 스냅샷의 완전성은 보장하지 않음."
    ]
})

# ------------------------------------------
# 03. Excel 파일 자동 저장
# ------------------------------------------

with pd.ExcelWriter(
    EXCEL_PATH,
    engine="openpyxl"
) as writer:

    summary_df.to_excel(
        writer,
        sheet_name="Summary",
        index=False
    )

    validation_df.to_excel(
        writer,
        sheet_name="Validation",
        index=False
    )

    run_log.to_excel(
        writer,
        sheet_name="Run_Log",
        index=False
    )

    for name, table in analysis_results.items():

        table.to_excel(
            writer,
            sheet_name=name[:31]
        )

    # --------------------------------------
    # 04. Excel 디자인 자동 적용
    # --------------------------------------

    for ws in writer.book.worksheets:

        ws.freeze_panes = "B2"

        ws.sheet_view.showGridLines = False

        # 헤더 디자인
        for cell in ws[1]:

            cell.fill = PatternFill(
                "solid",
                fgColor="245C58"
            )

            cell.font = Font(
                color="FFFFFF",
                bold=True
            )

            cell.alignment = Alignment(
                horizontal="center",
                vertical="center"
            )

        ws.row_dimensions[1].height = 28

        # 행별 배경 및 열 너비
        for row in ws.iter_rows(min_row=2):

            if row[0].row % 2 == 0:

                for cell in row:

                    cell.fill = PatternFill(
                        "solid",
                        fgColor="EDF4F2"
                    )

            for cell in row:

                if cell.value == "PASS":

                    cell.font = Font(
                        color="008060",
                        bold=True
                    )

                elif cell.value == "FAIL":

                    cell.font = Font(
                        color="C00000",
                        bold=True
                    )

                elif isinstance(
                    cell.value, (int, float)
                ):

                    cell.number_format = "#,##0.##"

        for col in ws.columns:

            max_length = max(
                len(str(cell.value or ""))
                for cell in col
            )

            ws.column_dimensions[
                col[0].column_letter
            ].width = min(
                max(max_length * 1.7 + 3, 14),
                85
            )

# ------------------------------------------
# 05. 생성 결과 검증
# ------------------------------------------

wb = openpyxl.load_workbook(
    EXCEL_PATH,
    read_only=True
)

sheet_count = len(wb.sheetnames)

wb.close()

assert sheet_count == len(analysis_results) + 3

EXPORT_TIME = time.perf_counter() - EXPORT_START

print("=" * 50)
print("Excel 분석 결과 자동 생성 완료")
print("=" * 50)

print("저장 위치:", EXCEL_PATH)
print("생성된 시트:", sheet_count, "개")
print(
    "파일 크기:",
    round(
        os.path.getsize(EXCEL_PATH) / 1024, 2
    ),
    "KB"
)

print(
    "Excel 생성 소요시간:",
    round(EXPORT_TIME, 2),
    "초"
)

print("Excel 파일 생성 검증 통과")


# ==========================================
# STEP 08-2. 최신 데이터 대시보드 자동 생성
# ==========================================

import json
import re
from pathlib import Path

DASHBOARD_START = time.perf_counter()

assert failed == 0, "데이터 검증 실패"

# 기존 HTML 템플릿 읽기
html = Path("index.html").read_text(
    encoding="utf-8"
)

# JSON 변환용 함수
def native_value(value):
    if pd.isna(value):
        return None
    if isinstance(value, np.generic):
        return value.item()
    return value

# 충전 상태 배열 순서 유지
states = [
    "상태 미확인",
    "운영 중지",
    "점검 중",
    "충전 대기",
    "충전 중",
    "통신 이상"
]

# 새로운 상태 코드가 등장하면 추가
for state in df_active["충전기상태"].unique():
    if state not in states:
        states.append(state)

def state_counts(data):
    counts = data["충전기상태"].value_counts()
    return [
        int(counts.get(s, 0))
        for s in states
    ]

# ------------------------------------------
# 01. 시설 유형별 데이터 생성
# ------------------------------------------

types = []

for name, group in df_active.groupby("EV_Type"):

    fast = df_fast[
        df_fast["EV_Type"].eq(name)
    ]

    public = df_fast_public[
        df_fast_public["EV_Type"].eq(name)
    ]

    yes = fast[
        fast["편의제공구분"].eq("편의 제공")
    ]

    no = fast[
        fast["편의제공구분"].eq("편의 미제공")
    ]

    assert len(yes) + len(no) == len(fast), \
        "편의 제공 미분류 데이터 확인 필요"

    details = (
        fast.groupby("kindDetail", dropna=False)
        .size()
    )

    types.append({
        "name": name,
        "n": int(len(group)),
        "avg": native_value(
            group["output_num"].mean()
        ),
        "fast": int(len(fast)),
        "unrestricted": int(len(public)),
        "free": int(
            public["주차료구분"].eq("무료").sum()
        ),
        "avgFast": native_value(
            public["output_num"].mean()
        ),
        "yes": state_counts(yes),
        "no": state_counts(no),
        "detail": [
            [str(k), int(v)]
            for k, v in details.items()
        ]
    })

# ------------------------------------------
# 02. 사업자별 데이터 생성
# ------------------------------------------

operators = []

for name in top10_names:

    group = df_active[
        df_active["busiNm"].eq(name)
    ]

    operators.append({
        "name": str(name),
        "n": int(len(group)),
        "s": state_counts(group)
    })

codes = []

for code, group in df_active.groupby(
    "busiId", dropna=False
):

    names = group.groupby(
        "busiNm", dropna=False
    ).size()

    codes.append({
        "code": str(code),
        "n": int(len(group)),
        "names": [
            [str(name), int(n)]
            for name, n in names.items()
        ]
    })

# ------------------------------------------
# 03. 데이터 품질 분석
# ------------------------------------------

issue_names = [
    "기호만 입력",
    "정보 불일치 후보",
    "제한 사유 누락"
]

issues = [
    int(
        df_active["제한정보검증"]
        .eq(name).sum()
    )
    for name in issue_names
]

quality = []

for name, group in df_active.groupby(
    "busiNm", dropna=False
):

    counts = [
        int(
            group["제한정보검증"]
            .eq(issue).sum()
        )
        for issue in issue_names
    ]

    if sum(counts) > 0:

        quality.append({
            "name": str(name),
            "a": counts,
            "n": int(len(group))
        })

# ------------------------------------------
# 04. 검증 결과 연결
# ------------------------------------------

validations = []

for _, row in validation_df.iterrows():

    validations.append({
        "name": str(row["검증항목"]),
        "python": int(row["기준값"]),
        "excel": int(row["집계값"])
    })

# ------------------------------------------
# 05. 대시보드 데이터 통합
# ------------------------------------------

dashboard_data = {
    "source": (
        "수집 완료: "
        + COLLECTED_AT[:19].replace("T", " ")
        + " KST"
    ),

    "raw": int(len(df_ev)),
    "active": int(len(df_active)),
    "deleted": int(
        df_ev["삭제구분"].eq("삭제").sum()
    ),
    "bo": int(normalize_mask.sum()),
    "missing": int(
        df_active["출력정보검증"]
        .eq("출력 정보 결측").sum()
    ),
    "fast": int(len(df_fast)),
    "open": int(len(df_fast_public)),

    "types": types,
    "states": states,
    "operators": operators,
    "codes": codes,
    "quality": quality,
    "issues": issues,
    "validations": validations,

    "restricted": int(len(df_restricted))
}

# ------------------------------------------
# 06. 대시보드 데이터 교차 합계 검증
# ------------------------------------------

assert sum(t["n"] for t in types) == len(df_active)

assert sum(t["fast"] for t in types) == len(df_fast)

assert sum(
    t["unrestricted"] for t in types
) == len(df_fast_public)

assert sum(
    sum(t["yes"]) + sum(t["no"])
    for t in types
) == len(df_fast)

assert sum(
    n for t in types
    for _, n in t["detail"]
) == len(df_fast)

assert sum(c["n"] for c in codes) == len(df_active)

assert sum(issues) == len(df_limit_review)

assert sum(
    sum(q["a"]) for q in quality
) == len(df_limit_review)

assert all(
    sum(o["s"]) == o["n"]
    for o in operators
)

assert len(validations) == len(validation_df)

# ------------------------------------------
# 07. 기존 HTML 데이터 교체
# ------------------------------------------

new_json = json.dumps(
    dashboard_data,
    ensure_ascii=False,
    allow_nan=False
).replace("<", "\\u003c")

html, replaced = re.subn(
    r"const initial=.*?;\s*(?=const labels=)",
    lambda m: "const initial=" + new_json + ";\n",
    html,
    count=1,
    flags=re.DOTALL
)

assert replaced == 1, "템플릿 데이터 교체 실패"



# Current design is reused, only the data and refresh note change.
html, n = re.subn(
    r"<details><summary>갱신 방법 및 자동화 범위</summary>.*?</details>",
    "<details><summary>갱신 방법 및 자동화 범위</summary>"
    "정기 실행 또는 수동 실행에서 API 수집·정제·집계·검증을 통과한 자료만 배포합니다. "
    "실시간 연동은 아니며 실패 시 이전 게시 자료를 유지합니다. "
    "수집 구간 내 상태 관측값으로 동일 시점의 완전성을 보장하지 않습니다.</details>",
    html, count=1, flags=re.DOTALL)
assert n == 1
# The original dashboard computes paid parking by subtraction.
# Stop publication if unknown parking codes would be mislabelled.
assert df_fast_public["주차료구분"].isin(["무료","유료"]).all()
assert len(df_fast) > 0 and len(df_active) > 0
Path(OUTPUT_DIR, "EV_dashboard_data.json").write_text(new_json, encoding="utf-8")
# Separate staging directory: only successful runs are deployed.
Path("site").mkdir(exist_ok=True)
Path("site/index.html").write_text(html, encoding="utf-8")
print("Dashboard generated in site/index.html")
print("Elapsed seconds:", round(time.perf_counter()-START_TIME,2))
