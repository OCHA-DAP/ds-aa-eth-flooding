"""
Fetch the latest GloFAS v4.0 forecast (cems-glofas-forecast,
system_version=version_4_0, or version_4_0_legacy for issues after 8 Dec 2026,
forcing ecmwf_ifs, 51-member ECMWF-ENS driven) for the Somali-region
box, extract at the station channel cells, and upload for the dashboard.

The latest available issue date is discovered from the collection's
constraints.json (operational forecasts land on EWDS with ~1 day latency).
Extraction cells: stations_v5_cells.csv if present (the operational system
runs GloFAS v5, so v5-snapped cells are the right ones), else the v4
channel cells.

Outputs on blob (projects/dev):
- raw/glofas/forecast_live/fc_<issue>_<product>.nc
- processed/glofas/glofas_forecast_latest.parquet (overwritten each run:
  the dashboard always shows the newest issue; raw netcdfs accumulate)

Re-runnable: skips products whose raw blob for the latest issue already
exists, unless a stored ensemble file has fewer than 50 members (fetched
mid-publication), which is downloaded again; always rebuilds the parquet.
"""

import logging
import os
import zipfile
from pathlib import Path

import cdsapi
import ocha_stratus as stratus
import pandas as pd
import requests
import xarray as xr
import yaml

STAGE = "dev"
CONTAINER = "projects"
PROJECT_PREFIX = "ds-aa-eth-flooding"
# GLOFAS_VERSION=v5 fetches the v5.0 forecast into its own blobs (the watch's
# v4 files keep their names); anything else fetches v4.0
V5 = os.environ.get("GLOFAS_VERSION", "v4").lower() == "v5"
SUFFIX = "_v5" if V5 else ""
RAW_PREFIX = f"{PROJECT_PREFIX}/raw/glofas/forecast_live{SUFFIX}"
OUT_PARQUET = f"{PROJECT_PREFIX}/processed/glofas/glofas_forecast_latest{SUFFIX}.parquet"

SCRATCH_DIR = Path(
    os.environ.get("GLOFAS_SCRATCH", str(Path(__file__).resolve().parent / "scratch_glofas_rp"))
) / f"forecast_live{'_v5' if os.environ.get('GLOFAS_VERSION', 'v4').lower() == 'v5' else ''}"
SCRATCH_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("fetch_forecast_live")
logging.getLogger("azure").setLevel(logging.WARNING)

# N, W, S, E box covering the monitored rivers (Wabi Shebelle + Genale Dawa).
# The Somali box keeps its legacy blob-name stem (no box suffix) so existing raw
# files reuse. The Gambella (Baro, Akobo) and Omo/Rift boxes were dropped on
# 18 Nov 2026 when the watch narrowed to the two Somali-region rivers; cells in
# them are skipped.
BOXES = {
    "": [6.575, 39.95, 3.65, 45.325],          # Somali region rivers + Dawa
}


def box_of(lon: float) -> str:
    if lon >= 39.9:
        return ""
    return "gambella" if lon < 35.65 else "omo_rift"
LEADTIME_HOURS = [str(h) for h in range(24, 24 * 10 + 1, 24)]  # 1-10 days
PRODUCTS = ["control_forecast", "ensemble_perturbed_forecasts"]
ENSEMBLE_MEMBERS = 50  # perturbed members per operational issue (plus 1 control)
# EWDS dropped system_version "operational" with the GloFAS v5 release on
# 10 Dec 2026: requests name the version and the forcing, and the discharge
# variable gained an "average_" prefix plus a timespan. v4.0 keeps being
# produced for 10 months, but EWDS serves v4.0 issues only up to 8 Dec 2026
# until their archiving is complete (EWDS notice, 10 Dec 2026). v5.0 issues
# start on 9 Dec 2026 and are compared with v5 thresholds on the page.
# On 14 Dec 2026 EWDS started listing the archived v4.0 issues after 8 Dec
# under a second name, version_4_0_legacy (9-11 Dec on 15 Dec); version_4_0
# still stops at 8 Dec. The legacy 10 Dec issue follows on from the 8 Dec v4.0
# issue (all 384 cells of the box within 5% on 11 Dec) and not from v5.0
# (median ratio 0.41), checked 15 Dec. A version_4_0 request for a later issue
# returns v5.0 data, so each issue is asked under the name that lists it.
SYSTEM_VERSION = "version_5_0" if V5 else "version_4_0"
SYSTEM_VERSIONS = [SYSTEM_VERSION] if V5 else ["version_4_0", "version_4_0_legacy"]
CONSTRAINTS_URL = (
    "https://ewds.climate.copernicus.eu/api/catalogue/v1/collections/"
    "cems-glofas-forecast/constraints.json"
)


def listed_issues() -> dict:
    """Issue date -> the system_version name EWDS lists it under (the first of
    SYSTEM_VERSIONS when both list it)."""
    cons = requests.get(CONSTRAINTS_URL, timeout=60).json()
    issues = {}
    for name in reversed(SYSTEM_VERSIONS):
        for block in cons:
            if name not in block.get("system_version", []):
                continue
            if "ensemble_perturbed_forecasts" not in block.get("product_type", []):
                continue
            for y in block.get("year", []):
                for m in block.get("month", []):
                    for d in block.get("day", []):
                        try:
                            issues[pd.Timestamp(int(y), int(m), int(d))] = name
                        except ValueError:
                            pass
    return issues


def latest_issue_date() -> pd.Timestamp:
    return max(listed_issues())


def load_cells() -> pd.DataFrame:
    try:
        cells = stratus.load_csv_from_blob(
            f"{PROJECT_PREFIX}/raw/glofas/stations_v5_cells.csv", stage=STAGE
        ).rename(columns={"v5_lon": "cell_lon", "v5_lat": "cell_lat"})
        log.info("using v5 channel cells")
    except Exception:
        grid = stratus.load_csv_from_blob(
            f"{PROJECT_PREFIX}/raw/glofas/stations.csv", stage=STAGE
        ).rename(columns={"lon": "cell_lon", "lat": "cell_lat"})
        snapped = stratus.load_csv_from_blob(
            f"{PROJECT_PREFIX}/raw/glofas/stations_reporting_points_somali_snapped.csv",
            stage=STAGE,
        ).rename(columns={"snapped_lon": "cell_lon", "snapped_lat": "cell_lat"})
        cells = pd.concat(
            [grid[["station_id", "cell_lon", "cell_lat"]],
             snapped[["station_id", "cell_lon", "cell_lat"]]],
            ignore_index=True,
        )
        log.info("v5 cells not on blob yet: using v4 channel cells")
    return cells[["station_id", "cell_lon", "cell_lat"]]


def unzip_inplace(path: Path) -> None:
    """The new EWDS form zips downloads by default (10 Dec 2026). Requests ask
    for "unarchived", but a zip can still arrive (or sit on blob from a run
    before that): replace it with the netCDF inside."""
    if not zipfile.is_zipfile(path):
        return
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if n.endswith(".nc")]
        if len(names) != 1:
            raise ValueError(f"{path.name}: expected one .nc in the zip, found {names}")
        data = z.read(names[0])
    path.write_bytes(data)


def discharge_var(ds: xr.Dataset) -> str:
    return next(v for v in ds.data_vars if "dis" in v.lower())


def extract(nc_path: Path, cells: pd.DataFrame, product: str) -> pd.DataFrame:
    ds = xr.open_dataset(nc_path)
    var = discharge_var(ds)
    frames = []
    for _, st in cells.iterrows():
        sub = ds[var].sel(latitude=st["cell_lat"], longitude=st["cell_lon"], method="nearest")
        df = sub.to_dataframe(name="discharge").reset_index()
        df["station_id"] = st["station_id"]
        df["product_type"] = product
        frames.append(df)
    ds.close()
    out = pd.concat(frames, ignore_index=True)
    if "forecast_period" in out.columns:
        out["leadtime_days"] = out["forecast_period"].dt.days
        out = out.rename(columns={"forecast_reference_time": "issued_time"})
    keep = [c for c in [
        "station_id", "product_type", "issued_time", "valid_time",
        "leadtime_days", "number", "latitude", "longitude", "discharge",
    ] if c in out.columns]
    return out[keep]


def n_members(path: Path) -> int:
    with xr.open_dataset(path) as ds:
        return int(ds.sizes.get("number", 1))


def download(client, issue, product, area, local: Path, blob_name: str, version: str) -> None:
    client.retrieve("cems-glofas-forecast", {
        "system_version": version,
        "forcing": "ecmwf_ifs",
        "product_type": product,
        "variable": "average_river_discharge_in_the_last_24_hours",
        "timespan": "time_mean",
        "year": str(issue.year),
        "month": f"{issue.month:02d}",
        "day": f"{issue.day:02d}",
        "leadtime_hour": LEADTIME_HOURS,
        "data_format": "netcdf",
        "download_format": "unarchived",
        "area": area,
    }, str(local))
    unzip_inplace(local)
    with open(local, "rb") as f:
        stratus.upload_blob_data(
            f.read(), blob_name, stage=STAGE, container_name=CONTAINER,
            content_type="application/x-netcdf",
        )


def fetch_issue(client, issue, cells, existing, version: str) -> list:
    """Fetch and extract both products for every box for one issue date.
    Raises on any failure, so the caller can fall back to an earlier issue."""
    frames = []
    for box, area in BOXES.items():
        box_cells = cells[cells["cell_lon"].apply(box_of) == box]
        if len(box_cells) == 0:
            continue
        for product in PRODUCTS:
            stem = f"fc_{issue:%Y%m%d}_{box + '_' if box else ''}{product}"
            local = SCRATCH_DIR / f"{stem}.nc"
            blob_name = f"{RAW_PREFIX}/{stem}.nc"
            if not local.exists():
                if blob_name in existing:
                    local.write_bytes(
                        stratus.load_blob_data(blob_name, stage=STAGE, container_name=CONTAINER)
                    )
                    log.info(f"{stem}: pulled raw from blob")
                else:
                    download(client, issue, product, area, local, blob_name, version)
                    log.info(f"{stem}: downloaded + uploaded")
            unzip_inplace(local)  # also a zip left in scratch or on blob by an earlier run
            # EWDS can serve an issue before all its members are published
            # (2026-10-12: 15 and 20 of 50), and it caches the answer to an
            # identical request, so the retry widens the box by one grid row
            if product == "ensemble_perturbed_forecasts":
                n, retried = n_members(local), False
                for k in (1, 2):
                    if n >= ENSEMBLE_MEMBERS:
                        break
                    log.warning(f"{stem}: {n} of {ENSEMBLE_MEMBERS} members stored; downloading again")
                    retry_area = [area[0] + 0.05 * k] + list(area[1:])
                    download(client, issue, product, retry_area, local, blob_name, version)
                    n, retried = n_members(local), True
                if n < ENSEMBLE_MEMBERS:
                    log.warning(f"{stem}: EWDS still serves {n} of {ENSEMBLE_MEMBERS} members; using them for now")
                elif retried:
                    log.info(f"{stem}: complete ensemble ({n} members) stored")
            frames.append(extract(local, box_cells, product))
    return frames


def main() -> None:
    cfg = yaml.safe_load(open(os.path.expanduser("~/.cdsapirc")))
    client = cdsapi.Client(url="https://ewds.climate.copernicus.eu/api", key=cfg["key"])

    listed = listed_issues()
    latest = max(listed)
    log.info(f"latest {SYSTEM_VERSION} issue on EWDS: {latest:%Y-%m-%d} (listed as {listed[latest]})")
    cells = load_cells()

    existing = set(
        stratus.list_container_blobs(name_starts_with=f"{RAW_PREFIX}/", stage=STAGE, container_name=CONTAINER)
    )
    # The constraints can list a new issue date before every product of that
    # issue is actually retrievable (seen 2026-09-20: the day was listed but
    # the ensemble request returned 400 "invalid combination"). Fall back one
    # issue at a time so a publication race never fails the run.
    frames, used = None, None
    for back in range(4):
        issue = latest - pd.Timedelta(days=back)
        if issue not in listed:  # never ask a name for an issue it does not list
            continue
        try:
            frames = fetch_issue(client, issue, cells, existing, listed[issue])
            used = issue
            break
        except Exception as e:
            log.warning(f"issue {issue:%Y-%m-%d} not retrievable ({e}); trying the previous one")
    if frames is None:
        raise RuntimeError("no retrievable issue in the last 4 days")

    combined = pd.concat(frames, ignore_index=True)
    stratus.upload_parquet_to_blob(combined, OUT_PARQUET, stage=STAGE)
    log.info(f"{len(combined)} rows ({used:%Y-%m-%d} issue) -> {OUT_PARQUET}")


if __name__ == "__main__":
    main()
