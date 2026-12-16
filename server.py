"""Namma Metro MCP server: routes, fares and timetables for Bengaluru's metro.

Run:  python server.py            (stdio, for Claude Desktop / Cursor / Claude Code)
"""

from __future__ import annotations

import functools

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from metro import Metro, MetroError

metro = Metro()
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

mcp = MCPServer(
    "namma-metro",
    instructions=(
        "Routes, fares and timetables for Namma Metro (Bengaluru). Station arguments accept "
        "everyday names such as 'Majestic', 'MG Road', 'KR Puram' or 'Silk Board'. "
        "Times are IST, 24-hour HH:MM; dates are YYYY-MM-DD; both default to now. "
        "Data is an unofficial timetable: say times are approximate when you quote them."
    ),
)


def tool(fn):
    """Register a read-only tool whose MetroError messages reach the model.

    The SDK hides the text of ordinary exceptions; only ToolError is passed on,
    and "which station did you mean?" is exactly what the model needs to read.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except MetroError as exc:
            raise ToolError(str(exc)) from exc

    return mcp.tool(annotations=READ_ONLY)(wrapper)


@tool
def plan_journey(origin: str, destination: str, depart_at: str | None = None, date: str | None = None) -> dict:
    """Plan a metro trip between two stations.

    Returns each leg (line, direction, platform, where to change), total time,
    the next trains from the origin and the fare. Use this for "how do I get
    from X to Y" questions.

    Args:
        origin: Starting station name or code, e.g. "Indiranagar".
        destination: Ending station name or code, e.g. "Electronic City".
        depart_at: Departure time as 24-hour HH:MM in IST. Defaults to now.
        date: Travel date as YYYY-MM-DD. Defaults to today.
    """
    return metro.journey(origin, destination, metro.when(date, depart_at))


@tool
def get_fare(origin: str, destination: str, at: str | None = None, date: str | None = None) -> dict:
    """Get the fare between two stations: token/QR price and smart card price.

    Smart cards get 5% off in peak hours and 10% off otherwise, so the time
    matters; it defaults to now.

    Args:
        origin: Starting station name or code.
        destination: Ending station name or code.
        at: Entry time as 24-hour HH:MM in IST. Defaults to now.
        date: Travel date as YYYY-MM-DD. Defaults to today.
    """
    return metro.fare(origin, destination, metro.when(date, at))


@tool
def next_trains(
    station: str,
    towards: str | None = None,
    at: str | None = None,
    date: str | None = None,
    limit: int = 5,
) -> dict:
    """List the next scheduled trains leaving a station.

    Args:
        station: Station name or code.
        towards: Only trains that reach this station (any stop further along, not just the terminal).
        at: Start time as 24-hour HH:MM in IST. Defaults to now.
        date: Date as YYYY-MM-DD. Defaults to today.
        limit: How many trains to return (1-20).
    """
    when = metro.when(date, at)
    trains = metro.departures(station, when, towards=towards, limit=max(1, min(limit, 20)))
    return {
        "station": metro.stations[metro.resolve(station)]["name"],
        "from_time": when.strftime("%Y-%m-%d %H:%M"),
        "trains": trains,
        "note": (
            "No more trains on this service day." if not trains
            else "No more trains today; these are the next trains, on the following day."
            if all("(+1 day)" in t["departs"] for t in trains)
            else metro.meta["note"]
        ),
    }


@tool
def first_and_last_trains(station: str, date: str | None = None) -> dict:
    """Get the first and last train from a station in each direction for a day.

    Timetables differ on Mondays, Sundays and holidays (2nd and 4th Saturdays
    count as holidays), so pass the date when the user names one.

    Args:
        station: Station name or code.
        date: Date as YYYY-MM-DD. Defaults to today.
    """
    return metro.first_last(station, metro.when(date).date())


@tool
def search_stations(query: str, limit: int = 5) -> list[dict]:
    """Find stations by partial or misspelt name. Returns code, lines and coordinates.

    Args:
        query: Any part of a station name, e.g. "peenya" or "nagar".
        limit: Maximum results (1-20).
    """
    return metro.search(query, max(1, min(limit, 20)))


@tool
def nearest_stations(latitude: float, longitude: float, limit: int = 3) -> list[dict]:
    """Find the metro stations closest to a point, by straight-line distance.

    Args:
        latitude: Latitude in decimal degrees, e.g. 12.9716.
        longitude: Longitude in decimal degrees, e.g. 77.5946.
        limit: Maximum results (1-10).
    """
    return metro.nearest(latitude, longitude, max(1, min(limit, 10)))


@tool
def list_lines() -> dict:
    """List every operational line with its stations in order, plus data version."""
    return {"lines": metro.line_list(), "data": metro.meta}


async def app(scope, receive, send):
    """ASGI entry point for hosting over HTTP (Vercel, or `uvicorn server:app`).

    MCP is served at /mcp (any other path but / works too); / answers a plain
    info message so a browser visit shows something useful.

    Serverless hosts keep nothing between requests and may never send ASGI
    lifespan events, which the SDK's session manager relies on. So each request
    gets a fresh stateless app whose manager is started around that one request.
    Every tool is a quick read-only lookup, so nothing is lost.
    """
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return

    if scope["type"] != "http":
        return

    # Decide GETs by headers, not path: behind Vercel's rewrite the path is /api/index.
    if scope["method"] in ("GET", "HEAD"):
        accept = dict(scope["headers"]).get(b"accept", b"")
        if b"text/event-stream" in accept:
            # An MCP client asking for a standalone SSE stream. A stateless server has
            # nothing to push, and an open stream would hold the function until timeout.
            # The spec allows 405 here; clients carry on with POST.
            status, body = 405, b"Method Not Allowed\n"
        else:
            request_headers = dict(scope["headers"])
            host = request_headers.get(b"host", b"").decode("latin-1")
            proto = request_headers.get(b"x-forwarded-proto", b"")
            proto = proto.decode("latin-1").split(",")[0].strip() or (
                "http" if host.lower().split(":", 1)[0] in ("localhost", "127.0.0.1") else "https"
            )
            if host:
                url = f"{proto}://{host}/mcp"
            else:
                url = "https://nammametromcp.vercel.app/mcp"
            status, body = 200, (
                f"Namma Metro MCP server. Add {url} as a "
                "custom connector in Claude or ChatGPT.\n"
            ).encode()
        headers = [(b"content-type", b"text/plain; charset=utf-8"), (b"allow", b"POST")]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})
        return

    # host="0.0.0.0" keeps the SDK's localhost-only Host check off: this is a public server.
    http_app = mcp.streamable_http_app(host="0.0.0.0", stateless_http=True, json_response=True)
    async with mcp.session_manager.run():
        await http_app({**scope, "path": "/mcp", "raw_path": b"/mcp"}, receive, send)


if __name__ == "__main__":
    mcp.run()
