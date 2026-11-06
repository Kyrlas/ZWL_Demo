# ZWL timetable site

The site reads the existing PostgreSQL database named `zwl`. It uses
`sbb.line_points` and the `gtfs` tables created by `import_zwl.py`.
It opens a read-only database session and creates no database objects.

## Run on Windows

Extract the ZIP and open PowerShell in the extracted folder.

```powershell
python -m pip install "psycopg[binary]"
python .\server.py --db-host "<MS-A1-IP>" --db-user zwl_owner
```

Use the same host as in pgAdmin. If it uses a nondefault PostgreSQL port, add
`--db-port <port>`. Enter the database password at the prompt. The web server
binds to localhost. Open http://127.0.0.1:8000 in your browser. This Python
process serves both the page and the API, so keep its terminal open.

## Try the first window

- Line: **500**
- From: **Basel SBB (8500010)**
- To: **Olten (8500218)**
- Service date: **2026-11-05**, if included in the imported feed
- Window: **08:00–09:00**, then **08:30–09:30**

Change the line first, then choose its endpoints. Each option includes the
BPUIC so similarly named operating points are distinguishable. Exact
repetitions of a BPUIC at the same kilometre are collapsed. Points with the
same BPUIC at multiple kilometrages on one line cannot be selected as endpoints.
Reversing the endpoints reverses the axis and the meaning of the direction
filters.

The GTFS service date governs the window. Use times such as `24:15` and
`25:00` to display service after midnight on that operating day. A calendar
day view that combines trips from two operating days is outside this version.
The API uses GTFS calendars, their exceptions, and published rail stop events.
It draws candidate paths by joining successive matched stops, breaking at
unmatched stops and direction reversals. GTFS alone may leave parallel route
assignments ambiguous. Frequency-based departures are not expanded.

Routes made of multiple infrastructure lines are outside this version.
The app caches the GTFS stop catalog for the life of the process. Restart the
local server after replacing the imported data.
