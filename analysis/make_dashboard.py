"""
Build the riverine flood monitoring page for the EDRMC OND zones.

The trigger (notebook 04; narrowed to the two Somali-region rivers 18 Nov
2026): reached when the Wabi Shebelle or the Genale Dawa has a station at or
over its threshold on a forecast day in October to December. Thresholds sit at
each river's chosen rank of normalised OND seasonal peak on GloFAS v4
reanalysis 2003-2025 (Wabi Shebelle 3rd, 1-in-8; Genale Dawa 2nd, 1-in-12; depths re-chosen 19 Nov
2026), either river 1-in-4.8 (5 activations in 23 years: 2013, 2017, 2019, 2023,
2024). Chosen so river flow and basin rainfall (possible_trigger.py) are each
reached in 5 seasons and either in 8, 1-in-3.0.

Reads from blob:
- processed/glofas/glofas_forecast_latest.parquet   (fetch_glofas_forecast_live.py)
- processed/glofas/ond_trigger_levels.csv           (notebook 04: station thresholds)
- processed/glofas/station_zone_mapping_all.csv
- processed/dashboard/river_cells.json
- processed/glofas/glofas_reanalysis_recent.parquet  (fetch_glofas_reanalysis_recent.py; optional)
- processed/rainfall/basin_rainfall_live.parquet      (fetch_basin_rainfall_live.py, Databricks; optional)
- processed/rainfall/possible_trigger_thresholds.csv  (possible_trigger.py: basin 7-day rainfall thresholds)

The page checks the GloFAS ensemble median at leads 1 to 10 days; days outside
October to December do not count. Basin rainfall (IMERG 7-day totals against
the possible thresholds on the rainfall page) is shown separately and does not
change the river status. The version pin below guards the v4 scale.

Writes analysis/dashboard/eth_flood_dashboard.html and docs/index.html from
template.html (placeholder __DASHBOARD_DATA__), and uploads the JSON payload
and run log to blob.
"""

import json
import os
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import geopandas as gpd
import numpy as np
import ocha_stratus as stratus
import pandas as pd

STAGE = "dev"
PROJECT_PREFIX = "ds-aa-eth-flooding"
OND = [10, 11, 12]
HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "dashboard"
OUT_DIR.mkdir(exist_ok=True)
RUN_LOG_BLOB = f"{PROJECT_PREFIX}/processed/dashboard/run_log.json"
RECENT_DAYS = 30  # days of recent reanalysis shown before the forecast
RAIN_DAYS_SHOWN = 60  # outside October to December, the rainfall charts show the last 60 days

RIVERS = ["Wabi Shebelle", "Genale Dawa"]
# riverine zones (ADM2_EN) -> the river systems that put them at risk
ZONE_RIVERS = {
    "Shabelle": ["Wabi Shebelle"],
    "Afder": ["Genale Dawa"], "Liban": ["Genale Dawa"], "Daawa": ["Genale Dawa"],
}
BASINS = ["Wabi Shebele", "Genale Dawa"]  # rainfall basins shown (IMERG basin names)

# The operational forecast and the GloFAS map viewer thresholds are v4-scale
# (verified 2026-08-31: viewer RP1.5 ~ 200 m3/s at the Webe Gestro point =
# v4 annual RP2 236, not v5's 59). The climatology matcher below runs as a
# tripwire and the build warns if the operational system stops matching.
THRESHOLD_VERSION_PIN = "v4_0"


def build_map_payload() -> dict:
    """Region outlines for context plus the riverine adm2 zones."""
    shp = stratus.load_blob_data("eth_shp.zip", stage=STAGE, container_name="polygon")
    tmp = tempfile.mkdtemp()
    zpath = os.path.join(tmp, "eth_shp.zip")
    with open(zpath, "wb") as f:
        f.write(shp)
    zipfile.ZipFile(zpath).extractall(tmp)

    def rings_of(geom):
        geoms = geom.geoms if geom.geom_type == "MultiPolygon" else [geom]
        return [[[round(x, 3), round(y, 3)] for x, y in g.exterior.coords] for g in geoms]

    adm1 = gpd.read_file(os.path.join(tmp, "eth_adm1.shp"))
    adm1["geometry"] = adm1.geometry.simplify(0.03)
    regions = [{"name": r["ADM1_EN"], "rings": rings_of(r.geometry)} for _, r in adm1.iterrows()]

    adm2 = gpd.read_file(os.path.join(tmp, "eth_adm2.shp"))
    riverine = adm2[adm2["ADM2_EN"].isin(ZONE_RIVERS)].copy()
    riverine["geometry"] = riverine.geometry.simplify(0.02)
    zones = [
        {"name": z["ADM2_EN"], "pcode": z["ADM2_PCODE"],
         "rivers": ZONE_RIVERS[z["ADM2_EN"]], "rings": rings_of(z.geometry)}
        for _, z in riverine.iterrows()
    ]
    return {"regions": regions, "zones": zones}


def load_river_cells() -> list:
    try:
        data = stratus.load_blob_data(
            f"{PROJECT_PREFIX}/processed/dashboard/river_cells.json",
            stage=STAGE, container_name="projects",
        )
        return json.loads(data)["cells"]
    except Exception:
        return []


def update_run_log(issue: pd.Timestamp, rivers_status: dict, v5: dict) -> None:
    try:
        log = json.loads(stratus.load_blob_data(RUN_LOG_BLOB, stage=STAGE, container_name="projects"))
    except Exception:
        log = []
    reached = [{"station": r, "level": "OND threshold"} for r, v in rivers_status.items() if v["reached"]]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    entry = {
        "date": today,
        "issue": issue.strftime("%Y-%m-%d"),
        "checked_at": datetime.now(timezone.utc).strftime("%H:%M UTC"),
        "reached": reached,
        "v5_processed": v5["processed"],
        "issue_v5": v5.get("issued"),
        "reached_v5": [r for r, v in v5["rivers_status"].items() if v["reached"]] if v5["processed"] else None,
    }
    log = [e for e in log if e.get("date") != today]
    log.insert(0, entry)
    stratus.upload_blob_data(
        json.dumps(log[:60]).encode(), RUN_LOG_BLOB,
        stage=STAGE, container_name="projects", content_type="application/json",
    )


def load_basin_rain() -> dict | None:
    """Basin 7-day IMERG totals against each basin's possible threshold: the
    season so far from 1 October, or the last RAIN_DAYS_SHOWN days outside
    October to December."""
    try:
        daily = stratus.load_parquet_from_blob(
            f"{PROJECT_PREFIX}/processed/rainfall/basin_rainfall_live.parquet", stage=STAGE
        ).set_index("date")
        thr = stratus.load_csv_from_blob(
            f"{PROJECT_PREFIX}/processed/rainfall/possible_trigger_thresholds.csv", stage=STAGE
        ).set_index("basin")["threshold_mm"]
    except Exception as exc:
        print(f"no basin rainfall ({type(exc).__name__}): the rainfall section is left out")
        return None
    daily.index = pd.to_datetime(daily.index)
    d7 = daily.rolling(7, min_periods=7).sum().dropna(how="all")
    latest = d7.index.max()
    start = (pd.Timestamp(latest.year, 10, 1) if latest.month in OND
             else pd.Timestamp(latest.year - 1, 10, 1) if latest.month == 1
             else latest - pd.Timedelta(days=RAIN_DAYS_SHOWN - 1))
    d7 = d7[d7.index >= start]
    basins = []
    for b in [b for b in BASINS if b in d7.columns]:
        s = d7[b].dropna()
        ond = s[s.index.month.isin(OND)]
        top = ond.idxmax() if len(ond) else None
        basins.append({
            "basin": b,
            "threshold": float(thr[b]),
            "days": [{"date": t.strftime("%Y-%m-%d"), "mm": round(float(v), 1)} for t, v in s.items()],
            "latest_mm": round(float(s.iloc[-1]), 1),
            "season_max": round(float(ond.max()), 1) if top is not None else None,
            "season_max_date": top.strftime("%Y-%m-%d") if top is not None else None,
            "reached": bool(len(ond) and ond.max() >= thr[b]),
        })
    return {"to": latest.strftime("%Y-%m-%d"), "basins": basins}


def load_reanalysis_by_version() -> pd.DataFrame:
    frames = []
    for blob in ["glofas_discharge.parquet", "glofas_discharge_reporting_points.parquet"]:
        df = stratus.load_parquet_from_blob(f"{PROJECT_PREFIX}/processed/glofas/{blob}", stage=STAGE)
        df = df[df["dataset"] == "reanalysis"].copy()
        df["version"] = "v4_0"
        frames.append(df[["version", "station_id", "valid_time", "discharge"]])
    try:
        v5 = stratus.load_parquet_from_blob(
            f"{PROJECT_PREFIX}/processed/glofas/glofas_discharge_v5.parquet", stage=STAGE
        )
        v5["version"] = "v5_0"
        frames.append(v5[["version", "station_id", "valid_time", "discharge"]])
    except Exception:
        pass
    out = pd.concat(frames, ignore_index=True)
    out["valid_time"] = pd.to_datetime(out["valid_time"]).dt.normalize()
    return out


def pick_threshold_version(fc: pd.DataFrame, rean: pd.DataFrame, rivers: pd.Series) -> tuple:
    """Coherence test: a real weather anomaly shifts a whole basin by a similar
    factor, a version mismatch distorts stations by station-specific factors.
    Log-ratios are averaged per river before scoring the spread."""
    doys = set(pd.to_datetime(fc["valid_time"]).dt.dayofyear)
    window = rean[rean["valid_time"].dt.dayofyear.isin(doys)]
    fc_med = fc.groupby("station_id")["discharge"].median()
    scores = {}
    for version, g in window.groupby("version"):
        rean_med = g.groupby("station_id")["discharge"].median()
        ratio = (fc_med / rean_med).dropna()
        ratio = ratio[np.isfinite(ratio) & (ratio > 0)]
        logr = np.log(ratio).groupby(rivers).mean()
        scores[version] = float((logr - logr.median()).abs().median())
    best = min(scores, key=scores.get)
    return best, scores


def build_block(fc: pd.DataFrame, levels: pd.DataFrame, mapping: pd.DataFrame, recent: pd.DataFrame) -> tuple:
    """Station and river status for one forecast issue against one set of thresholds."""
    ens_all = fc[fc["product_type"] != "control_forecast"]
    n_members = int(ens_all.groupby(["station_id", "leadtime_days"])["number"].nunique().min()) if len(ens_all) else 0

    stations_payload = []
    for _, meta in mapping.iterrows():
        sid = meta["station_id"]
        if sid not in levels.index:
            continue
        sub = fc[fc["station_id"] == sid]
        if len(sub) == 0:
            continue
        ens = sub[sub["product_type"] != "control_forecast"]
        level = float(levels.loc[sid, "threshold_m3s"])
        river = levels.loc[sid, "river"]

        leads = []
        for lead, g in ens.groupby("leadtime_days"):
            valid = g["valid_time"].iloc[0]
            median = float(g["discharge"].median())
            leads.append({
                "lead": int(lead),
                "valid": valid.strftime("%Y-%m-%d"),
                "in_ond": valid.month in OND,
                "median": round(median, 1),
                "level": round(level, 1),
                "ratio": round(median / level, 3),
            })
        leads.sort(key=lambda x: x["lead"])
        past = recent[recent["station_id"] == sid].sort_values("valid_time")
        past_days = [{"valid": t.strftime("%Y-%m-%d"), "value": round(float(q), 1), "ratio": round(float(q) / level, 3)}
                     for t, q in zip(past["valid_time"], past["discharge"])]
        counting = [l for l in leads if l["in_ond"]]
        peak = max(counting, key=lambda l: l["ratio"]) if counting else None
        stations_payload.append({
            "id": sid,
            "label": meta["label"],
            "river": river,
            "zone": meta["zone"],
            "lat": round(float(meta["station_lat"]), 3),
            "lon": round(float(meta["station_lon"]), 3),
            "leads": leads,
            "recent": past_days,
            "peak": peak["median"] if peak else None,
            "peak_date": peak["valid"] if peak else None,
            "peak_ratio": peak["ratio"] if peak else None,
            "peak_level": peak["level"] if peak else None,
            "reached": bool(peak and peak["ratio"] >= 1),
        })

    rivers_status = {}
    for river in RIVERS:
        sts = [s for s in stations_payload if s["river"] == river]
        rivers_status[river] = {
            "reached": any(s["reached"] for s in sts),
            "in_window": any(l["in_ond"] for s in sts for l in s["leads"]),
            "n_stations": len(sts),
            "stations_over": [s["id"] for s in sts if s["reached"]],
        }
    trigger_reached = any(r["reached"] for r in rivers_status.values())
    return stations_payload, rivers_status, trigger_reached, n_members


def load_recent(blob: str) -> pd.DataFrame:
    try:
        recent = stratus.load_parquet_from_blob(f"{PROJECT_PREFIX}/processed/glofas/{blob}", stage=STAGE)
        recent["valid_time"] = pd.to_datetime(recent["valid_time"])
        return recent[recent["valid_time"] > recent["valid_time"].max() - pd.Timedelta(days=RECENT_DAYS)]
    except Exception as exc:
        print(f"no recent reanalysis in {blob} ({type(exc).__name__}): the charts show the forecast only")
        return pd.DataFrame(columns=["station_id", "valid_time", "discharge"])


def build_v5_block(mapping: pd.DataFrame) -> dict:
    """The GloFAS v5.0 forecast against the v5 thresholds (make_v5_trigger_levels.py).
    v5 never stands in for v4, and an older v5 issue is never shown as today's: when this
    run's v5 download failed (V5_FETCH, the workflow step outcome) or the block cannot be
    built, the block is {"processed": False, "reason": ...} and the page and email say
    "version 5 not processed" while version 4 is processed and shown as usual."""
    fetch = os.environ.get("V5_FETCH", "success")  # unset in a local run
    if fetch != "success":
        print(f"WARNING v5 download step: {fetch}; version 5 not processed in this run")
        return {"processed": False, "reason": "download"}
    try:
        block = _v5_block(mapping)
    except Exception as exc:  # noqa: BLE001 - v5 must never stop the v4 page and email
        print(f"WARNING v5 block failed ({type(exc).__name__}: {exc}); version 5 not processed in this run")
        return {"processed": False, "reason": "processing"}
    if block is None:
        return {"processed": False, "reason": "processing"}
    return {"processed": True, **block}


def _v5_block(mapping: pd.DataFrame) -> dict | None:
    try:
        fc = stratus.load_parquet_from_blob(
            f"{PROJECT_PREFIX}/processed/glofas/glofas_forecast_latest_v5.parquet", stage=STAGE)
        levels = stratus.load_csv_from_blob(
            f"{PROJECT_PREFIX}/processed/glofas/ond_trigger_levels_v5.csv", stage=STAGE
        ).set_index("station_id")
    except Exception as exc:
        print(f"no v5 forecast or thresholds on blob ({type(exc).__name__})")
        return None
    levels = levels[levels["river"].isin(RIVERS)]
    mapping = mapping[mapping["station_id"].isin(levels.index)]
    fc["issued_time"] = pd.to_datetime(fc["issued_time"])
    fc["valid_time"] = pd.to_datetime(fc["valid_time"])
    issue = fc["issued_time"].max()
    fc = fc[(fc["issued_time"] == issue) & fc["station_id"].isin(levels.index)]
    recent = load_recent("glofas_reanalysis_recent_v5.parquet")
    stations, status, reached, n_members = build_block(fc, levels, mapping, recent)
    if not stations:
        return None
    json.dumps(stations, allow_nan=False)  # a NaN at a v5 cell fails here, not in the page build
    print(f"v5 block: issue {issue:%Y-%m-%d}, {len(stations)} stations, "
          f"rivers reached: {[r for r, v in status.items() if v['reached']] or 'none'}")
    return {
        "issued": issue.strftime("%Y-%m-%d"),
        "n_members": n_members,
        "reanalysis_to": recent["valid_time"].max().strftime("%Y-%m-%d") if len(recent) else None,
        "trigger_reached": reached,
        "rivers_status": status,
        "stations": stations,
    }


def main() -> None:
    fc = stratus.load_parquet_from_blob(
        f"{PROJECT_PREFIX}/processed/glofas/glofas_forecast_latest.parquet", stage=STAGE
    )
    levels = stratus.load_csv_from_blob(
        f"{PROJECT_PREFIX}/processed/glofas/ond_trigger_levels.csv", stage=STAGE
    ).set_index("station_id")
    levels = levels[levels["river"].isin(RIVERS)]
    mapping = stratus.load_csv_from_blob(
        f"{PROJECT_PREFIX}/processed/glofas/station_zone_mapping_all.csv", stage=STAGE
    )
    mapping = mapping[mapping["station_id"].isin(levels.index)]

    fc["issued_time"] = pd.to_datetime(fc["issued_time"])
    fc["valid_time"] = pd.to_datetime(fc["valid_time"])
    issue = fc["issued_time"].max()
    fc = fc[(fc["issued_time"] == issue) & fc["station_id"].isin(levels.index)]

    try:
        recent = stratus.load_parquet_from_blob(
            f"{PROJECT_PREFIX}/processed/glofas/glofas_reanalysis_recent.parquet", stage=STAGE
        )
        recent["valid_time"] = pd.to_datetime(recent["valid_time"])
        recent = recent[recent["valid_time"] > recent["valid_time"].max() - pd.Timedelta(days=RECENT_DAYS)]
    except Exception as exc:
        print(f"no recent reanalysis ({type(exc).__name__}): the charts show the forecast only")
        recent = pd.DataFrame(columns=["station_id", "valid_time", "discharge"])

    rivers_series = mapping.set_index("station_id")["river"]
    matched, match_scores = pick_threshold_version(fc, load_reanalysis_by_version(), rivers_series)
    version = THRESHOLD_VERSION_PIN or matched
    print(f"thresholds: {version} (pinned) | climatology match: {matched} "
          f"(spread per version: { {k: round(v, 2) for k, v in match_scores.items()} })")
    if matched != version:
        print(f"WARNING: forecast climatology now matches {matched}, not the pinned {version}. "
              "The operational GloFAS system may have been upgraded - re-check the map viewer "
              "thresholds and update THRESHOLD_VERSION_PIN.")

    stations_payload, rivers_status, trigger_reached, n_members = build_block(fc, levels, mapping, recent)
    v5 = build_v5_block(mapping)

    payload = {
        "issued": issue.strftime("%Y-%m-%d"),
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "threshold_version": version,
        "n_members": n_members,  # fewest ensemble members at any station and lead (50 when complete)
        "reanalysis_to": recent["valid_time"].max().strftime("%Y-%m-%d") if len(recent) else None,
        "trigger_reached": trigger_reached,
        "rivers_status": rivers_status,
        "map": build_map_payload(),
        "rivers": load_river_cells(),
        "stations": stations_payload,
        "rain": load_basin_rain(),
        "v5": v5,  # GloFAS v5.0 against v5 thresholds, or {"processed": False}; v4 above is always processed
    }
    update_run_log(issue, rivers_status, v5)

    data_json = json.dumps(payload, allow_nan=False)
    stratus.upload_blob_data(
        data_json.encode(),
        f"{PROJECT_PREFIX}/processed/dashboard/dashboard_data.json",
        stage=STAGE, container_name="projects", content_type="application/json",
    )
    template = (OUT_DIR / "template.html").read_text(encoding="utf-8")
    page = template.replace("__DASHBOARD_DATA__", data_json)
    (OUT_DIR / "eth_flood_dashboard.html").write_text(page, encoding="utf-8")
    docs = HERE.parent / "docs"
    (docs / "index.html").write_text(page, encoding="utf-8")
    n_reached = [r for r, v in rivers_status.items() if v["reached"]]
    print(f"dashboard built: issue {payload['issued']}, {len(stations_payload)} stations, "
          f"rivers reached: {n_reached or 'none'} -> {docs / 'index.html'}")


if __name__ == "__main__":
    main()
