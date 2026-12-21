1
2
3
4
5
6
7
8
9
10
11
12
13
14
15
16
17
18
19
20
21
22
23
24
25
26
27
28
29
30
31
32
33
34
35
36
37
38
39
40
41
42
43
44
45
46
47
48
49
50
51
52
53
54
55
56
57
58
59
60
61
62
63
64
65
66
67
68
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
