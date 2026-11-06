import argparse
import getpass
import json
import os
import re
from collections import defaultdict
from datetime import date
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent
CONNECTION = {}

POINTS_SQL = """
SELECT DISTINCT ON (bpuic, line_km)
       bpuic, line_km, sloid,
       coalesce(nullif(source_record->>'bezeichnung', ''),
                nullif(source_record->>'bezeichnung_offiziell', ''), bpuic) AS name
FROM sbb.line_points
WHERE line_no = %s AND bpuic IS NOT NULL AND line_km IS NOT NULL
ORDER BY bpuic, line_km, name, sloid
"""

TRAINS_SQL = """
WITH stop_map AS (
    SELECT * FROM unnest(%(stop_ids)s::text[], %(point_ids)s::text[])
    AS m(stop_id, bpuic)
), candidates AS MATERIALIZED (
    SELECT st.trip_id
    FROM stop_map m JOIN gtfs.stop_times st ON st.stop_id = m.stop_id
    GROUP BY st.trip_id
    HAVING count(DISTINCT m.bpuic) >= 2
), active AS MATERIALIZED (
    {service_sql}
), rail AS MATERIALIZED (
    SELECT t.trip_id, to_jsonb(t)->>'trip_short_name' AS train_number,
           to_jsonb(t)->>'trip_headsign' AS headsign,
           to_jsonb(r)->>'route_short_name' AS service
    FROM candidates c
    JOIN gtfs.trips t USING (trip_id)
    JOIN active a USING (service_id)
    JOIN gtfs.routes r USING (route_id)
    WHERE r.route_type = ANY (%(rail_types)s)
)
SELECT rail.*, m.bpuic, st.stop_sequence::integer AS stop_sequence,
       st.arrival_time, st.departure_time
FROM rail
JOIN gtfs.stop_times st USING (trip_id)
LEFT JOIN stop_map m ON m.stop_id = st.stop_id
ORDER BY rail.trip_id, st.stop_sequence::integer
"""

RAIL_TYPES = [str(n) for n in (2, *range(100, 118), 300)]


def connect():
    return psycopg.connect(**CONNECTION, row_factory=dict_row, options="-c default_transaction_read_only=on")


@lru_cache(maxsize=1)
def stop_catalog():
    with connect() as db:
        rows = db.execute("""
            SELECT stop_id, parent_station, to_jsonb(s)->>'didok' AS didok,
                   to_jsonb(s)->>'original_stop_id' AS original_stop_id
            FROM gtfs.stops s
        """)
        return {row["stop_id"]: row for row in rows}


def stop_map(points):
    by_id = defaultdict(list)
    for p in points:
        by_id[p["bpuic"]].append(p)
    unique = {key: rows[0] for key, rows in by_id.items() if len(rows) == 1}
    aliases = {p["sloid"]: key for key, p in unique.items() if p["sloid"]}
    stops = stop_catalog()
    matches = {}
    for stop_id, stop in stops.items():
        for row in (stops.get(stop["parent_station"]) or stop, stop):
            code = re.sub(r"\D", "", row["didok"] or "")
            legacy = re.match(r"^(\d{7})(?:$|:)", row["stop_id"])
            candidates = (aliases.get(row["original_stop_id"]), aliases.get(row["stop_id"]),
                          code, "85" + code.zfill(5) if 0 < len(code) <= 5 else None,
                          legacy[1] if legacy else None)
            match = next((key for key in candidates if key in unique), None)
            if match:
                matches[stop_id] = match
                break
    return matches, unique


def service_sql(db, day):
    row = db.execute("""
        SELECT to_regclass('gtfs.calendar') IS NOT NULL AS calendar,
               to_regclass('gtfs.calendar_dates') IS NOT NULL AS exceptions
    """).fetchone()
    weekday = ("monday", "tuesday", "wednesday", "thursday",
               "friday", "saturday", "sunday")[day.weekday()]
    base = (f"SELECT service_id FROM gtfs.calendar WHERE {weekday} = '1' "
            "AND %(day)s BETWEEN start_date AND end_date") if row["calendar"] else (
                "SELECT NULL::text AS service_id WHERE false")
    if row["exceptions"]:
        base = f"""({base}
          UNION SELECT service_id FROM gtfs.calendar_dates
          WHERE date = %(day)s AND exception_type = '1')
          EXCEPT SELECT service_id FROM gtfs.calendar_dates
          WHERE date = %(day)s AND exception_type = '2'"""
    return base


def clock(value):
    if not re.fullmatch(r"\d{1,3}:[0-5]\d(?::[0-5]\d)?", value or ""):
        raise ValueError("Use HH:MM or HH:MM:SS, e.g. 08:00 or 25:30.")
    h, m, *s = map(int, value.split(":"))
    return h * 3600 + m * 60 + (s[0] if s else 0)


def chart_paths(rows, positions, section_end, start, end):
    runs = []
    events = []
    current = None
    direction = 0

    def finish():
        if len(events) < 2:
            return
        visible = False
        for a, b in zip(events, events[1:]):
            xa, xb = a["distance_m"], b["distance_m"]
            if xa == xb:
                continue
            lo, hi = sorted((-xa / (xb - xa), (section_end - xa) / (xb - xa)))
            lo, hi = max(0, lo), min(1, hi)
            duration = b["arrival_s"] - a["departure_s"]
            if lo < hi and a["departure_s"] + duration * lo < end and a["departure_s"] + duration * hi > start:
                visible = True
                break
        visible = visible or any(
            0 <= e["distance_m"] <= section_end and e["arrival_s"] < end
            and e["departure_s"] > start and e["departure_s"] > e["arrival_s"]
            for e in events
        )
        if visible and direction:
            runs.append({**current, "direction": direction, "events": events})

    for row in rows:
        if current is None or current["trip_id"] != row["trip_id"]:
            finish()
            events, direction = [], 0
            current = {key: row[key] for key in ("trip_id", "train_number", "service", "headsign")}
        arrival = row["arrival_time"] or row["departure_time"]
        departure = row["departure_time"] or arrival
        if row["bpuic"] not in positions or not arrival:
            finish()
            events, direction = [], 0
            continue
        px = positions[row["bpuic"]]
        event = {"bpuic": row["bpuic"], "distance_m": px,
                 "arrival_s": clock(arrival), "departure_s": clock(departure)}
        if events:
            delta = px - events[-1]["distance_m"]
            step = (delta > 0) - (delta < 0)
            if step and direction and step != direction:
                finish()
                events = [events[-1]]
            direction = step or direction
        events.append(event)
    finish()
    return runs


def line_points(db, line):
    return db.execute(POINTS_SQL, (line,)).fetchall()


def window(params):
    line, first, last = (params[key] for key in ("line", "first", "last"))
    day = date.fromisoformat(params["date"])
    start, end = clock(params["start"]), clock(params["end"])
    if not 0 < end - start <= 86400:
        raise ValueError("The window must be greater than zero and at most 24 hours.")
    with connect() as db:
        points = line_points(db, line)
        matches, unique = stop_map(points)
        if first not in unique or last not in unique:
            raise ValueError("Choose two operating points with unique positions on this line.")
        a, b = unique[first]["line_km"], unique[last]["line_km"]
        if a == b:
            raise ValueError("Choose endpoints with different kilometre values.")
        sign = 1 if b > a else -1
        positions = {key: float((p["line_km"] - a) * 1000 * sign) for key, p in unique.items()}
        length = positions[last]
        axis = [{"bpuic": p["bpuic"], "name": p["name"],
                 "distance_m": float((p["line_km"] - a) * 1000 * sign)}
                for p in points if min(a, b) <= p["line_km"] <= max(a, b)]
        axis.sort(key=lambda p: p["distance_m"])
        query = TRAINS_SQL.format(service_sql=service_sql(db, day))
        # A named cursor keeps the returned timetable rows streamed.
        with db.cursor(name="zwl_window") as cur:
            cur.execute(query, {"day": day.strftime("%Y%m%d"), "stop_ids": list(matches),
                                "point_ids": list(matches.values()), "rail_types": RAIL_TYPES})
            trains = chart_paths(cur, positions, length, start, end)
    return {"points": axis, "trains": trains, "start_s": start, "end_s": end, "distance_m": length}


class Handler(BaseHTTPRequestHandler):
    def send(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def json(self, data, status=200):
        self.send(json.dumps(data).encode(), "application/json; charset=utf-8", status)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ("/", "/app.js"):
            file = "index.html" if url.path == "/" else "app.js"
            mime = "text/html" if url.path == "/" else "text/javascript"
            self.send((ROOT / file).read_bytes(), mime + "; charset=utf-8")
            return
        params = {key: values[0] for key, values in parse_qs(url.query).items()}
        try:
            if url.path == "/api/window":
                self.json(window(params))
            elif url.path == "/api/lines":
                with connect() as db:
                    self.json(db.execute("""
                        SELECT line_no, max(source_record->>'linienname') AS name
                        FROM sbb.line_points WHERE line_no IS NOT NULL
                        GROUP BY line_no ORDER BY line_no::numeric
                    """).fetchall())
            elif url.path == "/api/points":
                with connect() as db:
                    rows = line_points(db, params["line"])
                self.json([dict(p, line_km=float(p["line_km"])) for p in rows])
            else:
                self.json({"error": "Unknown endpoint."}, 404)
        except (KeyError, ValueError) as exc:
            self.json({"error": str(exc)}, 400)
        except psycopg.Error as exc:
            self.log_error("%s", exc)
            self.json({"error": "Database query failed. See the Python terminal."}, 500)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-host", required=True)
    parser.add_argument("--db-port", type=int, default=5432)
    parser.add_argument("--db-user", default="zwl_owner")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    CONNECTION.update(host=args.db_host, port=args.db_port, dbname="zwl",
                      user=args.db_user, connect_timeout=8,
                      password=os.environ.get("PGPASSWORD") or getpass.getpass("Postgres password: "))
    with connect() as db:
        db.execute("SELECT 1")
    print(f"Open http://127.0.0.1:{args.port}", flush=True)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
