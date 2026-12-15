"""
Fetch the recent GloFAS v4 reanalysis (intermediate product) at the 14 watch
stations, so the page can show how each river has been running before the
10-day forecast.

EWDS publishes the v4 intermediate reanalysis a few days behind real time.
Each run fetches only the days not stored yet (up to the latest published
day), one small request per box and month (submitted together), extracts the same channel cells
the forecast uses (raw/glofas/stations_v5_cells.csv), and keeps the last
DAYS_KEPT days in processed/glofas/glofas_reanalysis_recent.parquet
(station_id, valid_time, discharge).

Never fails the workflow: on any error it logs and leaves the stored file as
it is, and the page builds without the newest days.
"""

import logging
import os
import sys
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cdsapi
import ocha_stratus as stratus
import pandas as pd
import requests
import xarray as xr
import yaml

STAGE = "dev"
PROJECT_PREFIX = "ds-aa-eth-flooding"
# GLOFAS_VERSION=v5 keeps the v5.0 intermediate reanalysis in its own file
V5 = os.environ.get("GLOFAS_VERSION", "v4").lower() == "v5"
SYSTEM_VERSION = "version_5_0" if V5 else "version_4_0"
OUT_BLOB = f"{PROJECT_PREFIX}/processed/glofas/glofas_reanalysis_recent{'_v5' if V5 else ''}.parquet"
DAYS_KEPT = 60
CONSTRAINTS_URL = (
    "https://ewds.climate.copernicus.eu/api/catalogue/v1/collections/"
    "cems-glofas-historical/constraints.json"
)
# N, W, S, E: the same box as fetch_glofas_forecast_live.py (Wabi Shebelle + Genale
# Dawa; the Gambella and Omo/Rift boxes were dropped on 18 Nov 2026, their cells skipped)
BOXES = {
    "somali": [6.575, 39.95, 3.65, 45.325],
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("fetch_reanalysis_recent")
logging.getLogger("azure").setLevel(logging.WARNING)


def box_of(lon: float) -> str:
    if lon >= 39.9:
        return "somali"
    return "gambella" if lon < 35.65 else "omo_rift"


def listed_days() -> set:
    """Every day EWDS lists for SYSTEM_VERSION intermediate. The list can skip a day
    (version_4_0 has no 6 Dec 2026, checked 15 Dec). A request for unlisted days only is
    refused (400 "not a valid combination"); one with listed days as well went through on
    14 Dec 2026 and returned no data for the unlisted day."""
    cons = requests.get(CONSTRAINTS_URL, timeout=60).json()
    dates = set()
    for b in cons:
        if SYSTEM_VERSION not in b.get("system_version", []) or "intermediate" not in b.get("product_type", []):
            continue
        for y in b.get("year", []):
            for m in b.get("month", []):
                for d in b.get("day", []):
                    try:
                        dates.add(pd.Timestamp(int(y), int(m), int(d)))
                    except ValueError:
                        pass
    return dates


def client() -> cdsapi.Client:
    cfg = yaml.safe_load(open(os.path.expanduser("~/.cdsapirc")))
    return cdsapi.Client(url="https://ewds.climate.copernicus.eu/api", key=cfg["key"], quiet=True)


def main() -> None:
    try:
        stored = stratus.load_parquet_from_blob(OUT_BLOB, stage=STAGE)
        stored["valid_time"] = pd.to_datetime(stored["valid_time"])
    except Exception:
        stored = pd.DataFrame(columns=["station_id", "valid_time", "discharge"])
    listed = listed_days()
    latest = max(listed)
    # A requested day D comes back with valid_time D+1 (the 24 hours ending at D+1 00:00), so the days
    # already stored are valid_time - 1. Request every day in the window not stored yet, which also fills gaps.
    stored_days = set(pd.to_datetime(stored["valid_time"]).dt.normalize() - pd.Timedelta(days=1))
    window = pd.date_range(latest - pd.Timedelta(days=DAYS_KEPT - 1), latest, freq="D")
    days = pd.DatetimeIndex([d for d in window if d not in stored_days])
    if days.empty:
        log.info(f"reanalysis up to date (latest published {latest.date()})")
        return
    log.info(f"fetching {SYSTEM_VERSION} intermediate reanalysis for {len(days)} days, {days[0].date()} to {days[-1].date()}")

    cells = stratus.load_csv_from_blob(f"{PROJECT_PREFIX}/raw/glofas/stations_v5_cells.csv", stage=STAGE)
    cells["box"] = cells["v5_lon"].map(box_of)
    c = client()
    tmp = Path(tempfile.mkdtemp())
    jobs = []
    for box, area in BOXES.items():
        sts = cells[cells["box"] == box]
        for (y, m), part in pd.Series(days, index=days).groupby([days.year, days.month]):
            req = {
                "system_version": SYSTEM_VERSION,
                "hydrological_model": "lisflood",
                "product_type": "intermediate",
                "variable": "average_river_discharge_in_the_last_24_hours",
                "timespan": "time_mean",
                "year": [str(y)],
                "month": [f"{m:02d}"],
                "day": [f"{d:02d}" for d in part.index.day],
                "data_format": "netcdf",
                "download_format": "unarchived",
                "area": area,
            }
            jobs.append((box, y, m, len(part), sts, req, tmp / f"{box}_{y}{m:02d}.nc"))

    # all month requests go into the EWDS queue at once: queued one after another, a first
    # v5 run (60 days, three months) waited about 12 hours per request on 10-11 Dec 2026
    # Every missing day is asked for, listed or not, so a day EWDS adds late is picked up.
    # If EWDS refuses the request, it is asked again for the listed days only (none: skipped).
    def get(job):
        req, out = job[5], job[6]
        try:
            c.retrieve("cems-glofas-historical", req, str(out))
        except requests.HTTPError as exc:
            if getattr(exc.response, "status_code", None) != 400:
                raise
            y, m = job[1], job[2]
            have = [d for d in req["day"] if pd.Timestamp(y, m, int(d)) in listed]
            missing = [d for d in req["day"] if d not in have]
            then = f"asking for the {len(have)} listed days" if have else "no other day to ask for"
            log.warning(f"  {job[0]} {y}-{m:02d}: EWDS refused days {', '.join(missing) or '-'} "
                        f"(not on EWDS); {then}")
            if not have or not missing:
                return
            c.retrieve("cems-glofas-historical", {**req, "day": have}, str(out))
        if zipfile.is_zipfile(out):  # the new EWDS form zips by default (10 Dec 2026)
            with zipfile.ZipFile(out) as z:
                out.write_bytes(z.read(next(n for n in z.namelist() if n.endswith(".nc"))))

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        list(pool.map(get, jobs))

    rows = []
    for box, y, m, n_days, sts, req, out in jobs:
        if not out.exists():  # nothing on EWDS for the days asked
            continue
        ds = xr.open_dataset(out)
        var = next(v for v in ds.data_vars if "dis" in v.lower())
        tname = "valid_time" if "valid_time" in ds[var].dims else "time"
        for st in sts.itertuples():
            s = ds[var].sel(latitude=st.v5_lat, longitude=st.v5_lon, method="nearest").to_series()
            rows.append(pd.DataFrame({"station_id": st.station_id,
                                      "valid_time": pd.to_datetime(s.index.get_level_values(tname)),
                                      "discharge": s.values}))
        ds.close()
        log.info(f"  {box} {y}-{m:02d}: {n_days} days asked")
    if not rows:
        log.info("no new reanalysis days on EWDS")
        return
    new = pd.concat(rows, ignore_index=True).dropna(subset=["discharge"])
    allr = pd.concat([stored, new], ignore_index=True)
    allr["valid_time"] = pd.to_datetime(allr["valid_time"]).dt.normalize()
    allr = allr.drop_duplicates(["station_id", "valid_time"], keep="last")
    allr = allr[allr["valid_time"] > latest - pd.Timedelta(days=DAYS_KEPT)]
    stratus.upload_parquet_to_blob(allr.sort_values(["station_id", "valid_time"]), OUT_BLOB, stage=STAGE)
    log.info(f"saved {OUT_BLOB}: {allr['station_id'].nunique()} stations, "
             f"{allr['valid_time'].min().date()} to {allr['valid_time'].max().date()}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # the page must still build
        log.error(f"recent reanalysis not updated: {type(exc).__name__}: {str(exc)[:300]}")
        sys.exit(0)
