# High-temp-cz

## Project Description

This project pulls historical weather data from the Czech Hydrometeorological
Institute (CHMI) open data portal ([opendata.chmi.cz](https://opendata.chmi.cz)),
focusing on the daily highest measured temperature. The data is then
processed and visualized to explore temperature trends.

## Tech Stack

- **Python**
- **pandas** — data loading and processing
- **matplotlib** — plotting

## Getting the data

[`DATA.md`](DATA.md) documents which files on the portal hold the daily maximum
air temperature (`TMA`) and how they are laid out. `data_sync.py` mirrors those
files into `data/` (git-ignored):

```sh
python data_sync.py --dry-run          # report what would change
python data_sync.py --dataset metadata --dataset recent
python data_sync.py                    # everything: 555 CSVs, ~365 MB
```

Re-running it downloads only what changed on the server. The historical CSVs are
refreshed by CHMI about once a year; `recent/` moves daily.

Trimmed but genuine samples of every file type live in [`fixtures/`](fixtures/),
so the parsing can be developed and tested without network access:

```sh
python -m unittest discover
```
