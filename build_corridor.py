"""Export scheduled Basel–Olten ZWL candidates from SBB JSON and Swiss GTFS."""
import argparse
import csv
import io
import json
import re
from collections import defaultdict
from datetime import date
from pathlib import Path
from zipfile import ZipFile


def digits(value):
    return re.sub(r"\D", "", str(value or ""))


def topology(path):
    records = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(records, dict):
        records = records.get("results")
    if not isinstance(records, list):
        raise ValueError("Use the SBB JSON export of Linie (Betriebspunkte).")
    points = {}
    for row in records:
        if digits(row.get("linie")) != "500":
            continue
        point_id = digits(row.get("bpuic"))
        if not point_id or row.get("km") is None:
            continue
        km = float(str(row["km"]).replace(",", "."))
        point = {
            "bpuic": point_id,
            "name": row.get("name_haltestelle_1") or row.get("name_haltestelle")
                    or row.get("name") or row.get("abkuerzung_bahnhof") or point_id,
            "sloid": row.get("sloid"),
            "line_km": km,
        }
        if point_id in points and points[point_id]["line_km"] != km:
            raise ValueError(f"Multiple line-500 kilometre values for {point_id}.")
        points[point_id] = point
    try:
        start = points["8500010"]["line_km"]
        end = points["8500218"]["line_km"]
    except KeyError as exc:
        raise ValueError(f"Line 500 endpoint missing from SBB export: {exc}") from exc
    low, high = sorted((start, end))
    corridor = [p for p in points.values() if low <= p["line_km"] <= high]
    for point in corridor:
        point["distance_m"] = round(abs(point["line_km"] - start) * 1000)
    return sorted(corridor, key=lambda p: p["distance_m"])


def rows(archive, filename, optional=False):
    try:
        member = archive.open(filename)
    except KeyError:
        if optional:
            return
        raise ValueError(f"{filename} is missing from the GTFS ZIP.") from None
    with io.TextIOWrapper(member, encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def active_services(archive, day):
    key = day.strftime("%Y%m%d")
    weekday = ("monday", "tuesday", "wednesday", "thursday",
               "friday", "saturday", "sunday")[day.weekday()]
    active = {
        row["service_id"] for row in rows(archive, "calendar.txt", optional=True)
        if row["start_date"] <= key <= row["end_date"] and row[weekday] == "1"
    }
    for row in rows(archive, "calendar_dates.txt", optional=True):
        if row["date"] != key:
            continue
        if row["exception_type"] == "1":
            active.add(row["service_id"])
        elif row["exception_type"] == "2":
            active.discard(row["service_id"])
    if not active:
        raise ValueError(f"No active GTFS services on {day}. Check the ZIP date coverage.")
    return active


def stop_mapping(archive, points):
    by_sloid = {p["sloid"]: p["bpuic"] for p in points if p["sloid"]}
    ids = {p["bpuic"] for p in points}
    stops = {row["stop_id"]: row for row in rows(archive, "stops.txt")}
    mapping = {}
    for stop_id, stop in stops.items():
        parent = stops.get(stop.get("parent_station")) or stop
        for row in (parent, stop):
            code = digits(row.get("didok"))
            legacy = re.match(r"^(\d{7})(?:$|:)", row["stop_id"])
            candidates = (
                by_sloid.get(row.get("original_stop_id")),
                by_sloid.get(row["stop_id"]),
                code,
                f"85{code.zfill(5)}" if 0 < len(code) <= 5 else None,
                legacy[1] if legacy else None,
            )
            match = next((candidate for candidate in candidates if candidate in ids), None)
            if match:
                mapping[stop_id] = match
                break
    return mapping, stops


def seconds(value):
    parts = [int(part) for part in value.split(":")]
    hours, minutes = parts[:2]
    return hours * 3600 + minutes * 60 + (parts[2] if len(parts) == 3 else 0)


def corridor_runs(trip_rows, mapping, distance):
    run = []
    direction = 0
    for row in trip_rows:
        point_id = mapping.get(row["stop_id"])
        arrival = row["arrival_time"] or row["departure_time"]
        departure = row["departure_time"] or row["arrival_time"]
        if not point_id or not arrival:
            yield run
            run, direction = [], 0
            continue
        event = {
            "bpuic": point_id,
            "stop_sequence": int(row["stop_sequence"]),
            "arrival_s": seconds(arrival),
            "departure_s": seconds(departure),
        }
        if run:
            delta = distance[point_id] - distance[run[-1]["bpuic"]]
            step = (delta > 0) - (delta < 0)
            if direction and step and step != direction:
                yield run
                run, direction = [run[-1]], 0
            direction = step or direction
        run.append(event)
    yield run


def extract(archive, points, day, window_start, window_end):
    active = active_services(archive, day)
    rail_types = {2, *range(100, 118), 300}
    routes = {
        row["route_id"]: row for row in rows(archive, "routes.txt")
        if int(row["route_type"]) in rail_types
    }
    trips = {
        row["trip_id"]: row for row in rows(archive, "trips.txt")
        if row["service_id"] in active and row["route_id"] in routes
    }
    mapping, stops = stop_mapping(archive, points)
    distance = {p["bpuic"]: p["distance_m"] for p in points}
    if not {"8500010", "8500218"} <= set(mapping.values()):
        raise ValueError("Could not match both endpoints in GTFS stops.txt.")
    by_id = {point["bpuic"]: point for point in points}
    for stop_id, point_id in mapping.items():
        if by_id[point_id]["name"] == point_id:
            stop = stops[stop_id]
            parent = stops.get(stop.get("parent_station")) or stop
            by_id[point_id]["name"] = parent["stop_name"]

    # Identify candidates first, then read their complete stop sequences.
    hits = defaultdict(set)
    for row in rows(archive, "stop_times.txt"):
        point_id = mapping.get(row["stop_id"])
        if point_id and row["trip_id"] in trips:
            hits[row["trip_id"]].add(point_id)
    sequences = {trip_id: [] for trip_id, ids in hits.items() if len(ids) >= 2}
    for row in rows(archive, "stop_times.txt"):
        sequence = sequences.get(row["trip_id"])
        if sequence is not None:
            sequence.append(row)

    result = []
    for trip_id, sequence in sequences.items():
        trip = trips[trip_id]
        route = routes[trip["route_id"]]
        sequence.sort(key=lambda row: int(row["stop_sequence"]))
        for events in corridor_runs(sequence, mapping, distance):
            if len(events) < 2 or events[0]["bpuic"] == events[-1]["bpuic"]:
                continue
            if events[0]["arrival_s"] >= window_end or events[-1]["departure_s"] <= window_start:
                continue
            result.append({
                "trip_id": trip_id,
                "train_number": trip.get("trip_short_name") or None,
                "service": route.get("route_short_name"),
                "headsign": trip.get("trip_headsign"),
                "route_status": "candidate_unverified",
                "events": events,
            })
    return sorted(result, key=lambda run: (run["events"][0]["arrival_s"], run["trip_id"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", required=True, type=Path)
    parser.add_argument("--gtfs", required=True, type=Path)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--from", dest="start", default="08:00")
    parser.add_argument("--to", dest="end", default="09:00")
    parser.add_argument("--output", default=Path("basel-olten.json"), type=Path)
    args = parser.parse_args()
    try:
        if not all(re.fullmatch(r"\d{1,2}:[0-5]\d", value) for value in (args.start, args.end)):
            raise ValueError("Use HH:MM for --from and --to.")
        start, end = seconds(args.start), seconds(args.end)
        if start >= end:
            raise ValueError("--to must be later than --from on the same service-day clock.")
        points = topology(args.topology)
        with ZipFile(args.gtfs) as archive:
            trains = extract(archive, points, args.date, start, end)
        data = {
            "corridor": "basel-olten",
            "service_date": args.date.isoformat(),
            "timezone": "Europe/Zurich",
            "window": {"start_s": start, "end_s": end},
            "gtfs_file": args.gtfs.name,
            "points": points,
            "trains": trains,
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    print(f"{args.output}: {len(points)} operating points, {len(trains)} candidate train paths")


if __name__ == "__main__":
    main()
