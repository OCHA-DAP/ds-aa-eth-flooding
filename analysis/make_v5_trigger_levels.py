"""
v5 station thresholds for the watch page's GloFAS v5 section.

Same construction as notebook 04 (v4) and notebook 05 (v5 test): per station,
the OND seasonal maximum 2003-2025 normalised by its median; per river, the
highest normalised peak among its stations; each river's threshold ratio is
its TOP_N-th highest season, lowered within the overall activation years.
Station threshold = ratio x station median OND seasonal maximum.

Writes processed/glofas/ond_trigger_levels_v5.csv (same columns as the v4
ond_trigger_levels.csv). Run by hand; prints the ranked seasons per river.
"""

import ocha_stratus as stratus
import pandas as pd

STAGE = "dev"
PROJECT_PREFIX = "ds-aa-eth-flooding"
OND = [10, 11, 12]
YEARS = list(range(2003, 2026))
TOP_N = {"Wabi Shebelle": 4, "Genale Dawa": 2}  # v5 (10 Dec 2026): rivers 5 seasons, with rainfall 8 of 23 = 1-in-3.0
RIVER_OF = {
    "station_1": "Wabi Shebelle", "station_2": "Wabi Shebelle", "station_3": "Wabi Shebelle",
    "station_4": "Wabi Shebelle", "G1904": "Wabi Shebelle",
    "RP_4045_0535": "Genale Dawa", "RP_4205_0415": "Genale Dawa",
    "station_5": "Genale Dawa", "dawa_1": "Genale Dawa",
}
RIVERS = ["Wabi Shebelle", "Genale Dawa"]
OUT = f"{PROJECT_PREFIX}/processed/glofas/ond_trigger_levels_v5.csv"


def river_record():
    som = stratus.load_parquet_from_blob(
        f"{PROJECT_PREFIX}/processed/glofas/glofas_discharge_v5.parquet", stage=STAGE)
    nb_ = stratus.load_parquet_from_blob(
        f"{PROJECT_PREFIX}/processed/glofas/glofas_discharge_newbasins_ond_v5.parquet", stage=STAGE)
    rean = pd.concat([som[["station_id", "valid_time", "discharge"]],
                      nb_[["station_id", "valid_time", "discharge"]]], ignore_index=True)
    rean["valid_time"] = pd.to_datetime(rean["valid_time"]).dt.normalize()
    rean["date"] = rean["valid_time"] - pd.Timedelta(days=1)
    rean = rean.sort_values("valid_time").drop_duplicates(["station_id", "date"], keep="last")
    ond = rean[rean["date"].dt.month.isin(OND) & rean["date"].dt.year.isin(YEARS)
               & rean["station_id"].isin(RIVER_OF)]
    daily = ond.pivot(index="date", columns="station_id", values="discharge")
    seas_max = daily.groupby(daily.index.year).max()
    med_max = seas_max.median()
    norm = seas_max / med_max
    river_stat = pd.DataFrame({
        r: norm[[s for s, rr in RIVER_OF.items() if rr == r and s in norm.columns]].max(axis=1)
        for r in RIVERS})
    return med_max, river_stat


def ratios(river_stat, top_n):
    first = pd.Series({r: river_stat[r].sort_values(ascending=False).iloc[top_n[r] - 1] for r in RIVERS})
    union = set(river_stat.index[river_stat.ge(first, axis=1).any(axis=1)])
    adj = {}
    for r in RIVERS:
        ranked = river_stat[r].sort_values(ascending=False)
        keep = list(ranked.index[:top_n[r]])
        for y in ranked.index[top_n[r]:]:
            if y not in union:
                break
            keep.append(y)
        adj[r] = ranked.loc[keep].min()
    return pd.Series(adj)[RIVERS]


def main(save=True):
    med_max, river_stat = river_record()
    for r in RIVERS:
        print(r, [(int(y), round(float(v), 3)) for y, v in river_stat[r].sort_values(ascending=False).head(8).items()])
    ratio = ratios(river_stat, TOP_N)
    act = river_stat.ge(ratio, axis=1)
    for r in RIVERS:
        print(f"{r}: ratio {ratio[r]:.3f}, seasons {sorted(int(y) for y in act.index[act[r]])}")
    print("either river:", sorted(int(y) for y in act.index[act.any(axis=1)]))
    levels = pd.DataFrame({
        "station_id": med_max.index,
        "river": [RIVER_OF[s] for s in med_max.index],
        "median_ond_max_m3s": med_max.round(1).values,
    })
    levels["threshold_m3s"] = (levels["median_ond_max_m3s"] * levels["river"].map(ratio)).round(1)
    print(levels.to_string(index=False))
    if save:
        stratus.upload_csv_to_blob(levels, OUT, stage=STAGE)
        print("saved", OUT)
    return river_stat


if __name__ == "__main__":
    import sys
    main(save="--save" in sys.argv)
