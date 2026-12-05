"""감시 대상별 가격 수집 → 스냅샷 저장 → 최저가 기록 → Discord 요약 전송.

실행: python -m sniper.check_price          (매 실행마다 Discord 요약 1건)
      python -m sniper.check_price --test   (요약 제목에 [테스트] 표시)
"""
import csv
import gzip
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import naver, notify

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "routes.json"
SNAP_DIR = ROOT / "data" / "snapshots"
HIST_DIR = ROOT / "data" / "history"
KEEP_SNAPSHOT_DAYS = 14
TOP_N = 3
MEDALS = ["🥇", "🥈", "🥉"]
KST = timezone(timedelta(hours=9))
WEEKDAY = "월화수목금토일"

COLOR_FOUND = 0xE5484D   # 최저가 발견
COLOR_NORMAL = 0x3B82F6  # 변동 없음
COLOR_FAIL = 0xF59E0B    # 조회 실패

COLUMNS = [
    "ts_utc", "scope", "source", "completed",
    "basis_min", "basis_partner", "basis_partner_type", "basis_flights", "basis_base",
    "basis_airline", "basis_times",
    "overall_min", "overall_partner", "overall_partner_type", "overall_flights",
    "card_min", "card_partner", "card_name", "card_flights",
    # 최종가: 일반 결제가와 보유 카드(my_cards) 할인가 중 낮은 것. 순위·알림 기준
    "final_min", "final_method", "final_partner", "final_flights",
    # 감시 조건(인원·날짜·시간대) 서명. 조건이 바뀌면 이전 기록과 비교하지 않는다
    "cond",
]
PRICE_KEY = "final_min"


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """로컬 테스트용 .env (KEY=VALUE 줄) 로드. 이미 설정된 환경변수는 덮어쓰지 않는다."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


NAVER_TIME_BUCKETS = [("0000", "0600"), ("0600", "0900"), ("0900", "1200"), ("1200", "1500"),
                      ("1500", "1800"), ("1800", "2100"), ("2100", "2400")]


def naver_time_buckets(win: List[str]) -> str:
    """출발 시각 범위 → 네이버 시간 필터 값. 네이버는 3시간 단위 구간만 지원하므로 범위와 겹치는 구간을 모두 고른다.
    예: ["0800","1100"] → "06:00-09:00,09:00-12:00" """
    a, b = win
    # 구간 [s, e)가 범위 [a, b]와 겹치는지. 범위 끝이 구간 시작과 정확히 같으면(예: 12:00) 그 구간은 제외
    picked = [f"{s[:2]}:{s[2:]}-{e[:2]}:{e[2:]}" for s, e in NAVER_TIME_BUCKETS if s < b and e > a]
    return ",".join(picked)


def naver_link(watch: Dict, itin_ids: Optional[List[str]] = None) -> str:
    """네이버 항공권 링크. 감시 조건의 출발 시간 필터(depTime0, depTime1 …)를 적용한다.
    itin_ids를 주면 그 항공편 조합의 판매사 선택 화면으로 바로 연다.

    selectedFlight 형식('1:여정ID:A01:HK:항공사,2:…')과 depTime 키는 네이버 웹 스크립트에서 확인한
    비공식 형식이라 바뀔 수 있다.
    """
    from urllib.parse import urlencode
    legs = "/".join(f"{l['from']}-{l['to']}-{l['date'].replace('-', '')}" for l in watch["legs"])
    q = {"adult": watch.get("adults", 1), "fareType": watch.get("seat_class", "Y"), "isDirect": "false"}
    for i, win in enumerate((watch.get("flight_filter") or {}).get("dep_windows") or []):
        if win:
            q[f"depTime{i}"] = naver_time_buckets(win)
    if itin_ids and all(itin_ids):
        # 여정 ID 형식: YYYYMMDD + 출발공항3 + 도착공항3 + 항공사2 + 편명 → 항공사 코드는 14~15번째 글자
        q["selectType"] = "concurrent"
        q["selectedFlight"] = ",".join(f"{n}:{iid}:A01:HK:{iid[14:16]}" for n, iid in enumerate(itin_ids, 1))
    return f"https://flight.naver.com/flights/international/{legs}?{urlencode(q)}"


TRIP_CITY = {"ICN": "sel", "GMP": "sel", "PUS": "pus", "CJU": "cju", "TAE": "tae", "CJJ": "cjj",
             "KIX": "osa", "ITM": "osa", "NRT": "tyo", "HND": "tyo", "FUK": "fuk", "CTS": "spk", "OKA": "oka",
             "NGO": "ngo"}


def trip_link(watch: Dict) -> str:
    """같은 조건(인원, 날짜)으로 여는 트립닷컴 검색 링크. 시간 필터는 링크로 지정할 수 없다."""
    legs = watch["legs"]
    a, b = legs[0]["from"], legs[0]["to"]
    rt = watch["trip_type"] == "RT" and len(legs) >= 2
    url = (f"https://kr.trip.com/flights/showfarefirst?dcity={TRIP_CITY.get(a, a.lower())}"
           f"&acity={TRIP_CITY.get(b, b.lower())}&dairport={a.lower()}&aairport={b.lower()}"
           f"&ddate={legs[0]['date']}" + (f"&rdate={legs[1]['date']}" if rt else "") +
           f"&triptype={'rt' if rt else 'ow'}&class=y&quantity={watch.get('adults', 1)}&locale=ko-KR&curr=KRW")
    return url


def skyscanner_link(watch: Dict) -> str:
    """같은 조건(인원, 출발 시각 범위)으로 여는 스카이스캐너 검색 링크.

    departure-times는 구간별 '시작분-끝분'(자정 기준 분)을 쉼표로 연결한 형식이다.
    """
    legs = watch["legs"]
    path = f"{legs[0]['from'].lower()}/{legs[0]['to'].lower()}/" + "/".join(
        l["date"].replace("-", "")[2:] for l in legs[:2 if watch["trip_type"] == "RT" else 1])
    cabin = {"Y": "economy", "W": "premiumeconomy", "C": "business", "F": "first"}.get(watch.get("seat_class", "Y"), "economy")
    url = (f"https://www.skyscanner.co.kr/transport/flights/{path}/"
           f"?adultsv2={watch.get('adults', 1)}&cabinclass={cabin}&rtn={1 if watch['trip_type'] == 'RT' else 0}")
    wins = (watch.get("flight_filter") or {}).get("dep_windows") or []
    if wins and all(wins):
        mins = lambda t: int(t[:2]) * 60 + int(t[2:])
        url += "&departure-times=" + ",".join(f"{mins(a)}-{mins(b)}" for a, b in wins)
    return url


# ---------- 필터와 최저가 계산 ----------

def _match(row: Dict, flt: Optional[Dict]) -> bool:
    if not flt:
        return True
    if flt.get("flights") and row["flights"] != flt["flights"]:
        return False
    if flt.get("dep_times") and row["dep_times"] != flt["dep_times"]:
        return False
    if flt.get("airline") and flt["airline"] not in row["airline"]:
        return False
    # 구간별 출발 시각 범위 (HHMM, 양끝 포함). 예: [["0800","1100"], ["1300","1600"]]
    for win, t in zip(flt.get("dep_windows") or [], row["dep_times"]):
        if win and not (win[0] <= t <= win[1]):
            return False
    return True


def _best(rows: List[Dict]) -> Optional[Dict]:
    return min(rows, key=lambda r: r["total"]) if rows else None


MY_CARDS: List[str] = []   # routes.json의 my_cards. 비어 있으면 모든 카드 할인을 본다.


def my_card(row: Dict) -> bool:
    """보유 카드로 받을 수 있는 할인인지. 카드 이름에 my_cards 항목이 포함되면 해당."""
    if not row["is_card"]:
        return False
    name = row["fare_type_name"].split("/", 1)[-1]
    return not MY_CARDS or any(c in name for c in MY_CARDS)


RANK_EXTRA: List[str] = []   # routes.json의 rank_extra_partners. 순위에 추가로 넣을 판매처 코드 앞 3글자 (예: CTR=트립닷컴)


def ranked(row: Dict) -> bool:
    """순위·알림 대상 판매처인지: 항공사 공홈, 국내 OTA, 그리고 rank_extra_partners에 넣은 판매처."""
    return row["partner_type"] in ("direct", "domestic") or row["partner"][:3] in RANK_EXTRA


def summarize(plain: List[Dict], card: List[Dict]) -> Dict:
    """(1) 직판+국내 OTA 최저(알림 기준) (2) 해외 포함 전체 최저 (3) 카드 할인 최저."""
    no_card = [r for r in plain if not r["is_card"]]
    best = {
        "basis": _best([r for r in no_card if ranked(r)]),
        "trip": _best([r for r in no_card if r["partner"].startswith("CTR")]),
        "overall": _best(no_card),
        "card": _best([r for r in card if my_card(r)]),
    }
    # 항공편 조합별 최저가(공홈·국내 OTA, 카드 조건 없음) → 싼 순서 상위 N건
    per_combo: Dict[tuple, Dict] = {}
    for r in no_card:
        if not ranked(r):
            continue
        k = tuple(r["flights"])
        if k not in per_combo or r["total"] < per_combo[k]["total"]:
            per_combo[k] = r
    # 항공편 조합별 카드 할인 최저: 모든 카드 중 최저 / 보유 카드(my_cards) 중 최저
    card_any: Dict[tuple, Dict] = {}
    card_mine: Dict[tuple, Dict] = {}
    for r in card:
        if not r["is_card"]:
            continue
        k = tuple(r["flights"])
        if k not in card_any or r["total"] < card_any[k]["total"]:
            card_any[k] = r
        if my_card(r) and ranked(r) and (k not in card_mine or r["total"] < card_mine[k]["total"]):
            card_mine[k] = r
    # 항공편 조합별 최종가 = min(일반 결제가, 보유 카드 할인가) → 싼 순서 상위 N건
    entries = []
    for k in set(per_combo) | set(card_mine):
        g, c = per_combo.get(k), card_mine.get(k)
        via = c if c and (not g or c["total"] < g["total"]) else g
        entries.append({"final": via["total"], "via": via, "general": g, "mine": c, "any": card_any.get(k),
                        "method": card_label(via["fare_type_name"]) if via["is_card"] else "일반 결제"})
    entries.sort(key=lambda e: e["final"])
    out = {"_rows": best, "_top": entries[:TOP_N], "_card_any": card_any, "_card_mine": card_mine}
    t = entries[0] if entries else None
    out["final_min"] = t["final"] if t else ""
    out["final_method"] = t["method"] if t else ""
    out["final_partner"] = t["via"]["partner"] if t else ""
    out["final_flights"] = "-".join(t["via"]["flights"]) if t else ""
    for key in ("basis", "overall"):
        r = best[key]
        out[f"{key}_min"] = r["total"] if r else ""
        out[f"{key}_partner"] = r["partner"] if r else ""
        out[f"{key}_partner_type"] = r["partner_type"] if r else ""
        out[f"{key}_flights"] = "-".join(r["flights"]) if r else ""
    b, c = best["basis"], best["card"]
    out["basis_base"] = b["base"] if b else ""
    out["basis_airline"] = b["airline"] if b else ""
    out["basis_times"] = "/".join(b["dep_times"]) if b else ""
    out["card_min"] = c["total"] if c else ""
    out["card_partner"] = c["partner"] if c else ""
    out["card_name"] = c["fare_type_name"] if c else ""
    out["card_flights"] = "-".join(c["flights"]) if c else ""
    return out


# ---------- 기록 ----------

def read_history(path: Path) -> List[Dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def append_history(path: Path, rows: List[Dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():  # 열이 추가된 경우 기존 파일을 새 헤더로 다시 쓴다
        with path.open(encoding="utf-8", newline="") as f:
            header = next(csv.reader(f), [])
        if header != COLUMNS:
            old = read_history(path)
            with path.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
                w.writeheader()
                w.writerows(old)
    new = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def cond_sig(watch: Dict, flt: Optional[Dict]) -> str:
    """가격 비교의 기준이 되는 조건의 짧은 서명."""
    import hashlib
    key = {"legs": watch["legs"], "adults": watch.get("adults", 1), "seat": watch.get("seat_class", "Y"),
           "filter": flt,
           "cards": sorted(MY_CARDS), "extra": sorted(RANK_EXTRA)}
    return hashlib.sha1(json.dumps(key, sort_keys=True).encode()).hexdigest()[:8]


def past_prices(history: List[Dict], scope: str, cond: str = "") -> List[Dict]:
    """같은 scope의 네이버 기록 중 최종가가 있는 것.
    최종가 도입 전 기록(일반가만 있음)과 Google Flights 백업 기록(기준이 다름)은 비교하지 않는다."""
    return [h for h in history if h["scope"] == scope and h.get(PRICE_KEY) and h.get("source") == "naver"
            and (not cond or h.get("cond") == cond)]


def last_ok_age_min(history: List[Dict]) -> Optional[float]:
    """마지막으로 네이버 조회에 성공한 뒤 지난 분. 기록이 없으면 None."""
    ok = [h for h in history if h.get("source") == "naver"]
    if not ok:
        return None
    return (datetime.now(timezone.utc) - datetime.fromisoformat(ok[-1]["ts_utc"])).total_seconds() / 60


def evaluate(watch: Dict, row: Dict, history: List[Dict]) -> List[str]:
    """같은 scope의 과거 기록과 비교해 알림 사유 목록을 돌려준다."""
    rules = watch.get("alert", {})
    cur = row[PRICE_KEY]
    if cur == "":
        return []
    past = past_prices(history, row["scope"], row.get("cond", ""))
    reasons = []
    if past:
        prev = int(past[-1][PRICE_KEY])
        if rules.get("drop_pct") and prev and (prev - cur) / prev * 100 >= rules["drop_pct"]:
            reasons.append(f"직전 대비 {round((prev - cur) / prev * 100, 1)}% 하락")
        tgt = rules.get("target_price")
        if tgt and cur <= tgt < prev:
            reasons.append(f"목표가 ₩{tgt:,} 이하 진입")
        days = rules.get("new_low_days")
        if days:
            since = datetime.now(timezone.utc) - timedelta(days=days)
            window = [int(h[PRICE_KEY]) for h in past if datetime.fromisoformat(h["ts_utc"]) >= since]
            if window and cur < min(window):
                reasons.append(f"최근 {days}일 최저가 갱신 (이전 ₩{min(window):,})")
    elif rules.get("target_price") and cur <= rules["target_price"]:
        reasons.append(f"목표가 ₩{rules['target_price']:,} 이하 (첫 기록)")
    return reasons


def change_text(cur, history: List[Dict], scope: str, cond: str = "") -> str:
    past = past_prices(history, scope, cond)
    if cur == "" or not past:
        return "첫 기록"
    prev = int(past[-1][PRICE_KEY])
    if not prev or prev == cur:
        return "변동 없음"
    arrow = "🔻" if cur < prev else "🔺"
    return f"{arrow} {(cur - prev) / prev * 100:+.1f}%\n직전 ₩{prev:,}"


def save_snapshot(watch_id: str, ts: str, payload: Dict) -> Path:
    d = SNAP_DIR / watch_id
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{ts.replace(':', '').replace('+0000', 'Z')}.json.gz"
    with gzip.open(p, "wt", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    return p


def prune_snapshots() -> None:
    cutoff = time.time() - KEEP_SNAPSHOT_DAYS * 86400
    for p in SNAP_DIR.glob("*/*.json.gz"):
        if p.stat().st_mtime < cutoff:
            p.unlink()


# ---------- 표시용 포맷 ----------

def won(v) -> str:
    return f"₩{v:,}" if isinstance(v, int) else "-"


def hhmm(t: str) -> str:
    return f"{t[:2]}:{t[2:]}" if t and len(t) == 4 else (t or "-")


def md(d: str) -> str:
    """'2026-12-29' 또는 '20261229' → '12/29(화)'"""
    d = d.replace("-", "")
    x = date(int(d[:4]), int(d[4:6]), int(d[6:8]))
    return f"{x.month}/{x.day}({WEEKDAY[x.weekday()]})"


def card_price(row: Dict) -> str:
    """'신한카드 **₩481,500** · 와이페이모어' (1인 가격만)"""
    return f"{card_label(row['fare_type_name'])} **{won(row['total'])}** · {naver.partner_name(row['partner'])}"


def card_label(name: str) -> str:
    return name.split("/", 1)[1] if "/" in name else name


LEG_TAGS = ["출국", "귀국"]


def leg_tag(i: int, n: int) -> str:
    return LEG_TAGS[i] if n == 2 and i < 2 else ("출발" if n == 1 else f"{i + 1}구간")


def plus1(row: Dict, i: int) -> str:
    return "(+1)" if row.get("arr_dates") and row["arr_dates"][i] != row["dep_dates"][i] else ""


def itin_line(row: Dict) -> str:
    """`출국` 제주항공 08:05→10:00 · `귀국` 에어서울 16:00→18:00"""
    n = len(row["flights"])
    return " · ".join(
        f"`{leg_tag(i, n)}` {row['leg_airlines'][i]} {hhmm(row['dep_times'][i])}→{hhmm(row['arr_times'][i])}{plus1(row, i)}"
        for i in range(n))


def times_line(row: Dict) -> str:
    """`출국` 08:30 · `귀국` 14:00 (간략형)"""
    n = len(row["flights"])
    return " · ".join(f"`{leg_tag(i, n)}` {hhmm(row['dep_times'][i])}" for i in range(n))


def watch_title(watch: Dict, cities: Dict[str, str]) -> str:
    l0 = watch["legs"][0]
    a, b = cities.get(l0["from"], l0["from"]), cities.get(l0["to"], l0["to"])
    arrow, kind = ("⇄", "왕복") if watch["trip_type"] == "RT" else ("→", "편도")
    return f"{a} {arrow} {b} · {watch.get('adults', 1)}인 {kind}"


def watch_condition(watch: Dict) -> str:
    wins = (watch.get("flight_filter") or {}).get("dep_windows") or []
    n = len(watch["legs"])
    out = []
    for i, leg in enumerate(watch["legs"]):
        w = wins[i] if i < len(wins) and wins[i] else None
        span = f"{hhmm(w[0])}~{hhmm(w[1])} 출발" if w else "시간 무관"
        out.append(f"`{leg_tag(i, n)}` {md(leg['date'])} · {span}")
    return "\n".join(out)


def condition_scopes(res: Dict) -> List[Dict]:
    """알림·표시 대상 조건들. 조건이 없으면 노선 전체 하나."""
    cs = [sc for sc in res["scopes"] if sc["scope"] != "route"]
    return cs or res["scopes"][:1]


def build_embed(res: Dict, main: Optional[Dict] = None) -> Dict:
    base = res["watch"]
    cities, pax = res["cities"], base.get("adults", 1)
    title = watch_title(base, cities)
    if not res["ok"]:
        return {"title": f"⚠️ {title}", "url": naver_link(base), "color": COLOR_FAIL,
                "description": f"조회 실패: {res['error'][:300]}"}
    main = main or condition_scopes(res)[0]
    # 조건별 시간대를 링크·조건 표시에 쓰기 위해 감시 설정을 조건 필터로 덮어쓴 사본
    watch = {**base, "flight_filter": main.get("flt")}
    if main.get("name"):
        title += f" · {main['name']}"
    url = naver_link(watch)
    compact = watch.get("display") == "compact"
    s, rows, top = main["s"], main["s"]["_rows"], main["s"]["_top"]
    found = main.get("alert") or bool(main["reasons"])
    color = COLOR_FOUND if found else COLOR_NORMAL
    mark = "🔥" if found else "✈️"

    if compact:   # 한 줄: 도시 · 1인 · 출국/귀국 시각 · 최종가(결제수단)
        e = top[0] if top else None
        body = (f"{times_line(e['via'])} · **{won(e['final'])}** ({e['method']}) · "
                f"[예매하기]({naver_link(watch, e['via'].get('itin_ids'))})" if e else "조건에 맞는 항공편 없음")
        body += f" · [스카이스캐너]({skyscanner_link(watch)}) · [트립닷컴]({trip_link(watch)})"
        return {"color": color, "description": f"{mark} [**{title}**]({url}) · {body}"}

    lines = []
    for i, e in enumerate(top):
        v = e["via"]   # 최종가를 만든 행 (일반 결제 또는 보유 카드)
        party = f" ({pax}인 {won(e['final'] * pax)})" if pax > 1 else ""
        link = naver_link(watch, v.get("itin_ids"))
        extra = []
        if e["mine"] is v and e["general"]:
            extra.append(f"일반 결제 {won(e['general']['total'])}")
        a = e["any"]
        if a and a["total"] < e["final"]:
            extra.append(f"최저 카드 {card_label(a['fare_type_name'])} {won(a['total'])}")
        extra_txt = f"\n　💳 {' · '.join(extra)}" if extra else ""
        lines.append(f"{MEDALS[i]} **{won(e['final'])}**{party} · {e['method']} · {naver.partner_name(v['partner'])}"
                     f" · [예매하기]({link})\n　{itin_line(v)}{extra_txt}")
    desc = [watch_condition(watch), ""]
    desc += lines or ["조건에 맞는 항공편이 없습니다."]
    if top:
        desc.append(f"\n📈 1위 변동: {main['change'].replace(chr(10), ' · ')}")

    o, tr = rows["overall"], rows["trip"]
    best = top[0]["final"] if top else None
    if tr:   # 네이버에 올라온 트립닷컴 가격 중 최저 (트립닷컴 사이트 가격과 조금 다를 수 있음)
        diff = f" · 1위보다 {won(tr['total'] - best)} 비쌈" if best is not None and tr["total"] > best else ""
        desc.append(f"🧳 트립닷컴 최저 **{won(tr['total'])}** · {itin_line(tr)}{diff}")
    if o and (best is None or o["total"] < best) and not (tr and o is tr):
        desc.append(f"🌐 해외 OTA 포함 시 **{won(o['total'])}** · {naver.partner_name(o['partner'])}")
    if main.get("below") is not None:
        desc.append(f"🎯 알림 기준: 1인 {won(main['below'])} 미만")
    if main["reasons"]:
        desc.append("🔔 " + " / ".join(main["reasons"]))
    if not res["completed"]:
        desc.append("_일부 판매처 응답이 덜 모였습니다._")
    desc.append(f"🔗 [네이버 전체 결과]({url}) · [스카이스캐너]({skyscanner_link(watch)}) · [트립닷컴]({trip_link(watch)})")
    return {"title": f"{mark} {title}", "url": url, "color": color, "description": "\n".join(desc)[:4000]}


# ---------- 실행 ----------

def run_watch(watch: Dict, ts: str) -> Dict:
    wid = watch["id"]
    hist_path = HIST_DIR / f"{wid}.csv"
    history = read_history(hist_path)
    res = {"watch": watch, "ok": False, "error": "", "cities": dict(naver.CITY), "completed": True, "scopes": []}
    try:
        raw = naver.fetch(watch)
        source = "naver"
        completed = raw["plain"]["status"].get("isCompleted") and raw["card"]["status"].get("isCompleted")
        plain, card = naver.flatten(raw["plain"]), naver.flatten(raw["card"])
        res["cities"] = naver.city_names(raw["plain"])
    except Exception as e:
        # Google Flights 백업은 쓰지 않는다: 시각·카드·판매처 정보가 없어 같은 기준으로 비교할 수 없고,
        # GitHub 러너(미국)에서는 달러로 나와 원화로 잘못 기록되는 문제가 있었다(2026-12-04~05).
        res["error"] = f"네이버: {e}"
        res["last_ok_age_min"] = last_ok_age_min(history)
        print(f"[{wid}] FAILED: {res['error']}")
        return res

    age = last_ok_age_min(history)
    res["recovered"] = age is not None and age > 90   # 직전 실행(들)이 실패했다가 이번에 성공
    save_snapshot(wid, ts, {"watch": watch, "ts_utc": ts, "source": source, "raw": raw})

    # 조건 목록: conditions(여러 시간대, 각자 알림 기준가) > flight_filter(하나) > 없음. 노선 전체는 항상 기록
    scopes = []
    for c in watch.get("conditions") or []:
        scopes.append((f"c:{c['name']}", {"dep_windows": c["dep_windows"]}, c.get("alert_below"), c["name"]))
    if not scopes and watch.get("flight_filter"):
        scopes.append(("filter", watch["flight_filter"], None, ""))
    scopes.append(("route", None, None, ""))
    out_rows = []
    for scope, flt, below, name in scopes:
        s = summarize([r for r in plain if _match(r, flt)], [r for r in card if _match(r, flt)])
        cond = cond_sig(watch, flt)
        row = {"ts_utc": ts, "scope": scope, "source": source, "completed": bool(completed), "cond": cond, **s}
        out_rows.append(row)
        prev = past_prices(history, scope, cond)
        cur = s[PRICE_KEY]
        prev_v = int(prev[-1][PRICE_KEY]) if prev else None
        dropped = prev_v is not None and isinstance(cur, int) and cur < prev_v
        if below is not None:
            # 기준가 미만일 때만: 처음 기준가 아래로 들어왔거나, 기준가 아래에서 더 내려갔을 때
            alert = isinstance(cur, int) and cur < below and (prev_v is None or prev_v >= below or cur < prev_v)
        else:
            alert = dropped
        res["scopes"].append({"scope": scope, "s": s, "reasons": evaluate(watch, row, history),
                              "change": change_text(cur, history, scope, cond), "dropped": dropped,
                              "alert": alert and scope != "route", "below": below, "flt": flt, "name": name})
        print(f"[{wid}/{scope}] 최종 {won(s['final_min'])} ({s['final_method'] or '-'}) | 일반 {won(s['basis_min'])} | 해외포함 {won(s['overall_min'])} | 카드 {won(s['card_min'])}")
    append_history(hist_path, out_rows)
    res.update(ok=True, completed=bool(completed))
    return res


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv()
    test = "--test" in sys.argv
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    watches = cfg["watches"]
    MY_CARDS[:] = cfg.get("my_cards") or []
    RANK_EXTRA[:] = [p[:3] for p in (cfg.get("rank_extra_partners") or [])]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ts = now.isoformat()
    results = []
    for i, w in enumerate(watches):
        if i:
            time.sleep(5)  # 감시 대상 사이 간격 (과도한 요청 방지)
        results.append(run_watch(w, ts))
    prune_snapshots()

    # 알림 정책
    #  - 직전 실행보다 최종가가 낮아진 조건만 보낸다
    #  - 조회 실패는 처음 실패했을 때, 그리고 실패가 이어지면 6시간마다 한 번 보낸다
    #  - 실패가 이어지다 다시 성공하면 복구 알림을 한 번 보낸다
    #  - --test면 전체를 보낸다
    ok = sum(r["ok"] for r in results)
    hits = [(r, sc) for r in results if r["ok"] for sc in condition_scopes(r) if sc.get("alert")]
    dropped = [r for r, _ in hits]
    recovered = [r for r in results if r["ok"] and r.get("recovered") and r not in dropped]

    def fail_due(r: Dict) -> bool:
        age = r.get("last_ok_age_min")
        if age is None or age <= 90:
            return True                       # 처음 실패
        return round(age / 60) % 6 == 0       # 실패가 이어지는 중: 약 6시간마다

    failed = [r for r in results if not r["ok"]]
    failed_send = [r for r in failed if fail_due(r)]
    send = results if test else [r for r in results if r in dropped or r in recovered or r in failed_send]
    if not send:
        print(f"done: {ok}/{len(results)} watches · 알림 {len(hits)}건 · 실패 {len(failed)}건 → 알림 생략")
        return 0 if not failed else 1
    k = now.astimezone(KST)
    when = f"{k.month}/{k.day}({WEEKDAY[k.weekday()]}) {k:%H:%M}"
    if hits:
        head = f"🔔 **알림 기준가 도달!** · {when}"
    elif failed_send:
        head = f"⚠️ **조회 실패** · {when} · {ok}/{len(results)} 성공"
    elif recovered:
        head = f"✅ **조회 복구** · {when} · 현재 가격"
    else:
        head = f"✅ 가격 하락 없음 · {when}"
    if test:
        head = "[테스트] " + head
    embeds = []
    for r in send:
        if not r["ok"]:
            embeds.append(build_embed(r))
        elif test or r in recovered:
            embeds += [build_embed(r, sc) for sc in condition_scopes(r)]
        else:
            embeds += [build_embed(r, sc) for rr, sc in hits if rr is r]
    embeds = embeds[:10]
    embeds[-1]["footer"] = {"text": "네이버 항공권 기준 · 1인 운임 · 결제 단계에서 달라질 수 있음 · 판매처명은 추정"}
    status = notify.send(head, embeds, force=True)
    print(f"done: {ok}/{len(results)} watches · 알림 {len(hits)}건 · webhook status: {status}")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
