"""네이버 항공권 내부(비공식) API 클라이언트.

공식 API가 아니므로 형식이 바뀌거나 차단될 수 있다. 요청은 감시 대상당 최소한으로만 보낸다.
"""
import json
import time
from typing import Dict, List, Optional

from primp import Client

URL = "https://flight-api.naver.com/flight/international/searchFlights"
HEADERS = {
    "Content-Type": "application/json",
    "Accept": "text/event-stream",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Origin": "https://flight.naver.com",
    "Referer": "https://flight.naver.com/",
    # 2026-12 초부터 네이버가 브라우저의 Sec-Fetch-* 헤더가 없는 요청에 HTTP 500(빈 응답)을 돌려준다
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}

# 판매처 코드 → 분류. 네이버 응답에는 이름이 없어 코드 앞 3글자로 "추정"한 값이다. 틀리면 여기서 고치면 된다.
#   direct   : 항공사 직판(공홈)
#   domestic : 국내 OTA
#   overseas : 해외 OTA
PARTNER_PREFIX = {
    # 항공사 직판: 'A' + 항공사 코드 (A7C=제주항공, AZE=이스타, ALJ=진에어, ATW=트리니티(구 티웨이), AYP=에어프레미아, AJL=JAL ...)
    "A7C": "direct", "AZE": "direct", "ALJ": "direct", "ATW": "direct",
    "AYP": "direct", "AJL": "direct", "ABX": "direct", "ARS": "direct",
    "AWE": "direct", "AKE": "direct", "AOZ": "direct",
    # 해외 OTA (추정: EDR=eDreams, SKP=Kiwi(Skypicker), CTR=트립닷컴(Ctrip), BDC=Booking.com, GTG=Gotogate, AGD=Agoda)
    "EDR": "overseas", "SKP": "overseas", "CTR": "overseas", "BDC": "overseas",
    "GTG": "overseas", "AGD": "overseas", "ATK": "overseas",
    # 국내 OTA (추정: MRT=마이리얼트립, HAT=하나투어, MOT=모두투어, ONT=온라인투어, WEB=웹투어, YEL=노랑풍선,
    #               NIT=인터파크(NOL), LTT=롯데관광, JTB=JTB ...)
    "MRT": "domestic", "HAT": "domestic", "MOT": "domestic", "ONT": "domestic",
    "WEB": "domestic", "YEL": "domestic", "NIT": "domestic", "LTT": "domestic",
    "KRT": "domestic", "HDT": "domestic", "HDP": "domestic", "TBK": "domestic",
    "YNJ": "domestic", "WHY": "domestic", "VGT": "domestic", "JTB": "domestic",
    # 확인 안 됨
    "TOV": "unknown",
}


def classify_partner(code: str) -> str:
    return PARTNER_PREFIX.get(code[:3], "unknown")


# 판매처 표시 이름 (추정). 모르는 코드는 코드 그대로 표시된다.
PARTNER_NAME = {
    "A7C": "제주항공 공홈", "AZE": "이스타항공 공홈", "ALJ": "진에어 공홈", "ATW": "트리니티항공 공홈",
    "AYP": "에어프레미아 공홈", "AJL": "JAL 공홈", "ABX": "에어부산 공홈", "ARS": "에어서울 공홈",
    "AWE": "파라타항공 공홈", "AKE": "대한항공 공홈", "AOZ": "아시아나 공홈",
    "EDR": "eDreams", "SKP": "Kiwi.com", "CTR": "트립닷컴", "BDC": "Booking.com", "GTG": "Gotogate",
    "AGD": "아고다", "MRT": "마이리얼트립", "HAT": "하나투어", "MOT": "모두투어", "ONT": "온라인투어",
    "WEB": "웹투어", "YEL": "노랑풍선", "NIT": "인터파크", "LTT": "롯데관광", "JTB": "JTB",
    "WHY": "와이페이모어", "TOV": "투어비스",
}

# 공항 코드 → 도시명 (네이버 응답의 airportsCodeMap이 우선, 없을 때만 사용)
CITY = {"ICN": "인천", "GMP": "김포", "PUS": "부산", "CJU": "제주", "TAE": "대구", "CJJ": "청주",
        "KIX": "오사카", "ITM": "오사카", "NRT": "도쿄", "HND": "도쿄", "FUK": "후쿠오카", "CTS": "삿포로",
        "OKA": "오키나와", "NGO": "나고야"}


def partner_name(code: str) -> str:
    return PARTNER_NAME.get(code[:3], code)


def city_names(resp: Dict) -> Dict[str, str]:
    m = dict(CITY)
    for code, v in ((resp.get("status") or {}).get("airportsCodeMap") or {}).items():
        if v.get("cityName"):
            m[code] = v["cityName"]
    return m


def _body(watch: Dict, card: bool, initial: bool) -> Dict:
    legs = watch["legs"]
    return {
        "adultCount": watch.get("adults", 1), "childCount": 0, "infantCount": 0,
        "device": "pc", "isNonstop": False,
        "itineraries": [{
            "departureLocationCode": l["from"], "departureLocationType": "airport",
            "arrivalLocationCode": l["to"], "arrivalLocationType": "airport",
            "departureDate": l["date"].replace("-", ""),
        } for l in legs],
        "openReturnDays": 0, "seatClass": watch.get("seat_class", "Y"),
        "tripType": watch["trip_type"], "initialRequest": initial,
        "flightFilter": {
            "filter": {
                "airlines": [], "departureAirports": [[] for _ in legs],
                "arrivalAirports": [[] for _ in legs], "departureTime": [], "fareTypes": [],
                "flightDurationSeconds": [], "hasCardBenefit": card, "isIndividual": False,
                "isLowCarbonEmission": False, "isSameAirlines": False,
                "isSameDepArrAirport": False, "isTravelClub": False, "minFare": {},
                "viaCount": [], "selectedItineraries": [],
            },
            "limit": 1000, "skip": 0, "sort": {"adultMinFare": 1},
        },
    }


def _search(client: Client, watch: Dict, card: bool, tries: int = 10) -> Dict:
    body = _body(watch, card, True)
    last: Optional[Dict] = None
    errors = 0
    for _ in range(tries):
        r = client.post(URL, headers=HEADERS, content=json.dumps(body).encode())
        if r.status_code >= 500 and errors < 2:   # 일시적 서버 오류는 잠깐 쉬고 다시 시도
            errors += 1
            time.sleep(5)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"naver HTTP {r.status_code}: {r.text[:200]}")
        for line in r.text.splitlines():
            if line.startswith("data:"):
                try:
                    last = json.loads(line[5:])
                except ValueError:
                    pass
        if last and last.get("status", {}).get("isCompleted"):
            return last
        body["initialRequest"] = False
        time.sleep(2)
    if not last:
        raise RuntimeError("naver: empty response")
    return last  # 미완료라도 마지막 응답 반환 (status.isCompleted=False 로 기록됨)


def fetch(watch: Dict) -> Dict:
    """결제수단 무관(card=False)과 카드 혜택 포함(card=True) 두 번 조회해 원본을 반환."""
    client = Client(impersonate="chrome_131")
    client.get("https://flight.naver.com/")
    return {"plain": _search(client, watch, False), "card": _search(client, watch, True)}


def flatten(resp: Dict) -> List[Dict]:
    """응답을 (여정 조합 × 판매처 × 운임유형) 행 목록으로 편다."""
    st = resp.get("status", {})
    airlines = st.get("airlinesCodeMap", {})
    fare_types = st.get("fareTypesCodeMap", {}) or {}
    legs = {i["itineraryId"]: i for i in resp.get("itineraries", [])}
    rows = []
    for fm in resp.get("fareMappings", []):
        ids = fm["itineraryIds"].split("-")
        if not all(i in legs for i in ids):
            continue
        segs = [legs[i]["segments"] for i in ids]
        flights = [s[0]["marketingCarrier"]["airlineCode"] + s[0]["marketingCarrier"]["flightNumber"].zfill(4) for s in segs]
        for f in fm["fares"]:
            a = f["adult"]
            total = a["totalFare"]
            tax, q = a.get("tax", 0) or 0, a.get("qCharge", 0) or 0
            ftype = f.get("fareType", "")
            rows.append({
                "itin_ids": ids,
                "flights": flights,
                "airline": airlines.get(segs[0][0]["marketingCarrier"]["airlineCode"], ""),
                "dep_times": [s[0]["departure"]["time"] for s in segs],
                "arr_times": [s[-1]["arrival"]["time"] for s in segs],
                "arr_dates": [s[-1]["arrival"]["date"] for s in segs],
                "dep_dates": [s[0]["departure"]["date"] for s in segs],
                "leg_airlines": [airlines.get(s[0]["marketingCarrier"]["airlineCode"], s[0]["marketingCarrier"]["airlineCode"]) for s in segs],
                "stops": [len(s) - 1 for s in segs],
                "partner": f["partnerCode"],
                "partner_type": classify_partner(f["partnerCode"]),
                "fare_type": ftype,
                "fare_type_name": (fare_types.get(ftype) or {}).get("name", ""),
                "is_card": "/" in ftype,
                "total": total, "tax": tax, "qcharge": q, "base": total - tax - q,
            })
    return rows
