"""Namma Metro logic: station lookup, routing, fares and timetable queries.

Pure Python, no MCP imports, so it can be tested and reused on its own.
All data comes from namma_metro.json (see build_data.py).
"""

from __future__ import annotations

import difflib
import heapq
import json
import math
import re
from datetime import date as Date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
DATA_FILE = Path(__file__).parent / "namma_metro.json"

# Assumed cost of changing lines: walking between platforms plus an average wait.
TRANSFER_SECONDS = 300
# Smart card discount on the token fare (BMRCL fare table in force since 9 Feb 2025).
SMART_CARD_PEAK_DISCOUNT = 0.05
SMART_CARD_OFFPEAK_DISCOUNT = 0.10

# Names people actually say -> station code.
ALIASES = {
    "majestic": "KGWA",
    "kempegowda": "KGWA",
    "kempegowda bus station": "KGWA",
    "mg road": "MAGR",
    "m g road": "MAGR",
    "kr puram": "KRAM",
    "k r puram": "KRAM",
    "kr market": "KRMT",
    "k r market": "KRMT",
    "city market": "KRMT",
    "silk board": "SBJT",
    "rv road": "RVR",
    "r v road": "RVR",
    "whitefield": "WHTM",
    "kadugodi": "WHTM",
    "vidhana soudha": "VDSA",
    "central college": "VSWA",
    "city railway station": "BRCS",
    "ksr": "BRCS",
    "ksr railway station": "BRCS",
    "sbc": "BRCS",
    "jp nagar": "JPN",
    "j p nagar": "JPN",
    "jp nagar 4th phase": "NSPL",
    "ns palya": "NSPL",
    "iimb": "IIMB",
    "iim bangalore": "IIMB",
    "bilekahalli": "IIMB",
    "sv road": "SVRD",
    "s v road": "SVRD",
    "sg palya": "SGRC",
    "suddagunte palya": "SGRC",
    "tavarekere": "SGRC",
    "bommasandra": "BMSD",
    "konappana agrahara": "ECTN",
    "infosys": "ECTN",
    "hebbagodi": "HBGI",
    "nayandahalli": "NYHM",
    "pantharapalya": "NYHM",
    "hosahalli": "HSLI",
    "sampige road": "SPGD",
    "mantri mall": "SPGD",
    "mantri square": "SPGD",
    "kuvempu road": "KVPR",
    "ulsoor": "HLRU",
    "tin factory": "JTPM",
    "itpl": "ITPL",
    "rr nagar": "RRRN",
    "r r nagar": "RRRN",
    "yeshwanthpur": "YPM",
    "yeshwantpur": "YPM",
    "banashankari": "BSNK",
    "ec": "ETCT",
    "electronic city": "ETCT",
    "electronics city": "ETCT",
}


class MetroError(ValueError):
    """A problem the caller can fix: unknown station, bad time, no trains."""


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", text.lower())).strip()


def _hhmm(seconds: int) -> str:
    extra = " (+1 day)" if seconds >= 86400 else ""
    seconds %= 86400
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}{extra}"


class Metro:
    def __init__(self, path: Path = DATA_FILE):
        data = json.loads(path.read_text(encoding="utf-8"))
        self.meta = data["meta"]
        self.stations: dict[str, dict] = data["stations"]
        self.lines: dict[str, dict] = data["lines"]
        self.patterns: list[dict] = data["patterns"]
        self.services: dict[str, list[list[int]]] = data["services"]
        self.calendar = data["calendar"]
        self.fare_codes = {c: i for i, c in enumerate(data["fares"]["codes"])}
        self.fare_matrix = data["fares"]["token"]
        self.peak_windows = data["fares"]["peak_windows"]

        self._names = {_norm(s["name"]): code for code, s in self.stations.items()}
        self._aliases = {k: v for k, v in ALIASES.items() if v in self.stations}
        self._graph: dict[tuple[str, str], list[tuple[tuple[str, str], int]]] = {}
        for e in data["edges"]:
            a, b = (e["from"], e["line"]), (e["to"], e["line"])
            self._graph.setdefault(a, []).append((b, e["seconds"] + 30))  # +30s dwell
            self._graph.setdefault(b, [])
        for code, s in self.stations.items():
            for l1 in s["lines"]:
                for l2 in s["lines"]:
                    if l1 != l2:
                        self._graph[(code, l1)].append(((code, l2), TRANSFER_SECONDS))

    # ------------------------------------------------------------ stations

    def _candidates(self, query: str, loose: bool = False) -> list[str]:
        """Station codes matching a free-text query, best first.

        loose=True also matches inside words ("nagar" finds Indiranagar); it is
        for search, not for deciding which single station the caller meant.
        """
        q = _norm(query)
        if not q:
            return []
        if query.strip().upper() in self.stations:
            return [query.strip().upper()]
        if q in self._aliases:
            return [self._aliases[q]]
        if q in self._names:
            return [self._names[q]]
        q_tokens = q.split()
        hits = [
            code
            for name, code in self._names.items()
            if all(any(t.startswith(qt) for t in name.split()) for qt in q_tokens)
        ]
        hits.sort(key=lambda c: len(self.stations[c]["name"]))
        if loose:
            inside = [c for n, c in self._names.items() if q.replace(" ", "") in n.replace(" ", "")]
            hits += [c for c in sorted(inside, key=lambda c: self.stations[c]["name"]) if c not in hits]
        if hits:
            return hits
        pool = {**self._names, **self._aliases}
        close = difflib.get_close_matches(q, pool, n=5, cutoff=0.72)
        return list(dict.fromkeys(pool[c] for c in close))

    def resolve(self, query: str) -> str:
        found = self._candidates(query)
        if not found:
            raise MetroError(
                f"No Namma Metro station matches '{query}'. Use search_stations to find the right name."
            )
        if len(found) > 1:
            names = ", ".join(self.stations[c]["name"] for c in found[:6])
            raise MetroError(f"'{query}' matches several stations: {names}. Which one?")
        return found[0]

    def station_info(self, code: str) -> dict:
        s = self.stations[code]
        return {
            "code": code,
            "name": s["name"],
            "name_kannada": s["name_kn"],
            "lines": [self.lines[l]["name"] for l in s["lines"]],
            "is_interchange": len(s["lines"]) > 1,
            "latitude": s["lat"],
            "longitude": s["lon"],
        }

    def search(self, query: str, limit: int = 5) -> list[dict]:
        return [self.station_info(c) for c in self._candidates(query, loose=True)[:limit]]

    def nearest(self, lat: float, lon: float, limit: int = 3) -> list[dict]:
        def km(s: dict) -> float:
            p1, p2 = math.radians(lat), math.radians(s["lat"])
            dp, dl = p2 - p1, math.radians(s["lon"] - lon)
            a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
            return 6371 * 2 * math.asin(math.sqrt(a))

        ranked = sorted(self.stations, key=lambda c: km(self.stations[c]))[:limit]
        return [
            {**self.station_info(c), "straight_line_km": round(km(self.stations[c]), 2)}
            for c in ranked
        ]

    # ------------------------------------------------------------ calendar

    def when(self, date: str | None = None, at: str | None = None) -> datetime:
        """Parse optional 'YYYY-MM-DD' and 'HH:MM' (24h) into an IST datetime; default is now."""
        now = datetime.now(IST)
        try:
            day = Date.fromisoformat(date) if date else now.date()
        except ValueError:
            raise MetroError(f"date must look like 2026-12-13, got '{date}'") from None
        if at:
            m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", at)
            if not m or int(m[1]) > 23 or int(m[2]) > 59:
                raise MetroError(f"time must be 24-hour HH:MM such as 18:30, got '{at}'")
            return datetime(day.year, day.month, day.day, int(m[1]), int(m[2]), tzinfo=IST)
        if date:
            return datetime(day.year, day.month, day.day, tzinfo=IST)
        return now

    def service_for(self, day: Date) -> str:
        key = day.strftime("%Y%m%d")
        return self.calendar["exceptions"].get(key) or self.calendar["by_weekday"][str(day.weekday())]

    def _data_warning(self, day: Date) -> str | None:
        key = day.strftime("%Y%m%d")
        if not self.meta["valid_from"] <= key <= self.meta["valid_to"]:
            return (
                f"Timetable data covers {self.meta['valid_from']} to {self.meta['valid_to']}; "
                "this date is outside that range, so times may be wrong."
            )
        return None

    # --------------------------------------------------------------- fares

    def fare(self, origin: str, destination: str, when: datetime | None = None) -> dict:
        a, b = self.resolve(origin), self.resolve(destination)
        if a == b:
            raise MetroError("Origin and destination are the same station.")
        token = self.fare_matrix[self.fare_codes[a]][self.fare_codes[b]]
        when = when or datetime.now(IST)
        service = self.service_for(when.date())
        t = when.hour * 3600 + when.minute * 60
        peak = service not in ("sunday", "holiday") and any(s <= t < e for s, e in self.peak_windows)
        discount = SMART_CARD_PEAK_DISCOUNT if peak else SMART_CARD_OFFPEAK_DISCOUNT
        return {
            "from": self.stations[a]["name"],
            "to": self.stations[b]["name"],
            "currency": "INR",
            "token_or_qr": token,
            "smart_card_peak": round(token * (1 - SMART_CARD_PEAK_DISCOUNT), 2),
            "smart_card_offpeak": round(token * (1 - SMART_CARD_OFFPEAK_DISCOUNT), 2),
            "smart_card_at_this_time": round(token * (1 - discount), 2),
            "period_at_this_time": "peak" if peak else "off-peak",
            "checked_for": when.strftime("%Y-%m-%d %H:%M"),
        }

    # ------------------------------------------------------------- routing

    def _towards(self, line: str, a: str, b: str) -> str:
        order = self.lines[line]["stations"]
        return order[-1] if order.index(b) > order.index(a) else order[0]

    def _leg_details(self, line: str, a: str, b: str) -> tuple[int, str]:
        """Ride seconds and boarding platform for a through train from a to b."""
        for p in self.patterns:
            if p["line"] == line and a in p["stops"] and b in p["stops"]:
                i, j = p["stops"].index(a), p["stops"].index(b)
                if i < j:
                    return p["arrive"][j] - p["depart"][i], p["platforms"][i]
        raise MetroError(f"No train runs from {a} to {b} on {line}.")

    def route(self, origin: str, destination: str) -> dict:
        a, b = self.resolve(origin), self.resolve(destination)
        if a == b:
            raise MetroError("Origin and destination are the same station.")

        best: dict[tuple[str, str], int] = {}
        prev: dict[tuple[str, str], tuple[str, str] | None] = {}
        heap = [(0, (a, line), None) for line in self.stations[a]["lines"]]
        end = None
        while heap:
            cost, node, came = heapq.heappop(heap)
            if node in best:
                continue
            best[node], prev[node] = cost, came
            if node[0] == b:
                end = node
                break
            for nxt, w in self._graph[node]:
                if nxt not in best:
                    heapq.heappush(heap, (cost + w, nxt, node))
        if end is None:
            raise MetroError("These two stations are not connected by the metro.")

        path = []
        node = end
        while node:
            path.append(node)
            node = prev[node]
        path.reverse()

        legs, ride_total = [], 0
        start = 0
        for i in range(1, len(path) + 1):
            if i == len(path) or path[i][1] != path[start][1]:
                line = path[start][1]
                codes = [c for c, _ in path[start:i]]
                if len(codes) > 1:
                    seconds, platform = self._leg_details(line, codes[0], codes[-1])
                    ride_total += seconds
                    legs.append(
                        {
                            "line": self.lines[line]["name"],
                            "board_at": self.stations[codes[0]]["name"],
                            "towards": self.stations[self._towards(line, codes[0], codes[-1])]["name"],
                            "platform": platform,
                            "get_off_at": self.stations[codes[-1]]["name"],
                            "stops": len(codes) - 1,
                            "ride_minutes": round(seconds / 60),
                            "stations": [self.stations[c]["name"] for c in codes],
                            "_line": line,
                            "_from": codes[0],
                            "_to": codes[-1],
                        }
                    )
                start = i
        changes = len(legs) - 1
        return {
            "from": self.stations[a]["name"],
            "to": self.stations[b]["name"],
            "interchanges": [leg["board_at"] for leg in legs[1:]],
            "total_stops": sum(leg["stops"] for leg in legs),
            "estimated_minutes": round((ride_total + changes * TRANSFER_SECONDS) / 60),
            "legs": legs,
        }

    # ----------------------------------------------------------- timetable

    def departures(
        self,
        station: str,
        when: datetime,
        towards: str | None = None,
        line: str | None = None,
        limit: int = 5,
    ) -> list[dict]:
        code = self.resolve(station)
        target = self.resolve(towards) if towards else None
        if target == code:
            raise MetroError("'towards' must be a different station.")
        t = when.hour * 3600 + when.minute * 60 + when.second
        found = []
        # Yesterday's timetable still matters just after midnight; tomorrow's is
        # used when today's trains have run out (rendered as "(+1 day)").
        day0 = when.date()
        days = [(day0 - timedelta(days=1), -86400), (day0, 0), (day0 + timedelta(days=1), 86400)]
        for day, shift in days:
            for start, pi in self.services.get(self.service_for(day), []):
                p = self.patterns[pi]
                if (line and p["line"] != line) or code not in p["stops"]:
                    continue
                i = p["stops"].index(code)
                if i == len(p["stops"]) - 1:
                    continue  # train terminates here
                if target and target not in p["stops"][i + 1 :]:
                    continue
                dep = start + p["depart"][i] + shift
                if dep >= t:
                    found.append((dep, p, i))
        found.sort(key=lambda x: x[0])
        return [
            {
                "departs": _hhmm(dep % 86400 if dep < 86400 else dep),
                "in_minutes": (dep - t) // 60,
                "line": self.lines[p["line"]]["name"],
                "towards": p["headsign"],
                "platform": p["platforms"][i],
            }
            for dep, p, i in found[:limit]
        ]

    def first_last(self, station: str, day: Date) -> dict:
        code = self.resolve(station)
        service = self.service_for(day)
        groups: dict[tuple[str, int], list[tuple[int, dict, int]]] = {}
        for start, pi in self.services.get(service, []):
            p = self.patterns[pi]
            if code in p["stops"]:
                i = p["stops"].index(code)
                if i < len(p["stops"]) - 1:
                    groups.setdefault((p["line"], p["direction"]), []).append((start + p["depart"][i], p, i))
        if not groups:
            raise MetroError(f"No trains found at {self.stations[code]['name']} on {day}.")
        out = []
        for (line, _), deps in sorted(groups.items()):
            deps.sort(key=lambda x: x[0])
            order = self.lines[line]["stations"]
            terminal = order[-1] if deps[0][1]["direction"] == 1 else order[0]
            out.append(
                {
                    "line": self.lines[line]["name"],
                    "direction": f"towards {self.stations[terminal]['name']}",
                    "platform": deps[0][1]["platforms"][deps[0][2]],
                    "first_train": _hhmm(deps[0][0]),
                    "last_train": _hhmm(deps[-1][0]),
                    "last_train_goes_to": deps[-1][1]["headsign"],
                    "trains_in_day": len(deps),
                }
            )
        return {
            "station": self.stations[code]["name"],
            "date": day.isoformat(),
            "timetable": service,
            "directions": out,
            "warning": self._data_warning(day),
        }

    # ---------------------------------------------------------- combined

    def journey(self, origin: str, destination: str, when: datetime) -> dict:
        plan = self.route(origin, destination)
        first = plan["legs"][0]
        plan["next_departures"] = self.departures(
            first["_from"], when, towards=first["_to"], line=first["_line"], limit=3
        )
        for leg in plan["legs"]:
            for k in ("_line", "_from", "_to"):
                leg.pop(k)
        plan["fare"] = self.fare(origin, destination, when)
        plan["checked_for"] = when.strftime("%Y-%m-%d %H:%M")
        plan["notes"] = [
            f"Each interchange is counted as {TRANSFER_SECONDS // 60} minutes (walk plus wait).",
            self.meta["note"],
        ]
        if not plan["next_departures"]:
            plan["notes"].insert(0, "No more trains from the origin on this service day.")
        if w := self._data_warning(when.date()):
            plan["notes"].insert(0, w)
        return plan

    def line_list(self) -> list[dict]:
        return [
            {
                "id": lid,
                "name": line["name"],
                "color": line["color"],
                "from": self.stations[line["stations"][0]]["name"],
                "to": self.stations[line["stations"][-1]]["name"],
                "station_count": len(line["stations"]),
                "stations": [self.stations[c]["name"] for c in line["stations"]],
            }
            for lid, line in self.lines.items()
        ]
