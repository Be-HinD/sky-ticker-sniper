"""감시 대상별 가격 수집 → 스냅샷 저장 → 3가지 최저가 기록 → 알림.

실행: python -m sniper.check_price
"""
import csv
import gzip
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from . import gflights, naver, notify

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "routes.json"
SNAP_DIR = ROOT / "data" / "snapshots"
HIST_DIR = ROOT / "data" / "history"
KEEP_SNAPSHOT_DAYS = 14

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
    """네이버 항공권 검색 페이지 링크 (URL 형식은 네이버 웹 기준, 변경될 수 있음)."""
    legs = "/".join(f"{l['from']}-{l['to']}-{l['date'].replace('-', '')}" for l in watch["legs"])
    return (f"https://flight.naver.com/flights/international/{legs}"
            f"?adult={watch.get('adults', 1)}&fareType={watch.get('seat_class', 'Y')}")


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
    basis = _best([r for r in no_card if r["partner_type"] in ("direct", "domestic")])
    overall = _best(no_card)
    cardb = _best([r for r in card if r["is_card"]])
    out = {}
    for key, r in (("basis", basis), ("overall", overall)):
        out[f"{key}_min"] = r["total"] if r else ""
        out[f"{key}_partner"] = r["partner"] if r else ""
        out[f"{key}_partner_type"] = r["partner_type"] if r else ""
        out[f"{key}_flights"] = "-".join(r["flights"]) if r else ""
    out["basis_base"] = basis["base"] if basis else ""
    out["basis_airline"] = basis["airline"] if basis else ""
    out["basis_times"] = "/".join(basis["dep_times"]) if basis else ""
    out["card_min"] = cardb["total"] if cardb else ""
    out["card_partner"] = cardb["partner"] if cardb else ""
    out["card_name"] = cardb["fare_type_name"] if cardb else ""
    out["card_flights"] = "-".join(cardb["flights"]) if cardb else ""
    return out


def read_history(path: Path) -> List[Dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def append_history(path: Path, rows: List[Dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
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
            reasons.append(f"직전 대비 {round((prev - cur) / prev * 100, 1)}% 하락 (₩{prev:,} → ₩{cur:,})")
        tgt = rules.get("target_price")
        if tgt and cur <= tgt < prev:
            reasons.append(f"목표가 ₩{tgt:,} 이하 진입")
        days = rules.get("new_low_days")
        if days:
            since = datetime.now(timezone.utc) - timedelta(days=days)
            window = [int(h["basis_min"]) for h in past if datetime.fromisoformat(h["ts_utc"]) >= since]
            if window and cur < min(window):
                reasons.append(f"최근 {days}일 최저가 갱신 (이전 최저 ₩{min(window):,})")
    elif rules.get("target_price") and cur <= rules["target_price"]:
        reasons.append(f"목표가 ₩{rules['target_price']:,} 이하 (첫 기록)")
    return reasons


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


def _fmt(v) -> str:
    return f"₩{v:,}" if isinstance(v, int) else "-"


def _change(cur, history: List[Dict], scope: str) -> str:
    past = [h for h in history if h["scope"] == scope and h["basis_min"]]
    if cur == "" or not past:
        return "첫 기록"
    prev = int(past[-1]["basis_min"])
    return f"{(cur - prev) / prev * 100:+.1f}% (직전 ₩{prev:,})" if prev else "-"


def run_watch(watch: Dict, ts: str, report: List[str]) -> bool:
    wid = watch["id"]
    hist_path = HIST_DIR / f"{wid}.csv"
    history = read_history(hist_path)
    route = " / ".join(f"{l['from']}→{l['to']} {l['date']}" for l in watch["legs"])
    try:
        raw = naver.fetch(watch)
        source = "naver"
        completed = raw["plain"]["status"].get("isCompleted") and raw["card"]["status"].get("isCompleted")
        plain, card = naver.flatten(raw["plain"]), naver.flatten(raw["card"])
    except Exception as e:
        notify.send(f"⚠️ [{wid}] 네이버 수집 실패: {e}\n→ Google Flights 백업 시도")
        try:
            gf = gflights.fetch(watch)
        except Exception as e2:
            notify.send(f"❌ [{wid}] Google Flights 백업도 실패: {e2}")
            return False
        raw, source, completed, card = {"gflights": gf}, "gflights", True, []
        # 백업 데이터는 판매처 구분이 없으므로 항공사 직판가로 간주
        plain = [{"flights": [], "airline": r["airline"], "dep_times": [], "partner": "GOOGLE",
                  "partner_type": "direct", "fare_type": "", "fare_type_name": "", "is_card": False,
                  "total": r["total"], "base": "", "stops": r["stops"]} for r in gf]

    save_snapshot(wid, ts, {"watch": watch, "ts_utc": ts, "source": source, "raw": raw})

    scopes = [("route", None)]
    if watch.get("flight_filter") and source == "naver":
        scopes.insert(0, ("filter", watch["flight_filter"]))
    out_rows, lines = [], [f"✈️ [{wid}] {route}  ({source}{'' if completed else ', 미완료'})"]
    alerts = []
    for scope, flt in scopes:
        s = summarize([r for r in plain if _match(r, flt)], [r for r in card if _match(r, flt)])
        row = {"ts_utc": ts, "scope": scope, "source": source, "completed": bool(completed), **s}
        out_rows.append(row)
        label = "지정 조건" if scope == "filter" else "노선 전체"
        pax = watch.get("adults", 1)
        party = f" → {pax}인 {_fmt(s['basis_min'] * pax)}" if pax > 1 and isinstance(s["basis_min"], int) else ""
        lines.append(
            f"  [{label}] 1인 {_fmt(s['basis_min'])}{party} · {s['basis_airline'] or '-'} "
            f"{s['basis_flights'] or '-'} ({s['basis_times'] or '-'}) · {s['basis_partner'] or '-'}\n"
            f"      해외OTA 포함 {_fmt(s['overall_min'])} ({s['overall_partner'] or '-'}) | "
            f"카드 {_fmt(s['card_min'])} ({s['card_name'] or '-'})"
        )
        reasons = evaluate(watch, row, history)
        if reasons:
            embed = notify.price_embed(f"{wid} · {label}", naver_link(watch), [
                ("구간", route),
                ("변동", _change(s["basis_min"], history, scope)),
                ("직판·국내OTA 최저 (알림 기준, 1인)",
                 f"{_fmt(s['basis_min'])}{party} · {s['basis_airline']} {s['basis_flights']} ({s['basis_times']}) · "
                 f"{s['basis_partner']} · 운임 {_fmt(s['basis_base'])}"),
                ("전체 최저 (해외 OTA 포함)",
                 f"{_fmt(s['overall_min'])} · {s['overall_partner']}({s['overall_partner_type']}) · {s['overall_flights']}"),
                ("카드 할인 최저", f"{_fmt(s['card_min'])} · {s['card_name']} · {s['card_partner']}"),
            ], color=0xE5484D)
            alerts.append(("🔔 가격 알림 — " + " / ".join(reasons), [embed]))
    append_history(hist_path, out_rows)
    print("\n".join(lines))
    report.extend(lines)
    for text, embeds in alerts:
        notify.send(text, embeds)
    return True


def main() -> int:
    """매 실행: 요약 1건 + 조건 충족 시 가격 알림. --test: 가격 알림은 출력만, 요약은 "[테스트]"로 전송."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv()
    test = "--test" in sys.argv
    notify.MUTED = test
    watches = json.loads(CONFIG.read_text(encoding="utf-8"))["watches"]
    ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    ok, report = 0, []
    for i, w in enumerate(watches):
        if i:
            time.sleep(5)  # 감시 대상 사이 간격 (과도한 요청 방지)
        ok += run_watch(w, ts, report)
    prune_snapshots()
    print(f"done: {ok}/{len(watches)} watches")
    # 매 실행마다 요약 1건 전송 (조건 알림은 run_watch에서 별도로 보냄)
    kst = (datetime.fromisoformat(ts) + timedelta(hours=9)).strftime("%m/%d %H:%M KST")
    head = f"{'[테스트] ' if test else ''}📊 항공권 가격 요약 · {kst} · {ok}/{len(watches)} 성공"
    status = notify.send(head + "\n```\n" + "\n".join(report)[:1800] + "\n```", force=True)
    print(f"summary webhook status: {status}")
    return 0 if ok == len(watches) else 1


if __name__ == "__main__":
    sys.exit(main())
