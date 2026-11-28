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

from . import gflights, naver, notify

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "routes.json"
SNAP_DIR = ROOT / "data" / "snapshots"
HIST_DIR = ROOT / "data" / "history"
KEEP_SNAPSHOT_DAYS = 14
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
]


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


def naver_link(watch: Dict) -> str:
    """네이버 항공권 검색 페이지 링크."""
    legs = "/".join(f"{l['from']}-{l['to']}-{l['date'].replace('-', '')}" for l in watch["legs"])
    return (f"https://flight.naver.com/flights/international/{legs}"
            f"?adult={watch.get('adults', 1)}&fareType={watch.get('seat_class', 'Y')}")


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


def summarize(plain: List[Dict], card: List[Dict]) -> Dict:
    """(1) 직판+국내 OTA 최저(알림 기준) (2) 해외 포함 전체 최저 (3) 카드 할인 최저."""
    no_card = [r for r in plain if not r["is_card"]]
    best = {
        "basis": _best([r for r in no_card if r["partner_type"] in ("direct", "domestic")]),
        "overall": _best(no_card),
        "card": _best([r for r in card if r["is_card"]]),
    }
    out = {"_rows": best}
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
    new = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def evaluate(watch: Dict, row: Dict, history: List[Dict]) -> List[str]:
    """같은 scope의 과거 기록과 비교해 알림 사유 목록을 돌려준다."""
    rules = watch.get("alert", {})
    cur = row["basis_min"]
    if cur == "":
        return []
    past = [h for h in history if h["scope"] == row["scope"] and h["basis_min"]]
    reasons = []
    if past:
        prev = int(past[-1]["basis_min"])
        if rules.get("drop_pct") and prev and (prev - cur) / prev * 100 >= rules["drop_pct"]:
            reasons.append(f"직전 대비 {round((prev - cur) / prev * 100, 1)}% 하락")
        tgt = rules.get("target_price")
        if tgt and cur <= tgt < prev:
            reasons.append(f"목표가 ₩{tgt:,} 이하 진입")
        days = rules.get("new_low_days")
        if days:
            since = datetime.now(timezone.utc) - timedelta(days=days)
            window = [int(h["basis_min"]) for h in past if datetime.fromisoformat(h["ts_utc"]) >= since]
            if window and cur < min(window):
                reasons.append(f"최근 {days}일 최저가 갱신 (이전 ₩{min(window):,})")
    elif rules.get("target_price") and cur <= rules["target_price"]:
        reasons.append(f"목표가 ₩{rules['target_price']:,} 이하 (첫 기록)")
    return reasons


def change_text(cur, history: List[Dict], scope: str) -> str:
    past = [h for h in history if h["scope"] == scope and h["basis_min"]]
    if cur == "" or not past:
        return "첫 기록"
    prev = int(past[-1]["basis_min"])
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


def card_label(name: str) -> str:
    return name.split("/", 1)[1] if "/" in name else name


def leg_text(row: Dict, i: int, cities: Dict[str, str], legs: List[Dict]) -> str:
    leg = legs[i]
    nxt = " (+1일)" if row.get("arr_dates") and row["arr_dates"][i] != row["dep_dates"][i] else ""
    return (f"{row['leg_airlines'][i]} `{row['flights'][i]}`\n"
            f"{hhmm(row['dep_times'][i])} {cities.get(leg['from'], leg['from'])} → "
            f"{hhmm(row['arr_times'][i])} {cities.get(leg['to'], leg['to'])}{nxt}")


def short_itin(row: Dict) -> str:
    return " / ".join(f"{a} {hhmm(t)}" for a, t in zip(row["leg_airlines"], row["dep_times"]))


def watch_title(watch: Dict, cities: Dict[str, str]) -> str:
    l0 = watch["legs"][0]
    a, b = cities.get(l0["from"], l0["from"]), cities.get(l0["to"], l0["to"])
    arrow, kind = ("⇄", "왕복") if watch["trip_type"] == "RT" else ("→", "편도")
    return f"{a} {arrow} {b} · {watch.get('adults', 1)}인 {kind}"


def watch_condition(watch: Dict) -> str:
    wins = (watch.get("flight_filter") or {}).get("dep_windows") or []
    names = ["가는 편", "오는 편"] if watch["trip_type"] == "RT" else ["출발"]
    out = []
    for i, leg in enumerate(watch["legs"]):
        w = wins[i] if i < len(wins) and wins[i] else None
        span = f"{hhmm(w[0])}~{hhmm(w[1])} 출발" if w else "시간 무관"
        out.append(f"**{names[i] if i < len(names) else f'{i + 1}구간'}** {md(leg['date'])} · {span}")
    return "\n".join(out)


def build_embed(res: Dict) -> Dict:
    watch, cities, pax = res["watch"], res["cities"], res["watch"].get("adults", 1)
    title = watch_title(watch, cities)
    url = naver_link(watch)
    if not res["ok"]:
        return {"title": f"⚠️ {title}", "url": url, "color": COLOR_FAIL,
                "description": watch_condition(watch) + f"\n\n조회 실패: {res['error'][:300]}"}

    main = res["scopes"][0]          # 지정 조건이 있으면 그것, 없으면 노선 전체
    route = res["scopes"][-1]
    s, rows = main["s"], main["s"]["_rows"]
    found = bool(main["reasons"])
    b = rows["basis"]
    fields = []
    if b:
        total = f"\n{pax}인 {won(b['total'] * pax)}" if pax > 1 else ""
        fields += [
            {"name": "💰 최저가 (1인)", "value": f"**{won(b['total'])}**{total}", "inline": True},
            {"name": "📈 변동", "value": main["change"], "inline": True},
            {"name": "🏷️ 할인 조건", "value": "없음 (일반 결제)", "inline": True},
        ]
        names = ["🛫 가는 편", "🛬 오는 편"] if len(b["flights"]) == 2 else ["🛫 출발"]
        for i, n in enumerate(names[:len(b["flights"])]):
            fields.append({"name": n, "value": leg_text(b, i, cities, watch["legs"]), "inline": True})
        fields.append({"name": "🛒 플랫폼", "value": naver.partner_name(b["partner"]), "inline": True})
    else:
        fields.append({"name": "💰 최저가", "value": "조건에 맞는 항공편이 없습니다.", "inline": False})

    c = rows["card"]
    if c and (not b or c["total"] < b["total"]):
        total = f" ({pax}인 {won(c['total'] * pax)})" if pax > 1 else ""
        fields.append({"name": "💳 카드 할인 시", "value":
                       f"**{won(c['total'])}**{total}\n{card_label(c['fare_type_name'])} · "
                       f"{naver.partner_name(c['partner'])}\n{short_itin(c)}", "inline": False})

    notes = []
    o = rows["overall"]
    if o and b and o["total"] < b["total"]:
        notes.append(f"해외 OTA 포함 최저 {won(o['total'])} · {naver.partner_name(o['partner'])} · {short_itin(o)}")
    if route is not main and route["s"]["_rows"]["basis"]:
        r = route["s"]["_rows"]["basis"]
        notes.append(f"시간 무관 최저 {won(r['total'])} · {short_itin(r)}")
    if notes:
        fields.append({"name": "🔎 참고", "value": "\n".join(notes), "inline": False})
    if found:
        fields.append({"name": "🔔 알림 사유", "value": "\n".join(main["reasons"]), "inline": False})
    fields.append({"name": "🔗 구매", "value": f"[네이버 항공권에서 예약하기]({url})", "inline": False})

    incomplete = "" if res["completed"] else "\n_일부 판매처 응답이 덜 모였습니다._"
    return {
        "title": f"{'🔥' if found else '✈️'} {title}", "url": url,
        "color": COLOR_FOUND if found else COLOR_NORMAL,
        "description": watch_condition(watch) + incomplete,
        "fields": fields,
    }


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
        try:
            gf = gflights.fetch(watch)
        except Exception as e2:
            res["error"] = f"네이버: {e} / Google Flights 백업: {e2}"
            print(f"[{wid}] FAILED: {res['error']}")
            return res
        raw, source, completed, card = {"gflights": gf}, "gflights", True, []
        # 백업 데이터는 시각·판매처 정보가 부족하므로 항공사 직판가로 간주
        n = len(watch["legs"])
        plain = [{"flights": ["-"] * n, "airline": r["airline"], "leg_airlines": [r["airline"]] * n,
                  "dep_times": [""] * n, "arr_times": [""] * n, "dep_dates": [""] * n, "arr_dates": [""] * n,
                  "partner": "GOOGLE", "partner_type": "direct", "fare_type": "", "fare_type_name": "",
                  "is_card": False, "total": r["total"], "base": "", "stops": r["stops"]} for r in gf]
        res["error"] = f"네이버 실패({e}) → Google Flights 백업 사용"

    save_snapshot(wid, ts, {"watch": watch, "ts_utc": ts, "source": source, "raw": raw})

    scopes = [("route", None)]
    if watch.get("flight_filter") and source == "naver":
        scopes.insert(0, ("filter", watch["flight_filter"]))
    out_rows = []
    for scope, flt in scopes:
        s = summarize([r for r in plain if _match(r, flt)], [r for r in card if _match(r, flt)])
        row = {"ts_utc": ts, "scope": scope, "source": source, "completed": bool(completed), **s}
        out_rows.append(row)
        res["scopes"].append({"scope": scope, "s": s, "reasons": evaluate(watch, row, history),
                              "change": change_text(s["basis_min"], history, scope)})
        print(f"[{wid}/{scope}] 일반 {won(s['basis_min'])} | 해외포함 {won(s['overall_min'])} | 카드 {won(s['card_min'])}")
    append_history(hist_path, out_rows)
    res.update(ok=True, completed=bool(completed))
    return res


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv()
    test = "--test" in sys.argv
    watches = json.loads(CONFIG.read_text(encoding="utf-8"))["watches"]
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ts = now.isoformat()
    results = []
    for i, w in enumerate(watches):
        if i:
            time.sleep(5)  # 감시 대상 사이 간격 (과도한 요청 방지)
        results.append(run_watch(w, ts))
    prune_snapshots()

    ok = sum(r["ok"] for r in results)
    found = any(r["ok"] and r["scopes"] and r["scopes"][0]["reasons"] for r in results)
    k = now.astimezone(KST)
    when = f"{k.month}/{k.day}({WEEKDAY[k.weekday()]}) {k:%H:%M}"
    if found:
        head = f"🔥 **최저가 발견!** · {when}"
    elif ok < len(results):
        head = f"⚠️ **일부 조회 실패** · {when} · {ok}/{len(results)} 성공"
    else:
        head = f"✅ 새 최저가 없음 · {when}"
    if test:
        head = "[테스트] " + head
    embeds = [build_embed(r) for r in results]
    embeds[-1]["footer"] = {"text": "네이버 항공권 기준 · 1인 운임 · 결제 단계에서 달라질 수 있음 · 판매처명은 추정"}
    status = notify.send(head, embeds, force=True)
    print(f"done: {ok}/{len(results)} watches · webhook status: {status}")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
