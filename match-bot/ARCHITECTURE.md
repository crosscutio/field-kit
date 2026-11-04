# Community Geocoder — technical architecture

The Community Geocoder is the Match-Bot GUI: a single-page web app that walks
a list of community names through five stages until each has coordinates. It
is a thin orchestration layer over the existing Match-Bot matching engine; the
GUI never scores a name itself.

## Stack

| Layer | Technology | Notes |
|---|---|---|
| Matching engine | Python 3.9+, pandas, scipy, jellyfish, rapidfuzz | `match_bot/core`, unchanged CLI (`python -m match_bot lookups\|suggest`) |
| Spatial | shapely (STRtree) | point-in-polygon tagging of places; boundaries from geoBoundaries or user GeoJSON |
| Web server | Flask 3 | one process, JSON API, per-browser session directory |
| Front end | Vanilla JavaScript, HTML, CSS; Leaflet 1.9 | no build step, no framework; OpenStreetMap tiles (greyscale filter) |
| External data | GeoNames, geoBoundaries, OpenStreetMap (Overpass) | fetched on demand and cached under `gazetteer/data/` |
| Registry (ICR) | STAC catalog + GeoParquet read in place by DuckDB ≥1.5 (`httpfs`); FHIR R4 over urllib | site list from the SDI kiln publishes; named places from campaign form responses; optional sign-in (token, basic, custom header) |
| Tests | pytest, Flask test client | fixture project with deliberate typos; Playwright driver used for visual checks |

Everything runs locally. The browser only needs the local server plus CDN
access for Leaflet, the IBM Plex Mono font and map tiles.

## Components

```mermaid
flowchart LR
  subgraph Browser
    JS[geocoder.js<br/>state + renderers]
    MAP[Leaflet map]
    JS --> MAP
  end

  subgraph Flask["Flask app (match_bot/gui)"]
    APP[app.py<br/>JSON routes]
    PROJ[project.py<br/>Project: files, config, stats]
    HIST[history.py<br/>journal + undo]
    SPAT[spatial.py<br/>point-in-polygon tagging]
    APP --> PROJ
    APP --> HIST
    PROJ --> SPAT
  end

  subgraph Engine["Matching engine (match_bot/core)"]
    PIPE[matching.py<br/>exact + Levenshtein passes]
    LOOK[lookup.py<br/>lookup CSV I/O]
    SUG[suggest.py<br/>rapidfuzz suggestions, candidates]
    LINK[links.py<br/>1-to-1 link / unlink / no-equivalent]
    EXP[export.py<br/>geocoded.csv]
    GEN[scripts/generate_lookups.py]
    GEN --> PIPE --> LOOK
    SUG --> LOOK
    LINK --> LOOK
    EXP --> LOOK
  end

  GAZ[gazetteer.py<br/>GeoNames + Overpass + geoBoundaries]
  SDI[icr_sdi.py<br/>STAC catalog + GeoParquet via DuckDB]
  FHIR[icr_fhir.py<br/>Questionnaires + responses over FHIR]
  WRITE[icr_write.py<br/>Location write-back over FHIR]

  JS -- fetch /api/* --> APP
  PROJ --> GEN
  PROJ --> SUG
  PROJ --> LINK
  PROJ --> EXP
  PROJ --> GAZ
  APP --> GAZ
  APP --> SDI
  APP --> FHIR
  FHIR --> SDI
  APP --> WRITE
  WRITE --> FHIR
```

**Responsibilities**

- `geocoder.js` holds one state object `S`, re-renders the active stage into
  `#pane`, and keeps a single Leaflet instance alive underneath stages 2 and 4.
  Actions are delegated through `data-act` attributes; every mutating call
  returns the full project state so the page never drifts from disk.
- `app.py` maps HTTP routes to `Project` methods and journals every mutation
  with its inverse operation.
- `project.py` owns one session directory: uploads, form state, the
  `MatcherConfig` it builds for the engine, per-level statistics, candidate
  lookups, pins, histogram, review rows.
- `icr_sdi.py` walks an ICR SDI's STAC catalog to the partitioned location
  collection and queries its GeoParquet files in place with DuckDB, so a
  scoped import reads only the columns and row groups it needs. Missing
  coordinates are `position_latitude IS NULL` (kiln fills `lat`/`lon` even
  without a position). The collection's `table:column_statistics` are ignored —
  kiln writes them misaligned.
- `icr_fhir.py` reads Questionnaires and `ICRCampaignFormResponse`s
  (QuestionnaireResponse: `questionnaire` = form, `subject`, `basedOn` =
  campaign). linkIds differ per form, so the user maps name / lat / lon per
  form; the only pre-fill is a form's own SDC `templateExtractValue` template.
- `icr_write.py` writes geocoded points back to the FHIR Locations the site
  list came from (the SDI `id` is the Location id). See *Writing back to the
  ICR* below.
- `core/*` is the engine. `suggest.py`, `links.py` and `export.py` were
  extracted from the CLI so the GUI and the command line share one code path.

## Data on disk

One directory per browser session under `match_bot/gui/instance/uploads/<sid>/`:

```
target.csv                community list (+ _row_id); from the ICR: point_id, name, status,
                          admin1/2_name + _code, icr_latitude/icr_longitude
ref.csv                   named places as uploaded, built, or pulled from form responses
                          (point_id = qr:<response id>, source = icr-forms)
ref_tagged.csv            places + adm_<level> columns from the boundaries  ← what the engine reads
boundaries_<level>.geojson   user-uploaded polygons (geoBoundaries files live in gazetteer/data/)
icr_admin_<n>.geojson     ICR admin units at admin_level n (boundaries_source = icr)
icr_catalog.json, fhir_forms.json, fhir_scan.json   per-session registry caches
icr_push_plan.json        last write-back preview: rows, and the Locations as read then
icr_push.jsonl            every push and revert: id, versions, old position + cells, outcome
form_state.json           column mapping, boundary choices, threshold, ui snapshot;
                          icr / fhir connection + query, including any sign-in secret
                          (never sent back to the browser; /api/download serves output/ only)
output/lookups/<level>_lookup.csv   admin-name crosswalk per level
output/lookups/leaf_lookup.csv      one row per community + one per unused place
output/manual_geocode.csv           dropped pins (target_id, latitude, longitude)
output/history.jsonl                action journal with inverse ops
output/geocoded.csv                 export
```

The lookup CSVs are the single source of truth for matches. `match_type`
values: `exact`, `fuzzy_dist`, `fuzzy_score` (engine passes), `manual`
(a person or a bulk suggestion; `mapping_rationale` says which:
`auto: suggest score=NN` vs `manual: picked score=NN`), `no_equivalent`
(a person decided there is no counterpart), `no_candidate` (still open),
`reference_only` (a place nobody has claimed). Linking is strictly 1-to-1:
a claimed place's `reference_only` row is removed and restored on unlink.

## The five stages and what they call

```mermaid
sequenceDiagram
  participant U as User
  participant JS as geocoder.js
  participant API as app.py
  participant P as Project
  participant E as core engine

  Note over U,E: 1 · Set up
  U->>JS: upload community list / places, map columns
  JS->>API: POST /api/upload, POST /api/state
  U->>JS: choose boundaries, "Assign admin units"
  JS->>API: POST /api/boundary-levels/suggest · POST /api/tag-places
  API->>P: tag_places() → spatial.tag_points()
  P-->>API: ref_tagged.csv, ref_hierarchy = adm_<level>

  Note over U,E: 2 · Admin names (per level, top-down)
  JS->>API: POST /api/lookups
  API->>E: generate_lookups.run(config)
  JS->>API: GET /api/level/region · GET /api/candidates
  API->>E: suggest.best_scores / suggest.candidates
  U->>JS: Link · No equivalent · Accept above 0.90
  JS->>API: POST /api/link | /api/no-equivalent | /api/accept-above
  API->>E: links.link / links.set_no_equivalent / suggest.apply
  JS->>API: POST /api/lookups (re-run so the next level unblocks)

  Note over U,E: 3 · Auto match
  JS->>API: POST /api/run {threshold, restrict}
  API->>P: run_auto(): revert_auto → lookups → suggest(leaf) → apply
  API-->>JS: counts + histogram of best scores

  Note over U,E: 4 · Link on map
  JS->>API: GET /api/unlinked · /api/candidates?level=leaf · /api/places?target=id · /api/boundaries/<level>
  U->>JS: press 1–3 + Enter, or click map to drop a pin
  JS->>API: POST /api/link | POST /api/pin

  Note over U,E: 5 · Review & export
  JS->>API: GET /api/review → export.write_geocoded()
  U->>JS: Export csv
  JS->>API: GET /api/download/output/geocoded.csv
```

### How the admin levels are harmonized

Each hierarchy level is the same loop: the engine's exact pass fills the level's
lookup table; the GUI lists the target names still `no_candidate`, scores every
unmatched reference name in the same parent group with rapidfuzz
(`max(ratio, token_set_ratio)` over the name's words; numbers are a hard
gate, see below), and the person
links, rejects, or bulk-accepts. Because the engine applies the crosswalk
before matching, re-running lookups after a level is settled unblocks the
children, exactly as the CLI walkthrough in `projects/ICR Examples/CIV_example.md`.

### Numbers in names

`core/names.py` splits every name into its words and a set of numbers, and
recognizes the ways sources write the same number: `Ofutop 2`, `OFUTOP_2`,
`Ofutop2`, `Ofutop II`, `Ofutop Two`, `Ebedeng 11` (digits typed for II), and
ranges such as `Esit Ikot 1&2`. Roman numerals and number words only count at
the end of a name, so `Four Corner` keeps its words. Fuzzy scores for numbered
names compare the words only, so a shared "2" can't make `Ward 2` look like
`Zone 2`; unnumbered names are scored exactly as before (punctuation kept). The numbers
are a hard gate wherever names are paired (suggestions, the engine's
edit-distance passes, and inside the one-to-one assignment):

- both unnumbered, or both numbered with a number in common: allowed;
- different numbers (`Ofutop 1` / `Ofutop 2`): never paired;
- only one side numbered (`Old Netim I` / `Old Netim`): never paired.

With `validate_numbers` on, the engine also rewrites numbered leaf names to one
spelling (`ofutop 2`) before its exact and edit-distance passes; `name_raw`
keeps the original.

### Where the admin units come from

Boundaries are the source of truth, not the places CSV:

```mermaid
flowchart LR
  A[community list<br/>admin columns] -- name overlap --> B[suggest geoBoundaries ADM level per admin level]
  B --> C[(polygons per level<br/>geoBoundaries or uploaded GeoJSON)]
  D[(places<br/>name, lat, lon)] --> E[point-in-polygon<br/>STRtree, 2 km snap]
  C --> E
  E --> F[(ref_tagged.csv<br/>adm_region, adm_district …)]
  F --> G[engine hierarchy columns]
  C --> H[stage 2 polygons]
  C --> I[stage 4 scope outline]
```

The same polygon names feed the engine, the stage 2 map and the stage 4
outline, so the highlighted area is always exactly the candidate pool.

When the site list comes from the ICR, its own `type=admin-unit` polygons are
written at import (`icr_admin_1.geojson`, `icr_admin_2.geojson`) and
`boundaries_source` is `icr`: named places are tagged with the registry's
admin units, so their names match the imported `admin1_name`/`admin2_name`
exactly. That source never falls back to geoBoundaries.

ICR sites that already carry a point still go through stages 2-4; the
registry point travels as `icr_latitude`/`icr_longitude` beside Match Bot's
`latitude`/`longitude` in review and in `geocoded.csv`.

## Writing back to the ICR

Review & export → **Push to ICR** (shown for an ICR site list) writes the
found points onto the registry's Locations through the forms connection
(`form.fhir`). The FHIR server is the master copy; the SDI shows a change after
the next registry refresh.

1. **Preview** (`/api/icr/push/preview`): pins, manual links and auto matches
   for rows with a `point_id`. The server's current Locations are read
   (`Location?_id=…`) and each row is a *fill* (no position yet) or an
   *overwrite*. A row is blocked when the Location isn't on the server, has no
   `versionId`, changed since it was pulled (or since this tool wrote it),
   already sits at the point, carries an H3 cell, or the point falls outside
   its ICR admin2 unit (admin1 when no admin2 unit is known). Fills start
   ticked, overwrites unticked.
2. **Push** (`/api/icr/push`): one transaction per Location: `PUT Location`
   with `If-Match` on the version read at preview (a 412 is reported as a
   conflict, nothing is overwritten) + `POST Provenance` (target = the new
   version, activity `location-change-type#relocate`, agent = the tool,
   entities = the old version as `revision` and the pooled form responses as
   `source`). The Location gets a `meta.tag`
   `https://crosscut.io/CodeSystem/match-bot|community-geocoder`; quadkey and
   geohash `spatial-index` cells are recomputed and a quadkey 18 cell added.
   `partOf` is never changed.
3. **Revert** (`/api/icr/revert`): puts back the position and cells the push
   replaced, `If-Match` on the version the push wrote, with its own
   Provenance. Refused if the Location changed since.

Remote writes are not in the undo journal: Revert is the only way back. The
open decisions behind this design are in `ICR_WRITE_BACK.md`.

## Running it for other people

Set `MATCH_BOT_PUBLIC=1` on a hosted instance. Every address the app fetches for
a user (catalog, parquet files, FHIR reads and writes, and each redirect urllib
follows) must then be http(s) to a public IP: loopback, private, link-local and
metadata addresses are refused (`icr_sdi.check_url`), so a user cannot reach the
server's own network, its other containers or the cloud metadata service.
DuckDB follows redirects itself, out of reach of that check; the sign-in
headers that unlock metadata services (`Metadata-Flavor`, `Metadata`, `Host`)
are refused in every mode, which closes the credential path. A desktop install
leaves the variable unset and can still read `localhost` and `file://`.

Admin level names become file names (`<label>_lookup.csv`,
`boundaries_<label>.geojson`), so they are limited to letters, digits, spaces,
`_` and `-` (`core.config.check_label`), in every mode.

## Undo model

Every mutating route appends `{time, text, inverse}` to `history.jsonl`.
The inverse is an operation the project layer can replay (`unlink` for a
link, `link` back to the previous place for a re-link, `unlink_many` for a bulk
accept, `unpin` for a pin, a `multi` step list for compound actions). Undo pops
the newest entry that still carries an inverse, applies it, and logs the undo.
Engine runs (`lookups`, `run`) are logged but not undoable; they regenerate
files from the lookups, which already preserve every manual decision.

## API summary

| Route | Purpose |
|---|---|
| `GET/POST /api/state`, `POST /api/reset` | form + stats snapshot; new project |
| `POST /api/upload` (`role=target\|ref\|boundaries`) | store CSV / GeoJSON |
| `POST /api/boundary-levels`, `/suggest`, `GET /api/boundaries/<level>` | boundary choice and polygons |
| `POST /api/tag-places` | spatial admin assignment |
| `POST /api/lookups`, `POST /api/run`, `GET /api/histogram` | engine passes |
| `GET /api/level/<level>`, `GET /api/candidates`, `GET /api/unlinked`, `GET /api/places` | stage data |
| `POST /api/link`, `/unlink`, `/no-equivalent`, `/accept-above`, `/pin`, `/unpin` | decisions (journaled) |
| `POST /api/undo`, `GET /api/history` | journal |
| `GET /api/review`, `GET /api/download/<path>` | export |
| `/api/gazetteer/*` | build named places from GeoNames + OSM |
| `POST /api/icr/catalog`, `/options`, `/import/boundaries`, `/import/sites`; `GET /api/icr/preview` | site list from an ICR SDI |
| `POST /api/fhir/connect`, `/forms`, `/scan`, `/pull` | named places from ICR form responses |
| `POST /api/icr/push/preview`, `/api/icr/push`, `/api/icr/revert` | write points back to ICR Locations |

## Testing

- `tests/conftest.py` writes a two-level fixture project (regions, districts,
  communities with typos); `test_suggest.py`, `test_links.py`, `test_export.py`
  cover the engine additions and `test_api_workflow.py` drives the whole
  five-stage flow through the Flask test client, including boundary tagging
  and undo.
- The CLI regression is the CIV example: `lookups` → `suggest --level region
  --apply` → `lookups` → `suggest --level district --apply` → `lookups` must
  still report 457, 557 and 608 matches.
- `test_icr_sdi.py` / `test_icr_api.py` build a miniature SDI on disk
  (`tests/icr_fixtures.py`: STAC JSON + kiln-shaped GeoParquet written by
  DuckDB, read through `file://` URLs) and run the import through matching
  and export. `test_icr_fhir.py` answers the client's real requests from a
  fake FHIR server (paging, `_include`, SDC templates, ODK geopoints).
  `test_icr_write.py` holds versioned Locations in a fake server that answers
  transactions and `If-Match` like HAPI: cells, every block rule, conflicts,
  Provenance shape, revert, and the preview → push → revert API flow.
  `test_icr_live.py` (`-m network`) checks the public example SDI and server.
- A Playwright script walks the real page with the CIV files and screenshots
  each stage for visual review.
