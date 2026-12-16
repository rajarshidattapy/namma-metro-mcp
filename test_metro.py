"""Checks for the routing, fare and timetable logic. Run: python -m pytest -q"""

from datetime import date, datetime

import pytest

from metro import IST, Metro, MetroError

m = Metro()
WEEKDAY_9AM = datetime(2026, 12, 15, 9, 0, tzinfo=IST)  # Tuesday
SUNDAY_9AM = datetime(2026, 12, 13, 9, 0, tzinfo=IST)


def test_network_shape():
    assert len(m.stations) == 88
    assert set(m.lines) == {"PURPLE", "GREEN", "YELLOW", "PINK"}
    assert all(s["lines"] for s in m.stations.values())


@pytest.mark.parametrize(
    "query,code",
    [
        ("Majestic", "KGWA"),
        ("mg road", "MAGR"),
        ("KR Puram", "KRAM"),
        ("silk board", "SBJT"),
        ("Indiranagar", "IDN"),
        ("indranagar", "IDN"),  # typo
        ("Peenya", "PEYA"),  # exact name wins over "Peenya Industry"
        ("whitefield", "WHTM"),
        ("Electronic City", "ETCT"),
        ("kgwa", "KGWA"),
    ],
)
def test_resolve(query, code):
    assert m.resolve(query) == code


def test_resolve_ambiguous_and_unknown():
    with pytest.raises(MetroError, match="several"):
        m.resolve("nagar")
    with pytest.raises(MetroError, match="No Namma Metro station"):
        m.resolve("Hogwarts")


def test_direct_route():
    r = m.route("Indiranagar", "Majestic")
    assert len(r["legs"]) == 1 and r["interchanges"] == []
    assert r["legs"][0]["line"] == "Purple Line"
    assert r["legs"][0]["towards"] == "Challaghatta"


def test_one_interchange():
    r = m.route("Whitefield", "Yeshwantpur")
    assert r["interchanges"] == ["Nadaprabhu Kempegowda Station, Majestic"]
    assert [leg["line"] for leg in r["legs"]] == ["Purple Line", "Green Line"]


def test_three_lines():
    r = m.route("MG Road", "Electronic City")
    assert [leg["line"] for leg in r["legs"]] == ["Purple Line", "Green Line", "Yellow Line"]
    assert r["interchanges"][1] == "Rashtreeya Vidyalaya Road"


def test_route_is_symmetric_in_stops():
    assert m.route("Kengeri", "Hulimavu")["total_stops"] == m.route("Hulimavu", "Kengeri")["total_stops"]


def test_every_pair_routes_and_has_fare():
    codes = list(m.stations)
    for a in codes[::7]:
        for b in codes:
            if a != b:
                assert m.route(a, b)["estimated_minutes"] > 0
                assert 10 <= m.fare(a, b, WEEKDAY_9AM)["token_or_qr"] <= 90


def test_fare_discounts():
    peak = m.fare("Indiranagar", "MG Road", WEEKDAY_9AM)
    assert peak["period_at_this_time"] == "peak"
    assert peak["smart_card_at_this_time"] == round(peak["token_or_qr"] * 0.95, 2)
    sunday = m.fare("Indiranagar", "MG Road", SUNDAY_9AM)
    assert sunday["period_at_this_time"] == "off-peak"
    assert sunday["smart_card_at_this_time"] == round(sunday["token_or_qr"] * 0.90, 2)
    assert m.fare("Whitefield", "Challaghatta", WEEKDAY_9AM)["token_or_qr"] == 90


def test_calendar():
    assert m.service_for(date(2026, 12, 13)) == "sunday"
    assert m.service_for(date(2026, 12, 14)) == "monday"
    assert m.service_for(date(2026, 12, 15)) == "weekday"
    assert m.service_for(date(2026, 12, 26)) == "holiday"  # 4th Saturday


def test_departures_filter_by_destination():
    trains = m.departures("Majestic", WEEKDAY_9AM, towards="Whitefield", limit=5)
    assert len(trains) == 5
    assert all(t["line"] == "Purple Line" for t in trains)
    assert all(t["towards"] == "Whitefield (Kadugodi)" for t in trains)  # short loops excluded
    assert trains == sorted(trains, key=lambda t: t["in_minutes"])


def test_departures_after_midnight_use_previous_day():
    late = datetime(2026, 12, 16, 0, 1, tzinfo=IST)
    night = datetime(2026, 12, 16, 3, 0, tzinfo=IST)
    assert m.departures("Majestic", night, limit=1)[0]["departs"] >= "04:00"
    for t in m.departures("Majestic", late, limit=3):
        assert t["in_minutes"] >= 0


def test_first_last():
    fl = m.first_last("Majestic", date(2026, 12, 15))
    assert len(fl["directions"]) == 4
    for d in fl["directions"]:
        assert d["first_train"] < "07:00"
        assert d["last_train"] > "22:00" or "+1 day" in d["last_train"]


def test_journey_payload():
    j = m.journey("Jayanagar", "Kalena Agrahara", WEEKDAY_9AM)
    assert j["fare"]["token_or_qr"] > 0 and len(j["next_departures"]) == 3
    assert not any(k.startswith("_") for leg in j["legs"] for k in leg)
    assert [leg["line"] for leg in j["legs"]] == ["Green Line", "Yellow Line", "Pink Line"]


def test_bad_input():
    with pytest.raises(MetroError):
        m.when(at="25:00")
    with pytest.raises(MetroError):
        m.when(date="13-12-2026")
    with pytest.raises(MetroError):
        m.fare("Majestic", "Majestic")


def test_search_matches_inside_words():
    names = [s["name"] for s in m.search("nagar", 20)]
    assert "Indiranagar" in names and "Jayanagar" in names and "Deepanjali Nagar" in names
    assert m.search("", 5) == []


def test_root_page_uses_request_host():
    import asyncio

    from server import app

    async def get_root(headers):
        messages = []

        async def receive():
            return {"type": "http.request"}

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "method": "GET", "path": "/", "headers": headers}
        await app(scope, receive, send)
        return messages[-1]["body"].decode()

    body = asyncio.run(get_root([(b"host", b"my-metro.example.com"),
                                 (b"x-forwarded-proto", b"https")]))
    assert "https://my-metro.example.com/mcp" in body
    assert "nammametromcp.vercel.app" not in body
    body = asyncio.run(get_root([(b"host", b"localhost:8000")]))
    assert "http://localhost:8000/mcp" in body

def test_departures_after_last_train_roll_over_to_tomorrow():
    late = datetime(2026, 12, 15, 23, 55, tzinfo=IST)
    trains = m.departures("Indiranagar", late, limit=3)
    assert len(trains) == 3
    assert all("(+1 day)" in t["departs"] for t in trains)
    assert all(t["in_minutes"] >= 0 for t in trains)
    assert trains == sorted(trains, key=lambda t: t["in_minutes"])
