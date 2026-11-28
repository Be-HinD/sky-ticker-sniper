"""Discord 웹훅 알림. URL은 환경변수 DISCORD_WEBHOOK_URL 로만 받는다(코드·설정에 넣지 말 것)."""
import json
import os
import urllib.error
import urllib.request
from typing import Dict, List, Optional

MUTED = False  # True면 웹훅으로 보내지 않고 화면에만 출력 (--test 모드에서 사용)
_UA = "sky-ticket-sniper/1.0"


def _post(url: str, payload: Dict) -> Optional[int]:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": _UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        print(f"[NOTIFY-FAILED] HTTP {e.code}: {e.read()[:200]!r}")
        return e.code
    except Exception as e:  # 알림 실패가 수집을 막지 않도록
        print(f"[NOTIFY-FAILED] {e}")
        return None


def send(text: str, embeds: Optional[List[Dict]] = None, force: bool = False) -> Optional[int]:
    """웹훅이 없거나 MUTED면 표준출력만. force=True면 MUTED여도 전송. 반환값: HTTP 상태(미전송 시 None)."""
    text = text[:2000]                # Discord content 최대 2000자
    embeds = (embeds or [])[:10]      # Discord embed 최대 10개
    url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not url or (MUTED and not force):
        print("[NOTIFY]\n" + text)
        for e in embeds:
            print("  " + json.dumps(e, ensure_ascii=False))
        return None
    payload: Dict = {"content": text}
    if embeds:
        payload["embeds"] = embeds
    return _post(url, payload)


def price_embed(title: str, url: str, fields: List[tuple], color: int = 0x2F80ED) -> Dict:
    """fields: [(이름, 값), ...] — Discord 제한(필드 25개, 이름 256자, 값 1024자)에 맞춰 자른다."""
    return {
        "title": title[:256], "url": url, "color": color,
        "fields": [{"name": str(n)[:256], "value": (str(v) if v not in (None, "") else "-")[:1024], "inline": False}
                   for n, v in fields[:25]],
    }
