# sky-ticket-sniper

항공권 가격을 1시간마다 수집해 기록하고, 떨어지면 Discord 웹훅으로 알려주는 스크립트.

배경 조사와 방법론: [항공권 최저가 탐색법](docs/flight-fare-playbook.md)

## 동작
1. `config/routes.json`의 감시 대상마다 네이버 항공권(비공식 API)을 조회 — 결제수단 무관 / 카드 혜택 포함 2회
2. 원본 응답을 `data/snapshots/<id>/<UTC시각>.json.gz`로 저장 (14일 지나면 자동 삭제)
3. 최저가 3종을 `data/history/<id>.csv`에 기록
   - `basis_*` : 항공사 직판 + 국내 OTA 최저가 → **알림 기준**
   - `overall_*`: 해외 OTA 포함 전체 최저가 (결제 단계 수수료 위험, 참고용)
   - `card_*`   : 카드 할인 최저가 (조건명 `card_name` 함께 기록, "실적 충족 시" 등 확인)
   - `basis_base`: 항공운임만 (총액 − 세금 − 유류할증료). 운임 등급 변동 분석용
4. 알림 규칙(`alert`) 충족 시 Discord로 알림(감시 id, 최저가 3종, 변동률, 항공편·판매처, 카드 조건, 네이버 검색 링크). 네이버 조회가 실패하면 처음 실패했을 때와 이후 6시간마다 실패 알림, 다시 성공하면 복구 알림을 보낸다(같은 웹훅). Google Flights 백업은 2026-12-06에 제거했다(달러 가격이 원화로 기록되는 문제)
5. 감시 대상마다 `conditions`(이름, 구간별 출발 시간대 `dep_windows`, 알림 기준가 `alert_below`)를 여러 개 둘 수 있다. **조건별 최종가(1인)가 `alert_below` 미만으로 처음 들어오거나, 기준가 아래에서 더 내려갔을 때만** Discord로 전송한다(🔔 알림 기준가 도달). `alert_below`가 없는 조건은 직전보다 내려갔을 때 보낸다. 하락한 대상만 카드로 보내고, 조회 실패는 항상 보낸다. `--test`로 실행하면 전체를 보낸다. 카드 내용: 기본은 항공편 조합별 최저가 상위 3건(`출국`/`귀국` 태그, 출발→도착 시각, 1인·N인 금액, 판매처) + 카드 할인·해외 OTA가 더 쌀 때 한 줄씩. `"display": "compact"`인 대상은 출국·귀국 시각과 최저가만 한 줄로 표시

`flight_filter`가 있으면 지정 항공편(`scope=filter`)과 노선 전체(`scope=route`)를 둘 다 기록한다.
n`my_cards`(routes.json 최상단)에 보유 카드 이름을 넣으면, 각 항공편마다 "💳 최저 카드"(모든 카드 중 최저)와 "💳 내 카드"(보유 카드 중 최저)를 함께 표시한다. 카드 이름은 네이버 표기(예: 삼성카드, 신한카드)에 포함되는 글자로 비교한다.
가격은 1인 기준이다(네이버가 인원수와 무관하게 1인 운임을 준다). `adults`가 2 이상이면 요약에 인원 수만큼 곱한 총액을 함께 표시한다.

## 로컬 실행
```
pip install -r requirements.txt
python -m sniper.check_price          # 일반 실행
python -m sniper.check_price --test   # 가격 알림은 화면에만, 요약 1건은 "[테스트]"로 웹훅 전송
```
웹훅 URL은 프로젝트 루트 `.env`에 `DISCORD_WEBHOOK_URL=...` 한 줄로 둔다(`.gitignore`에 포함, 절대 커밋 금지).
환경변수가 없으면 알림은 화면에 출력된다.

## GitHub Actions 설정
1. 저장소에 올리면 `.github/workflows/price-check.yml`이 실행되고 `data/history/`(CSV)만 커밋한다. 메인 실행은 외부 스케줄러(cron-job.org)가 매시 정각에 workflow_dispatch API를 호출하는 방식이고, GitHub 자체 schedule은 백업이다. 백업 실행은 최근 30분 안에 다른 실행이 있었으면 건너뛴다.
   원본 스냅샷은 실행당 약 0.4MB(감시 2개 기준)라 git에 넣지 않고 Actions 아티팩트로 14일 보관한다.
2. Settings → Secrets and variables → Actions → New repository secret 에 `DISCORD_WEBHOOK_URL` 등록.
   공개 저장소라면 웹훅 URL이 코드·로그에 노출되지 않게 주의(유출 시 Discord에서 웹훅 재발급).
3. 공개 저장소는 60일간 활동이 없으면 예약 실행이 꺼지지만, 매시간 data 커밋이 생기므로 유지된다.

## 감시 대상 추가
`config/routes.json`의 `watches`에 추가:
```json
{
  "id": "gmp-cju-0301",
  "trip_type": "OW",                       // OW | RT
  "adults": 1, "seat_class": "Y",
  "legs": [{"from": "GMP", "to": "CJU", "date": "2027-03-01"}],
  "flight_filter": {"dep_windows": [["0800","1100"], ["1300","1600"]]},   // 선택: 구간별 출발 시각 범위(HHMM, 양끝 포함) / flights ["WE0513","WE0512"] / dep_times ["1445","1145"] / airline "제주항공"
  "alert": {"drop_pct": 10, "target_price": 50000, "new_low_days": 7}
}
```
> 네이버 국제선 엔드포인트를 쓰므로 국내선은 동작하지 않을 수 있다(미검증).

## 주의
- 네이버 내부 API는 **비공식** 경로. 형식 변경·차단 시 깨질 수 있고, 약관상 회색지대. 요청은 대상 사이 5초 간격으로 최소화. 2026-12 초 네이버가 `Sec-Fetch-*` 헤더가 없는 요청을 HTTP 500으로 거부하기 시작해 `sniper/naver.py`의 HEADERS에 추가했다.
- 판매처 분류(`sniper/naver.py`의 `PARTNER_PREFIX`)는 코드로 **추정**한 값. 틀리면 직접 수정.
- GitHub Actions(클라우드 IP)에서 네이버가 차단하지 않는지는 **미검증**.
- 표시가는 검색결과 기준이며 결제 단계 가격과 다를 수 있다. 알림 후 공홈·네이버·스카이스캐너에서 직접 확인할 것.
- 로컬 스냅샷은 `KEEP_SNAPSHOT_DAYS`(14일) 지나면 삭제된다. 감시 2개 기준 하루 약 10MB.
