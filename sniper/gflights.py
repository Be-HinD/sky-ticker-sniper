"""네이버 실패 시 쓰는 Google Flights(fast-flights, 비공식) 백업. 항공사 직판가 위주라 참고용."""
import re
from typing import Dict, List


def fetch(watch: Dict) -> List[Dict]:
    # 지연 import: fast-flights가 깨져도 네이버 경로는 영향받지 않게 함
    from fast_flights import FlightData, Passengers, get_flights

    legs = watch["legs"]
    trip = "round-trip" if watch["trip_type"] == "RT" and len(legs) == 2 else "one-way"
    data = [FlightData(date=l["date"], from_airport=l["from"], to_airport=l["to"]) for l in legs[: 2 if trip == "round-trip" else 1]]
    res = get_flights(flight_data=data, trip=trip, seat="economy",
                      passengers=Passengers(adults=watch.get("adults", 1)), fetch_mode="common")
    rows = []
    for f in res.flights:
        digits = re.sub(r"[^\d]", "", f.price or "")
        if not digits:
            continue  # "Price unavailable" 등
        rows.append({"airline": f.name, "departure": f.departure, "stops": f.stops, "total": int(digits)})
    return rows
