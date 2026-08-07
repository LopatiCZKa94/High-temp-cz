# CHMI open data — where the daily maximum temperature lives

Goal: **daily highest measured air temperature in Czechia, from the start of measurement up to today.**

Source: <https://opendata.chmi.cz> — a plain Apache autoindex file tree (no REST API, no query
parameters). You navigate directories and download files by URL.

> ⚠️ **Verification status.** This session's sandbox has no outbound network access to
> `opendata.chmi.cz` (egress policy blocks it, and the fetch tool returned 403 for every host),
> so the tree below was reconstructed from indexed directory listings and CHMI documentation
> rather than by downloading the files. Paths, directory structure and file-naming patterns are
> corroborated by several independent listings; items marked **(unverified)** — mainly exact CSV
> column layout and update cadence — should be confirmed with the snippet in
> [Verify before building](#verify-before-building). Nothing below is guesswork about *which*
> dataset to use; that part is solid.

---

## TL;DR — the recommendation

Use **two** datasets and concatenate them:

| Purpose | Path | Format |
|---|---|---|
| Bulk history (start of measurement → last refresh) | `meteorology/climate/historical_csv/data/daily/temperature/dly-0-20000-0-<STATION>-TMA.csv` | CSV, one file per station |
| The recent tail (last refresh → today) | `meteorology/climate/recent/data/daily/…` | JSON, per station per month |

`TMA` = *maximální teplota vzduchu* (daily maximum air temperature, °C). This is exactly the
pre-processed element we want — CHMI has already reduced the sub-daily measurements to one
daily maximum per station per day, so no aggregation from 10-minute data is needed.

To get **"the highest temperature measured in Czechia on day D"**, download `TMA` for all
stations and take the per-day maximum across stations (`df.groupby("date")["value"].max()`).
CHMI does not publish that country-wide daily record series as a ready-made file.

---

## The tree

```
opendata.chmi.cz/
├── air_quality/
├── hydrology/
└── meteorology/
    └── climate/
        ├── Klimatologicka_data_popis.pdf   ← the documentation. Read this first.
        ├── historical/          # older JSON layout, one file per station, all elements
        ├── historical_csv/      # ★ CSV by element — what we want
        ├── recent/              # rolling recent months (JSON)
        └── now/                 # last few days, 10-minute resolution (JSON)
```

### 1. `historical_csv/` — the bulk history ★

```
meteorology/climate/historical_csv/
├── data/
│   ├── 10min/
│   ├── 1hour/
│   ├── daily/
│   │   └── temperature/
│   │       ├── dly-0-20000-0-11406-T.csv     # daily mean air temperature
│   │       ├── dly-0-20000-0-11406-TMA.csv   # ★ daily MAXIMUM air temperature
│   │       ├── dly-0-20000-0-11406-TMI.csv   #   daily minimum air temperature
│   │       └── …  (one triple per station)
│   ├── monthly/
│   │   ├── air_pressure/ humidity/ precipitation/ radiation/ snow/
│   │   ├── soil_temperature/ sunshine/ temperature/ wind/
│   ├── phenomena/
│   └── yearly/
└── metadata/
    ├── meta1.csv   # station master list (id, name, coordinates, elevation, open/close dates)
    ├── meta2.csv   # which elements each station reports, with date ranges  (largest file, ~7.5 MB)
    ├── meta3.csv   # element code dictionary (small)
    └── meta4.csv   # flag / quality-code dictionary (small)
```

**File naming.** `dly-0-20000-0-<STATION>-<ELEMENT>.csv`

- `dly` — daily step (`10m`, `1h`, `mly`, `yr` exist for the other steps).
- `0-20000-0-<nnnnn>` — the station's **WIGOS identifier**; the trailing block (`11406`, `11414`,
  `11423`, `11433`, …) is the familiar CHMI/WMO station number.
- `<ELEMENT>` — `TMA` for our purpose.

**Coverage.** Per-station, back to that station's start of measurement — the longest Czech series
(e.g. Praha-Klementinum) reach into the 18th/19th century, most stations start much later. Use
`meta1.csv` / `meta2.csv` to know each station's real span instead of assuming.

**Freshness.** This tree is refreshed in batches, not daily — the listings show directory
timestamps like *11-Apr-2025* for `historical_csv/` and *21-Jul-2025* for the metadata. Treat it
as "everything up to a cut-off some weeks/months back". **(unverified: exact cadence)**

**Why this one and not `historical/`:** `historical/` (`data/daily/dly-0-20000-0-<STATION>.json`)
holds all elements for a station in one JSON blob — more parsing, more download, same numbers.
The `_csv` tree is split by element, so a `TMA` fetch pulls only the column we care about.

### 2. `recent/` — closing the gap to today

```
meteorology/climate/recent/
├── data/
│   ├── 10min/
│   ├── daily/        # dly-0-20000-0-<STATION>-<YYYYMM>.json  (per station, per month)
│   ├── phenomena/    # ph-0-20000-0-<STATION>-<YYYYMM>.json
│   └── …
└── metadata/
```

Same daily elements as the historical tree (including `TMA`), chunked by month in JSON, kept
current. This is what you append to the historical CSVs to reach today.
**(unverified: whether the daily files sit directly in `daily/` or under `01/`…`12/` month
subdirectories — one listing suggested month subfolders. Check the index before hard-coding.)**

### 3. `now/` — only if you need intraday

```
meteorology/climate/now/
├── data/       # 10m-0-20000-0-<STATION>-<YYYYMMDD>.json   (10-minute observations, last few days)
└── metadata/   # meta1-<YYYYMMDD>.json, meta2-<YYYYMMDD>.json, …
```

Raw 10-minute values, a few days deep. Needed only if you want *today's* running maximum before
CHMI publishes the closed daily `TMA` — you would take the max over the day's 10-minute records
yourself. Note that a true daily maximum is measured over a defined climatological day, so a
value you compute from `now/` will not always equal the official `TMA` for that date.

---

## Element codes

| Code | Meaning | Unit |
|---|---|---|
| `TMA` | maximum air temperature (**our target**) | °C |
| `TMI` | minimum air temperature | °C |
| `T`   | mean air temperature | °C |

`meta3.csv` is the authoritative element dictionary; `meta4.csv` decodes the quality/flag values.
Rows carrying a flag should be inspected rather than blindly trusted — flags mark estimated,
interpolated or suspect values.

---

## Suggested pipeline

1. `GET metadata/meta1.csv` → station list (id, name, lat/lon, elevation, active period).
2. `GET metadata/meta2.csv` → keep stations that actually report `TMA`, note each one's date span.
3. For each such station: `GET data/daily/temperature/dly-0-20000-0-<ID>-TMA.csv`
   (hundreds of small files — fetch politely, cache to disk, they change rarely).
4. Append the `recent/` JSON months after the historical cut-off date, de-duplicating on
   `(station, date)` and preferring the historical/quality-controlled value on conflict.
5. Filter on flags, then `groupby(date).max()` for the country-wide daily record — carry the
   station id along (`idxmax`) so each record is attributable.

Caveats worth handling explicitly: station networks change over time (early years have far fewer
stations, so a "national daily maximum" is not comparable across the whole period), and station
relocations/instrument changes show up as inhomogeneities.

---

## Verify before building

Run this from a machine with network access; it confirms the layout and prints the real CSV
header so the parser can be written against fact rather than the notes above.

```python
import urllib.request

BASE = "https://opendata.chmi.cz/meteorology/climate"

def head(url, n=2000):
    with urllib.request.urlopen(url) as r:
        return r.read(n).decode("utf-8", "replace")

# 1. does the daily-temperature index look as described?
print(head(f"{BASE}/historical_csv/data/daily/temperature/"))

# 2. what do the columns actually look like?
print(head(f"{BASE}/historical_csv/data/daily/temperature/dly-0-20000-0-11406-TMA.csv"))

# 3. metadata headers
for m in ("meta1", "meta2", "meta3", "meta4"):
    print(m, head(f"{BASE}/historical_csv/metadata/{m}.csv", 500), sep="\n")

# 4. how does the recent tree chunk its daily files?
print(head(f"{BASE}/recent/data/daily/"))
```

Expect semicolon-separated values and possibly a metadata preamble above the real header row
(i.e. `pd.read_csv(..., sep=";", skiprows=N)`), and CP1250/UTF-8 encoding to check on the Czech
station names. **(unverified — that is what step 2 above settles.)**

---

## Licence

CHMI publishes this as open data under **CC BY 4.0** — free to use, attribution to the Czech
Hydrometeorological Institute required. Confirm on
<https://www.chmi.cz/o-chmu/caste-dotazy-faq/open-data>.

## Links

- Portal root — <https://opendata.chmi.cz/>
- Daily max temperature (CSV) — <https://opendata.chmi.cz/meteorology/climate/historical_csv/data/daily/temperature/>
- Metadata — <https://opendata.chmi.cz/meteorology/climate/historical_csv/metadata/>
- Recent daily — <https://opendata.chmi.cz/meteorology/climate/recent/data/daily/>
- Now (10-min) — <https://opendata.chmi.cz/meteorology/climate/now/data/>
- Documentation PDF — <https://opendata.chmi.cz/meteorology/climate/Klimatologicka_data_popis.pdf>
- CHMI open data FAQ — <https://www.chmi.cz/o-chmu/caste-dotazy-faq/open-data>
