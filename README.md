# HVVMap

Live and schedule-based HVV transit data (U-Bahn, S-Bahn, AKN, ferry) for
Hamburg, shown on a web map.

## Architecture

Three independent deployables sharing one Python package (`hvv_map`) and
one Redis instance:

- **fetcher** (`hvv_map.fetcher`) - background loop polling the HVV GTI API
  (`getAnnouncements`, `listLines`, `listStations`, `departureList`,
  `departureCourse`), respecting its 1 req/s rate limit. Writes to Redis:
  `hvv:disruptions`, `hvv:departures:*`, `hvv:trips:courses`,
  `hvv:courses:log`, `hvv:stations`, `hvv:sublines`. A second thread (`hvv_map.trip_positions`) computes the
  vehicle positions once per second from that data and writes
  `hvv:positions_gtilive`. A third thread (`hvv_map.ais`) polls the HADAG
  ferries' AIS positions (Open Waters API, by MMSI) into `hvv:ais:hadag`; it
  does nothing without `AIS_TOKEN`. Needs GTI credentials, no web-facing port.
- **api** (`hvv_map.api`) - FastAPI app serving all of the above under
  `/api/hvv/live/*` and `/api/hvv/gtilive/*`, plus a
  background vector basemap (a single `.mbtiles` file) and the static
  frontend. Needs only Redis, no GTI credentials, no GTFS feed.

Supporting modules (all under `src/hvv_map/`):

| Module | Purpose |
|---|---|
| `gti_client.py` | GTI API HTTP client (signing, credentials) |
| `redis_client.py` | shared Redis connection helper |
| `lines.py` / `stations.py` | GTI line/station reference data |
| `departures.py` / `departures_live.py` | planned (`hvv:departures:by_service`) and live (`hvv:departures:live`) departure snapshots |
| `trip_courses.py` | `departureCourse` per running trip (`hvv:trips:courses`) |
| `trips.py` | trip table: planned trips compared with live departures and courses |
| `trip_position.py` | locates a trip at a stop or between two stops at a given time |
| `trip_positions.py` | builds `hvv:positions_gtilive` from the trip table, once per second |
| `gti_shapes.py` / `gtilive_geojson.py` | track geometry per subline (SQLite) and the `gtilive` lines/stops layers |
| `geometry.py` | distance helpers for walking along a polyline |
| `announcement_categories.py` | our own SPERRUNG/BARRIEREFREIHEIT/SONSTIGE classification per announcement - dependency-free (stdlib only), importable by both the fetcher and the API server |
| `disruptions.py` | builds `hvv:disruptions` from a `getAnnouncements` response, using `announcement_categories.py` for classification |
| `ais.py` | HADAG ferry positions from the Open Waters AIS API (`hvv:ais:hadag`), independent of the GTI data |
| `gtfs_schedule.py` | parses a static GTFS feed into an in-memory schedule |
| `gtfs_tracks.py` | cuts rail hops without a GTI track from the GTFS shapes |
| `osm_tracks.py` | imports the OSM tracks of the transitfeeds-de track build; they win over GTI segments |
| `osm_active.py` | OSM platform-pair tracks trains currently run on, for the lines layer |

## Development

No `requirements.txt` - dependencies live in `pyproject.toml`, grouped into
optional extras so each deployable only pulls in what it needs (`fetcher`
needs `requests`, `api` needs nothing beyond `redis`/
`fastapi`+`uvicorn`). Pick the extras you need, comma-separated, no spaces:

```
pip install -e ".[fetcher,api,dev]"
```

(`dev` adds `pytest`/`ruff`/`httpx2` for running the tests below; skip it in
production images.)

Run the GTI fetcher:
```
GTI_USER=... GTI_HMAC_SECRET=... hvvmap-fetcher
```
(or via `credentials.json`, see `hvv_map.gti_client`)

`GTI_SHAPES_DB_PATH` defaults to a bare relative filename, resolved against
whatever directory a command happens to run in - if you invoke `hvvmap-*`
commands from outside a container (own venv, not `docker exec`), set it to
an absolute path once in your shell profile, or every run from a different
directory silently creates a fresh, empty database instead of using the
real one:
```
export GTI_SHAPES_DB_PATH=/absolute/path/to/gti_shapes.db
```

The fetcher also archives every departureList and departureCourse answer in
`gti_live.sqlite` next to that database (tables `departures`, `courses`,
`queries`, the format of ubahnkarte's `live.sqlite`), kept for
`GTI_ARCHIVE_KEEP_DAYS` operating days (default 4). `GTI_ARCHIVE_DB_PATH`
sets another file; an empty value turns the archive off.

`scripts/archive_day.sh DB DEST [YYYY-MM-DD]` keeps a finished operating day
(default yesterday) beyond that: it copies the archive with `VACUUM INTO`,
deletes the other days, checks the copy and packs it as
`DEST/gti_live_YYYY-MM-DD.sqlite.zst` (zstd -19, long window; unpack with
`zstd -d --long=27`). Needs `sqlite3` and `zstd` on the host. Run it after the
day ends at 03:00, e.g. by cron at 04:40:
```
40 4 * * * /path/to/HVVMap/scripts/archive_day.sh /path/to/gti_live.sqlite /path/to/archive >> /path/to/archive/archive.log 2>&1
```

`HVV_WING_LINES` (default `S1`) lists the lines with wing-train pairing
(coupled parts drawn as one train); an empty value turns it off, so every
part is drawn on its own and stacked with the others.

The fetcher's track step reads a static GTFS feed from `GTFS_DIR`, default
`data/gtfs`, relative like `GTI_SHAPES_DB_PATH` above - same caveat about the
current working directory applies. It takes the newest
`hamburg_gtfs_YYYYMMDD.zip` there (the DELFI extract the daily job of
transitfeeds-de stores, prefix set by `GTFS_PREFIX`), else an unzipped feed
(`routes.txt`, `trips.txt`, `stop_times.txt`, `stops.txt`, `shapes.txt`).

Run the API:
```
REDIS_HOST=127.0.0.1 uvicorn hvv_map.api:app --reload
```

Run the tests:
```
pytest
```
Tests default to `REDIS_DB=15` (see `tests/conftest.py`) so they never
touch production data on a shared Redis instance.

### First run

`hvv:stations` (needed to resolve disruption coordinates) self-heals within
`REFERENCE_REBUILD_INTERVAL` (30 min by default) of a fresh start -
`finish_reference_rebuild()` persists it as a side effect of station data it
already fetches. If you don't want to wait, run once manually:

```
hvvmap-stations
```

Everything else self-starts too: `hvv:announcements`/`hvv:disruptions`,
the departure snapshots and `hvv:positions_gtilive` begin populating within
the fetcher's first few loop cycles; the positions fill in as the trip
courses and subline tracks arrive. The GTFS layers need no such warm-up -
they're built directly from the static feed on first run.

### One-off CLI commands

- `hvvmap-stations` - immediate `hvv:stations` refresh instead of waiting
  for the fetcher's next automatic one (every 6 h); safe to re-run any time
- `hvvmap-lines` - a lookup tool for line names/ids (`hvvmap-lines A1`
  filters by name); not read by the running system, purely diagnostic
- `hvvmap-fetch-announcements` - one-shot fetch for manual inspection via
  `redis-cli`
- `hvvmap-ais` - one AIS request for the HADAG fleet (needs `AIS_TOKEN`),
  prints the number of vessels found

## Frontend

`static/` ships map pages built on MapLibre GL JS, all served by the same
`api.py`:

- `maplibre_map_hvv_gtilive.html` - all modes; this is the public map, also
  served at `/`. The checkbox "AIS" (off by default) adds the HADAG ferries' AIS positions
  (`maplibre_map_hvv_ais.js`, `/api/hvv/ais/hadag.geojson`): a hull icon per
  vessel, green while under way, pale green for up to 5 min after it stopped or
  was made fast (`HALTED_SECONDS` in `ais.py`) and grey while moored; the page option
  `ais` overrides, by default it is on for pages with ferries. It is
  independent of the GTI ferries. While the layer is visible, "AIS: Open
  Waters" is added to the map attribution. For moving vessels whose last
  message is 20 s to 10 min old, a thin dashed line with a hollow end point
  shows the dead-reckoned position now (course and speed over ground); it
  fades with the age of the message.
  The checkbox "OpenRailwayMap" (off by default, `maplibre_map_hvv_rail.js`)
  draws the OpenRailwayMap standard style from `/api/vector/overlay/*` above
  the basemap roads and street names, below its place names and the live
  layers, and hides the
  basemap's own railway lines meanwhile. The U-Bahn, S-Bahn, AKN and Regio
  modes then draw no lines of their own, only their moving vehicles and
  stops; ferry and replacement bus lines stay as they are. The data is OpenRailwayMap's, not the
  HVV's. It only appears if an overlay file is mounted; the page option `rail`
  overrides, by default the checkbox is offered. While visible, "OpenRailwayMap" is added to
  the map attribution.
  The checkbox "Luftbild" (off by default, `maplibre_map_hvv_aerial.js`) shows
  the leaf-on orthophotos of the LGV Hamburg (WMS `wms_dop_zeitreihe_belaubt`,
  newest year) from zoom 15, above the basemap roads and rails, below its
  place names and the live layers. Outside Hamburg the tiles are transparent,
  so the basemap shows through. The page option `aerial` overrides, by default
  the checkbox is offered. While visible, "Luftbild: LGV Hamburg, dl-de/by-2.0"
  is added to the map attribution.
  Segments without a stored track are drawn as dashed straight lines.
- `maplibre_map_hvv_ubahn.html` - the same page restricted to the U-Bahn and
  the `gtilive` source, centered on Betriebshof Barmbek, with U1-U4
  toggleable individually and a `#` toggle for the unit numbers below the
  vehicle icons (off by default); also served at `/ubahn`.
  Page options are set via `window.HVV_PAGE_CONFIG` (see
  `maplibre_map_hvv_base.js`).
- `maplibre_map_hvv_sbahn.html` - the same for the S-Bahn: `gtilive` only,
  centered on Hamburg Hbf, S1-S7 toggleable individually, destination labels
  on, no unit numbers; also served at `/sbahn`.

The Leaflet pages were removed; the last state with them is tagged
`legacy-leaflet-vehiclemap` (`git checkout legacy-leaflet-vehiclemap`, or
`git show legacy-leaflet-vehiclemap:static/leaflet_map_hvv_live.html`).

`index.html` (under `/static/`) is an overview for developers linking to the
maps, the debug pages below and the API docs; it is not the start page.

Debug pages (`noindex`, only linked from `index.html`):

- `dev_trips.html` - the trip table behind the map (`/api/hvv/live/trips.json`):
  planned trips with status, live ids, courses and vehicles.
- `dev_trips_departures.html` - planned against live departures per line or
  station, paired with the rules of `departure_pairing.js`, with the known
  courses of each trip and wing trains. Stops seen live earlier stay marked
  (`/api/hvv/live/confirmed-stops.json`, kept 3 h after a trip was last seen).
- `dev_gtilive_map.html` - gti-live lines and stops with debug properties.
- `dev_courses.html` - all `departureCourse` calls (trip courses, subline
  tracks, `hvvmap-course`) from the Redis log `hvv:courses:log` (last 5000
  calls), coverage and age of the trip course cache per line, and the
  persistent subline track log (SQLite).
- `dev_announcements.html`, see below.

`dev_announcements.html` fetches `/api/hvv/live/announcements.json` and lists every
raw announcement with its full fields (locations, validities, links, etc.),
collapsible per entry (state kept in `localStorage`) with text search and
filters by `reason`/`planned`/`broadcastRelevant` - for spotting patterns
while refining `disruptions.py`'s filtering logic. It also fetches
`/api/hvv/live/announcement-categories.json` and shows our own
SPERRUNG/BARRIEREFREIHEIT/SONSTIGE classification per announcement,
filterable the same way - rendered as a visually distinct, filled badge
labeled "eigene Kategorie" so it's never mistaken for an HVV API field.

## Docker

Two images, two Dockerfiles:

```
docker build -f Dockerfile.fetcher -t hvvmap-fetcher .
docker build -f Dockerfile.api -t hvvmap-api .
```

The **api** image expects, copied in at build time:
- `static/` - the frontend (HTML/JS/CSS, PWA manifests, icons)
- `fonts/` - vector-tile glyphs (only the font stacks the style actually
  uses, see the style's `text-font` entries)
- `positron_style.json` - the MapLibre style (`{name}_style.json` naming;
  referenced as `/api/vector/style/{name}.json`); railways in tunnels are
  drawn as thin dashed lines (`railway_tunnel`, `railway_minor_tunnel`)
- `openrailwaymap_style.json` - style of the optional OpenRailwayMap overlay

and, mounted as a volume at runtime:
- any single `*.mbtiles` file under `/osm/` - filename doesn't matter, the
  API picks up whatever's there
- optionally a single `*.mbtiles` file under `/overlays/`, built with
  OpenRailwayMap-vector from the sources `openrailwaymap_style.json` uses
  (`high`, `openrailwaymap_low`, `openrailwaymap_standard`,
  `standard_railway_line_low`, `standard_railway_text_stations_low`,
  `standard_railway_text_stations_med`).
  Without it the frontend simply offers no OpenRailwayMap toggle.

The **fetcher** image reads a static GTFS feed from `GTFS_DIR` if there is one
(the newest DELFI extract `hamburg_gtfs_*.zip`, else an unzipped feed): rail
hops GTI delivers no track for are then cut from the GTFS shapes
(`gtfs_tracks.py`). A new extract is picked up by itself. Without a feed this
step is skipped.

OSM tracks (optional): `tracks.json` of the track build in
[transitfeeds-de](https://github.com/jaluebbe/transitfeeds-de) (`tracks/build.sh`,
one track per platform pair along the OSM tracks, so far U-Bahn) is imported with
`python -m hvv_map.osm_tracks /code/data/tracks.json` into the table
`gti_shapes.db`: `osm_segments` per station pair (one regular track per
direction, for lines), `osm_platform_segments` per platform pair (special routes included)
and `osm_platforms` with the stop point of each platform (shown from zoom 16
with the GTI platform name, e.g. "Gl. 1"). Lines use the OSM
track of a hop before the GTI segment. Vehicle positions use the track of the
trip's platform pair first, so a train turning back over a crossover or taking
a special route follows it, and a stopped train stands at the platform centre
on its track. The lines layer draws, where trains ran on them, the
platform-pair tracks themselves (one per direction, so double track shows
twice): every 5 minutes the fetcher takes from the archived GTI departures
and courses the tracks each line used in the last 2 hours, else in the last
5 hours (`osm_active.py`, table `osm_active_tracks`); without any, the
station-pair track. GTI keeps collecting its own segments. Geometry © OpenStreetMap
contributors (ODbL).

Run the import after each new `tracks.json` and after an update whose release
notes ask for it (new columns or tables are filled only by the import); each
import replaces the previous one. With Docker Compose, `tracks.json` in the data
volume:

```bash
docker compose exec -e GTI_SHAPES_DB_PATH=/code/data/gti_shapes.db hvvmap-fetcher \
  python -m hvv_map.osm_tracks /code/data/tracks.json
```

It prints the imported station pairs, platform pairs and platforms, then the
platform-pair tracks in use (refreshed by the fetcher every 5 minutes anyway).
The API serves the new layers within a minute (response cache).

All images read `REDIS_HOST`/`REDIS_DB` (default `127.0.0.1`/`0`); only the
GTI fetcher needs `GTI_USER`/`GTI_HMAC_SECRET`, and `AIS_TOKEN` (personal token
from openwaters.io/ais/token, e.g. from the `.env` next to the compose file)
enables the AIS layer.

`TRAIN_NUMBERS_DIR` (fetcher and api) points to the daily
`train_numbers_YYYYMMDD.json` of
[transitfeeds-de](https://github.com/jaluebbe/transitfeeds-de)
(`scripts/daily.sh`); S-Bahn, AKN and regional trains then show their train number
in the tooltip. Without it they show none.

`REALTIME_STOPS_FILE` (fetcher and api) points to `realtime_stops.json` of
transitfeeds-de (`loggers/realtime_stops.py`). Trips GTI lists without any
realtime then take their delays from DELFI or SIRI (U-Bahn: DELFI, then SIRI VBN;
S-Bahn: SIRI, then DELFI; AKN and regional trains: DELFI first), if a fresh source
has delays at two or more of their stops and at more than half of those it
knows. The tooltip then says "Echtzeit über DELFI" or "über SIRI". Cancellations
are never taken from there. Without the variable nothing changes.
Regional trains take these delays always, not only without GTI realtime: between
the few stations whose departures are fetched, DELFI and SIRI were far more
accurate (25.–27.11.2026: 3 min or more off at 14 % of stops instead of 34 %).
While such a source is fresh, their GTI courses are refetched only when a live
departure contradicts them, as for the U-Bahn.

Debug access (optional, api): token-protected read-only endpoints for offline
analysis, hidden from the API docs. They answer 404 unless
`HVVMAP_DEBUG_TOKEN_SHA256` holds the SHA-256 hex digest of a token, and for any
request without that token (`Authorization: Bearer <token>`).

| Endpoint | Content |
|---|---|
| `GET /api/debug/files` | shared files with size and modification time |
| `GET /api/debug/file?name=label/file` | one of these files, unchanged (no gzip) |
| `GET /api/debug/status` | Redis keys (present, TTL, `fetched_at`), last GTI course calls with duration and result |

`HVVMAP_DEBUG_DIRS` names the shared directories as `label=/path,...`, e.g.
`gti=/debug/gti-archive,siri=/debug/delfi-siri`. Only regular files directly in
them ending in `.gz`, `.zst`, `.zip`, `.jsonl`, `.json` or `.csv` are served, no hidden
files or symlinks, and only by their listed name. Mount the directories
read-only into the api container and never share directories with credentials
or certificates. Nothing can be changed through these endpoints.

```bash
# token and its hash; keep the token out of files and URLs
python3 -c "import secrets,hashlib; t='hvm_'+secrets.token_urlsafe(32); print(t, hashlib.sha256(t.encode()).hexdigest())"
```

To revoke, remove the variable or set a new hash and restart the api container.

## History

The `getVehicleMap` implementation (fetcher job, `segment_cache`,
`reference_geojson`, the `live`/`realtime` sources and their endpoints) was
removed to save API requests. The last state with it is tagged
`legacy-vehiclemap` (`git show legacy-vehiclemap:src/hvv_map/fetcher.py`).

The GTFS-only view (`gtfs-fetcher`, `gtfs_geojson.py`, `/api/hvv/gtfs/*`,
`maplibre_map_hvv_live.html` with its source dropdown) was removed as well;
the last state with it is commit `85caf4e`
(`git show 85caf4e:src/hvv_map/gtfs_fetcher.py`).

## Notable data quirks

- GTI delivers vehicle numbers only for the U-Bahn and only with the matched
  live departure; the trip table remembers them per trip (`hvv:trips:vehicles`)
  while a running trip has no live match.
- All live departures are fetched every 4 minutes, those of the U-Bahn every 2
  (`MODE_REFRESH_INTERVALS` in `fetcher.py`, `REFRESH_CATEGORIES` in
  `departures_live.py`). A refresh replaces only the departures of its mode.
- The GTI-Live positions are minute-accurate at best (planned and live times
  have no seconds), so vehicles departing in the same minute move in sync.
- A knock-on delay shows up only once the following train actually waits, so
  a delayed train can land on the next one of another line. Of two S-Bahn,
  U-Bahn or AKN trains at the same platform (or on the same section between
  the same platforms, the later one not behind), the one that came later
  is shown waiting at its previous stop; without platform data both stay.
- `departureCourse` now and then returns a track over other stations
  (Saarlandstraße -> Barmbek via Borgweg and back, 4.9 km for 0.8 km). A
  track more than 3x as long as the straight distance of its ends (and over
  1 km longer) is no track; a real one already stored is kept.
- At the first stops of a U-Bahn trip GTI often reports the units of the
  previous train. If from a stop in the first half on the trip shares no
  unit with its first stop, the units before are ignored. More units than a
  120 m platform holds (2 DT4 or 3 DT5) mix two trains: then the last stop's
  units are shown, or none.
- Straight links (shapes with sparse points, e.g. replacement buses) are
  flagged `straight` and only drawn with the "Luftlinien" checkbox.
- GTFS mode assignment (U/S/AKN/ferry) is mostly a direct `route_type`
  lookup, but replacement buses run under `route_type=3` (regular bus) like
  any other bus line - `gtfs_schedule.py`'s `SPECIAL_BUS_ROUTES` maps their
  route_ids to the mode they replace.
