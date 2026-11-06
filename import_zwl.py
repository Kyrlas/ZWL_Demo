"""Load an SBB Betriebspunkte JSON export and a complete GTFS ZIP into zwl."""
import argparse
import csv
import getpass
import io
import json
import re
from decimal import Decimal
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

import psycopg
from psycopg import sql


def read_points(path):
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(payload, dict):
        payload = payload.get("results")
    if not isinstance(payload, list) or not payload:
        raise ValueError("Expected a nonempty SBB JSON export.")
    for record in payload:
        line = re.sub(r"\D", "", str(record.get("linie") or "")) or None
        bpuic = re.sub(r"\D", "", str(record.get("bpuic") or "")) or None
        raw_km = record.get("km")
        km = Decimal(str(raw_km).replace(",", ".")) if raw_km not in (None, "") else None
        yield line, bpuic, km, record.get("sloid"), json.dumps(record, ensure_ascii=False)


def gtfs_members(archive):
    files = {}
    for member in archive.infolist():
        path = PurePosixPath(member.filename)
        if member.is_dir() or not re.fullmatch(r"[a-z][a-z0-9_]*\.txt", path.name):
            continue
        if path.stem in files:
            raise ValueError(f"Duplicate GTFS table in ZIP: {path.name}")
        files[path.stem] = member
    required = {"routes", "trips", "stops", "stop_times"}
    if required - files.keys() or not ({"calendar", "calendar_dates"} & files.keys()):
        raise ValueError("ZIP is missing required GTFS timetable tables.")
    return files


def load_table(cur, archive, table, member):
    with archive.open(member) as raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        columns = next(reader, [])
        if (not columns or len(set(columns)) != len(columns)
                or any(not column or len(column.encode()) > 63 for column in columns)):
            raise ValueError(f"Invalid GTFS header in {member.filename}")
        target = sql.Identifier("gtfs", table)
        identifiers = [sql.Identifier(column) for column in columns]
        definitions = sql.SQL(", ").join(sql.SQL("{} text").format(col) for col in identifiers)
        cur.execute(sql.SQL("CREATE TABLE {} ({})").format(target, definitions))
        statement = sql.SQL("COPY {} ({}) FROM STDIN").format(
            target, sql.SQL(", ").join(identifiers)
        )
        count = 0
        with cur.copy(statement) as copy:
            for row in reader:
                if not row:
                    continue
                if len(row) != len(columns):
                    raise ValueError(f"{member.filename}, line {reader.line_num}: wrong column count")
                copy.write_row([value if value != "" else None for value in row])
                count += 1
        print(f"gtfs.{table}: {count:,} rows staged", flush=True)


def load(conn, archive, topology_path):
    files = gtfs_members(archive)
    with conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        if cur.fetchone()[0] != "zwl":
            raise ValueError("Connect to the dedicated zwl database.")
        cur.execute("CREATE SCHEMA sbb")
        cur.execute("CREATE SCHEMA gtfs")
        cur.execute("""
            CREATE TABLE sbb.line_points (
                line_no text,
                bpuic text,
                line_km numeric,
                sloid text,
                source_record jsonb NOT NULL
            )
        """)
        with cur.copy("COPY sbb.line_points FROM STDIN") as copy:
            for point in read_points(topology_path):
                copy.write_row(point)
        cur.execute("CREATE INDEX ON sbb.line_points (line_no, line_km)")
        cur.execute("CREATE INDEX ON sbb.line_points (bpuic)")
        for table, member in sorted(files.items()):
            load_table(cur, archive, table, member)
        cur.execute("CREATE INDEX ON gtfs.stop_times (trip_id)")
        cur.execute("CREATE INDEX ON gtfs.stop_times (stop_id)")
        cur.execute("CREATE INDEX ON gtfs.trips (service_id)")
        cur.execute("CREATE INDEX ON gtfs.stops (stop_id)")
        cur.execute("CREATE INDEX ON gtfs.routes (route_id)")
        cur.execute("""
            CREATE TABLE gtfs.import_source (
                gtfs_filename text NOT NULL,
                topology_filename text NOT NULL,
                imported_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        cur.execute("INSERT INTO gtfs.import_source VALUES (%s, %s)",
                    (Path(archive.filename).name, topology_path.name))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", type=Path, required=True)
    parser.add_argument("--gtfs", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument("--user", default="zwl_owner")
    args = parser.parse_args()
    try:
        with ZipFile(args.gtfs) as archive:
            password = getpass.getpass(f"Postgres password for {args.user}: ")
            with psycopg.connect(host=args.host, port=args.port, dbname="zwl",
                                 user=args.user, password=password, connect_timeout=10) as conn:
                load(conn, archive, args.topology)
    except (OSError, ValueError, ArithmeticError, psycopg.Error) as error:
        parser.exit(1, f"Import failed: {error}\n")
    print("Import committed to zwl.")


if __name__ == "__main__":
    main()
