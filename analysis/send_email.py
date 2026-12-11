"""
Daily email for the Ethiopia Riverine Flood Watch (Listmonk, via ocha-relay).

One email per new GloFAS forecast issue while the forecast covers October to
December (the days the page counts), sent after make_dashboard.py from the
payload it saved (processed/dashboard/dashboard_data.json). The email states
what the page shows, for GloFAS version 5 first and version 4 below it (each
version's forecast against thresholds from the same version's reanalysis):
REACHED or NOT REACHED per river, each station's forecast peak against its
threshold, a chart of the last 30 days and the 10-day forecast; then basin
rainfall for information (rainfall does not change the river status).

Recipients: Listmonk list 103 only (decision 18 Nov 2026: the email goes to
Pauline only). Any other list id is refused.

Run modes (strict parsing, safe defaults):
  DRY_RUN=true     (default) render to analysis/email_out/ and send nothing
  TEST_EMAIL=true  (default) subject prefixed [TEST]; the send is not logged,
                   so the scheduled email for the same issue still goes out

A live send (TEST_EMAIL=false) is recorded in processed/dashboard/email_log.json
as soon as Listmonk accepts it. An email goes out when either version has a new
issue; a pair of issues already in the log is not sent again (the workflow runs
twice a day; the second run is a catch-up).
"""

import json
import os
import time
from datetime import datetime, timezone
from html import escape
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

STAGE = "dev"
PROJECT_PREFIX = "ds-aa-eth-flooding"
PAYLOAD_BLOB = f"{PROJECT_PREFIX}/processed/dashboard/dashboard_data.json"
EMAIL_LOG_BLOB = f"{PROJECT_PREFIX}/processed/dashboard/email_log.json"
PAGE_URL = "https://ocha-dap.github.io/ds-aa-eth-flooding/"
ALLOWED_LISTS = {103}  # Pauline only
DEFAULT_LIST = 103
OUT_DIR = Path(__file__).resolve().parent / "email_out"
RIVER_COLOR = {"Wabi Shebelle": "#2a78d6", "Genale Dawa": "#1baf7a"}
RIVERS = list(RIVER_COLOR)
ENSEMBLE_MEMBERS = 50  # GloFAS perturbed members; EWDS sometimes serves fewer at first

TRUE, FALSE = {"true", "1", "yes"}, {"false", "0", "no"}


def env_flag(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    if v.strip().lower() in TRUE:
        return True
    if v.strip().lower() in FALSE:
        return False
    raise ValueError(f"{name}={v!r}: expected true or false")


def target_list() -> int:
    v = (os.getenv("LISTMONK_LIST_ID") or str(DEFAULT_LIST)).strip()
    if not v.isdigit() or int(v) not in ALLOWED_LISTS:
        raise SystemExit(f"LISTMONK_LIST_ID={v!r}: this email goes to list {DEFAULT_LIST} only")
    return int(v)


# --- dates and numbers ----------------------------------------------------------------------------


def day_month(d) -> str:
    d = pd.Timestamp(d)
    return f"{d.day} {d:%b}"


def long_date(d) -> str:
    d = pd.Timestamp(d)
    return f"{d.day} {d:%B %Y}"


def pct(r) -> str:
    return "n/a" if r is None else f"{r * 100:.0f}%"


BLOCK_KEYS = ("issued", "n_members", "reanalysis_to", "trigger_reached", "rivers_status", "stations")


def v5_processed(p: dict) -> bool:
    return bool(p.get("v5")) and p["v5"].get("processed", True)


def versions(p: dict) -> list[tuple[int, dict]]:
    """(version, block) pairs, version 5 first when this run processed it. The payload keeps
    version 4 at its top level (always processed) and version 5 under "v5", which is
    {"processed": False, ...} when its download or processing failed: version 5 is then
    reported as not processed and never replaced by version 4 or by an older issue."""
    out = [(5, p["v5"])] if v5_processed(p) else []
    return out + [(4, {k: p.get(k) for k in BLOCK_KEYS})]


def v5_not_processed_line(p: dict) -> str:
    why = {"download": " (the version 5 forecast download from EWDS did not complete)",
           "processing": " (the version 5 forecast could not be processed)"}.get((p.get("v5") or {}).get("reason"), "")
    return (f"<b>GloFAS version 5: not processed in this run</b>{why}. "
            f"<b>GloFAS version 4: processed</b>, below.")


# --- chart ------------------------------------------------------------------------------------------


def chart(p: dict, path: Path) -> Path:
    """Per river, the highest station's flow as a share of its threshold: the last 30 days
    (GloFAS reanalysis) and the 10-day forecast (ensemble median)."""
    fig, axes = plt.subplots(1, 2, figsize=(9, 3.2), dpi=150, sharey=True)
    top = 1.1
    for ax, river in zip(axes, RIVERS):
        sts = [s for s in p["stations"] if s["river"] == river]
        past = pd.DataFrame([{"d": r["valid"], "r": r["ratio"]} for s in sts for r in s["recent"]])
        fut = pd.DataFrame([{"d": l["valid"], "r": l["ratio"], "ond": l["in_ond"]} for s in sts for l in s["leads"]])
        color = RIVER_COLOR[river]
        if len(past):
            g = past.assign(d=pd.to_datetime(past.d)).groupby("d").r.max()
            ax.plot(g.index, g * 100, color=color, alpha=0.45, lw=1.6, label="last 30 days (reanalysis)")
            top = max(top, g.max())
        if len(fut):
            g = fut.assign(d=pd.to_datetime(fut.d)).groupby("d").r.max()
            ax.plot(g.index, g * 100, color=color, lw=2.2, marker="o", ms=2.8, label="forecast (median)")
            top = max(top, g.max())
            out = fut[~fut.ond]
            for d in pd.to_datetime(out.d.unique()):  # forecast days outside OND do not count
                ax.axvspan(d - pd.Timedelta(hours=12), d + pd.Timedelta(hours=12), color="#e9ecef", lw=0, zorder=0)
            ax.axvline(g.index.min() - pd.Timedelta(hours=12), color="#888", lw=0.8, ls=":")  # forecast starts
        ax.axhline(100, color="#B34036", lw=1.2, ls="--")
        ax.text(0.02, 102, "threshold", color="#B34036", fontsize=8, va="bottom", transform=ax.get_yaxis_transform())
        ax.set_title(river, loc="left", fontsize=10, fontweight="bold", color="#222")
        ax.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=mdates.MO))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
        ax.tick_params(labelsize=8)
        ax.spines[["top", "right"]].set_visible(False)
    axes[0].set_ylim(0, top * 100 * 1.08)
    axes[0].set_ylabel("highest station, % of threshold", fontsize=8)
    fig.tight_layout()
    h, lab = axes[0].get_legend_handles_labels()  # below the panels, clear of the threshold label
    fig.legend(h, lab, fontsize=8, frameon=False, ncol=2, loc="upper left", bbox_to_anchor=(0.06, 0.0))
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, facecolor="white", bbox_inches="tight", pad_inches=0.12)
    plt.close(fig)
    return path


# --- body -------------------------------------------------------------------------------------------

# Inline styles only: Outlook ignores <style> blocks.
# fixed layout: every table follows its header widths, whatever the cell text
_TABLE = "border-collapse:collapse;table-layout:fixed;font-size:13px;line-height:1.35;width:100%;max-width:760px"
_TH = ("text-align:left;padding:8px 10px;background:#eef2f6;border-bottom:1px solid #c9d1da;"
       "font-weight:bold;vertical-align:bottom")
_TD = "padding:8px 10px;border-bottom:1px solid #e3e6ea;vertical-align:top"
_TDN = _TD + ";text-align:right"
_GAP = ";padding-left:22px"  # a text column that follows a number column


def header(*cols) -> str:
    """cols: (label, width %, align, extra style). Widths in the attribute too, for Outlook."""
    return "<tr>" + "".join(
        f"<th width='{w}%' style='{_TH};width:{w}%;text-align:{a}{x}'>{label}</th>" for label, w, a, x in cols
    ) + "</tr>"
_REACHED = "background-color:#c62828;color:#ffffff;font-weight:bold"
_NOT = "background-color:#c8e6c9;color:#1b5e20"
_H = "style='font-size:15px;margin:20px 0 6px'"


def forecast_span(p: dict) -> tuple[str, str]:
    """First and last forecast day that counts (October to December)."""
    days = sorted({l["valid"] for s in p["stations"] for l in s["leads"] if l["in_ond"]})
    return days[0], days[-1]


def headline(p: dict) -> str:
    reached = [r for r in RIVERS if p["rivers_status"][r]["reached"]]
    return "REACHED " + " and ".join(reached) if reached else "NOT REACHED"


def river_rows(p: dict) -> str:
    rows = []
    for river in RIVERS:
        st = p["rivers_status"][river]
        sts = [s for s in p["stations"] if s["river"] == river and s["peak_ratio"] is not None]
        top = max(sts, key=lambda s: s["peak_ratio"]) if sts else None
        state = "REACHED" if st["reached"] else "not reached"
        hi = (f"{pct(top['peak_ratio'])} at {escape(top['label'])} on {day_month(top['peak_date'])}"
              if top else "no forecast day in October to December")
        rows.append(
            f"<tr><td style='{_TD}'><b>{river}</b></td>"
            f"<td style='{_TD};text-align:center;{_REACHED if st['reached'] else _NOT}'>{state}</td>"
            f"<td style='{_TDN}'>{len(st['stations_over'])} of {st['n_stations']}</td>"
            f"<td style='{_TD}{_GAP}'>{hi}</td></tr>")
    return (f"<table style='{_TABLE}'>"
            + header(("River", 20, "left", ""), ("Status", 15, "center", ""),
                     ("Stations at or over threshold", 17, "right", ""), ("Highest forecast", 48, "left", _GAP))
            + "".join(rows) + "</table>")


def station_rows(p: dict) -> str:
    rows = []
    for river in RIVERS:
        for s in [s for s in p["stations"] if s["river"] == river]:
            if s["peak"] is None:  # no forecast day in October to December
                peak, day, ratio, level = "n/a", "", "n/a", ""
            else:
                peak, day = f"{s['peak']:,.0f}", day_month(s["peak_date"])
                ratio, level = pct(s["peak_ratio"]), f"{s['peak_level']:,.0f}"
            rows.append(
                f"<tr><td style='{_TD}'>{escape(s['label'])}</td><td style='{_TD}'>{river}</td>"
                f"<td style='{_TDN}'>{peak}</td><td style='{_TD}{_GAP}'>{day}</td>"
                f"<td style='{_TDN};{_REACHED if s['reached'] else ''}'>{ratio}</td>"
                f"<td style='{_TDN}'>{level}</td></tr>")
    return (f"<table style='{_TABLE}'>"
            + header(("Station", 34, "left", ""), ("River", 16, "left", ""),
                     ("Forecast peak (m&sup3;/s)", 14, "right", ""), ("Day", 10, "left", _GAP),
                     ("% of threshold", 12, "right", ""), ("Threshold (m&sup3;/s)", 14, "right", ""))
            + "".join(rows) + "</table>")


def rain_rows(p: dict) -> str:
    rain = p.get("rain")
    if not rain or not rain.get("basins"):
        return "<p style='font-size:13px'>Basin rainfall: no data in this run.</p>"
    rows = []
    for b in rain["basins"]:
        hi = ("no October to December day yet" if b["season_max"] is None else
              f"{b['season_max']:.0f} mm on {day_month(b['season_max_date'])} ({pct(b['season_max'] / b['threshold'])})")
        rows.append(
            f"<tr><td style='{_TD}'><b>{escape(b['basin'])}</b></td>"
            f"<td style='{_TDN}'>{b['latest_mm']:.0f} mm</td><td style='{_TDN}'>{b['threshold']:.0f} mm</td>"
            f"<td style='{_TD}{_GAP};{'background-color:#f8dcda;color:#7f1d1d' if b['reached'] else ''}'>{hi}</td></tr>")
    return (f"<table style='{_TABLE}'>"
            + header(("Basin", 20, "left", ""), ("Latest 7 days", 15, "right", ""),
                     ("Threshold", 17, "right", ""), ("Highest since 1 October", 48, "left", _GAP))
            + "".join(rows) + "</table>"
            f"<p style='font-size:12px;color:#666;margin:4px 0 0;max-width:760px'>IMERG 7-day rainfall over "
            f"each basin, to {long_date(rain['to'])}. Rainfall is shown for information: it does not change "
            f"the river status.</p>")


def members_note(p: dict) -> str:
    n = p.get("n_members")
    return "" if n is None or n >= ENSEMBLE_MEMBERS else f" of {n} of {ENSEMBLE_MEMBERS} members (the rest not yet published)"


def lead_line(v: int, b: dict) -> str:
    issued = f"version {v}, issued {long_date(b['issued'])}"
    if not any(r["in_window"] for r in b["rivers_status"].values()):
        return f"<b>NOT REACHED</b> ({issued}): no forecast day falls between 1 October and 31 December."
    first, last = forecast_span(b)
    if b["trigger_reached"]:
        rivers = " and ".join(r for r in RIVERS if b["rivers_status"][r]["reached"])
        return (f"<b>{headline(b)}</b> ({issued}): at least one station on {rivers} is forecast at or "
                f"over its threshold between {day_month(first)} and {day_month(last)}.")
    return (f"<b>NOT REACHED</b> ({issued}): no station on the Wabi Shebelle or the Genale Dawa is "
            f"forecast at or over its threshold between {day_month(first)} and {day_month(last)}.")


def version_section(v: int, b: dict, chart_url: str, newest: str) -> str:
    past_note = (f"Faint line: GloFAS version {v} reanalysis for the last 30 days, to {day_month(b['reanalysis_to'])}."
                 if b.get("reanalysis_to") else "No recent reanalysis in this run.")
    lag = ""
    if v == 4 and b["issued"] < newest:
        lag = (f" GloFAS moved to version 5 on 10 December 2026 and still produces version 4; the latest "
               f"version 4 issue on EWDS is {long_date(b['issued'])}, and EWDS adds later issues once their "
               f"archiving is complete.")
    return f"""
<h3 style='font-size:17px;margin:26px 0 4px;border-bottom:2px solid #c9d1da;padding-bottom:4px;max-width:760px'>
GloFAS version {v}: {headline(b)}</h3>
<p style='font-size:13px;color:#444;margin-top:4px;max-width:760px'>Forecast issued {long_date(b['issued'])},
ensemble median{members_note(b)}, against thresholds from the GloFAS version {v} reanalysis.{lag}</p>
<h4 {_H}>Rivers</h4>
{river_rows(b)}
<p style='margin:14px 0 0'><img src='{chart_url}' width='760' alt='GloFAS version {v}: highest station flow as a
share of its threshold, last 30 days and 10-day forecast, per river' style='width:100%;max-width:760px;height:auto'></p>
<p style='font-size:12px;color:#666;margin-top:0;max-width:760px'>{past_note} Strong line: the forecast.
Grey bands: forecast days outside October to December, which do not count.</p>
<h4 {_H}>Stations</h4>
{station_rows(b)}
"""


def render(p: dict, chart_urls: dict) -> tuple[str, str]:
    blocks = versions(p)
    newest = max(b["issued"] for _, b in blocks)
    issued = pd.Timestamp(newest)
    parts = [f"version {v}: {headline(b)}" for v, b in blocks]
    leads = "".join(f"<li style='margin-bottom:4px'>{lead_line(v, b)}</li>" for v, b in blocks)
    if not v5_processed(p):
        parts.insert(0, "version 5: not processed")
        leads = f"<li style='margin-bottom:4px'>{v5_not_processed_line(p)}</li>" + leads
    subject = f"Ethiopia riverine floods | {issued.day} {issued:%b %Y} | " + " | ".join(parts)
    sections = "".join(version_section(v, b, chart_urls[v], newest) for v, b in blocks)
    body = f"""
<ul style='font-size:15px;max-width:760px;padding-left:20px'>{leads}</ul>
<p style='font-size:13px;color:#444;margin-top:0;max-width:760px'>9 stations in the Shabelle, Afder, Liban and
Daawa zones. A river is REACHED when any of its stations is forecast at or over its threshold on a day between
1 October and 31 December. Each GloFAS version's forecast is compared with thresholds from the same version's
reanalysis.</p>
{sections}
<h3 {_H}>Basin rainfall (for information)</h3>
{rain_rows(p)}
<p style='font-size:13px;margin-top:18px'><a href='{PAGE_URL}'>Ethiopia Riverine Flood Watch</a>:
map, charts and how the thresholds were set.</p>
<p style='font-size:12px;color:#666;max-width:760px'>Monitoring only: there is no official trigger behind
these thresholds and nothing is released when a river is REACHED. Thresholds: GloFAS reanalysis of the same
version, October to December 2003 to 2025. All values are model quantities, not gauge readings.</p>
"""
    return subject, body


# --- send log -----------------------------------------------------------------------------------------


def read_log() -> list:
    import ocha_stratus as stratus

    from azure.core.exceptions import ResourceNotFoundError

    try:
        return json.loads(stratus.load_blob_data(EMAIL_LOG_BLOB, stage=STAGE, container_name="projects"))
    except ResourceNotFoundError:  # the first run: no log yet. Any other error stops the run.
        return []


def write_log(log: list) -> None:
    import ocha_stratus as stratus

    stratus.upload_blob_data(json.dumps(log[-200:], indent=1).encode(), EMAIL_LOG_BLOB,
                             stage=STAGE, container_name="projects", content_type="application/json")


def verify_delivery(client, cid: int, attempts: int = 12, delay: float = 5.0) -> None:
    """Log what Listmonk reports. The shared instance's sent count is unreliable both ways
    (0 sent for emails that arrived), so this never fails the run or re-sends."""
    sent = to_send = 0
    status = ""
    for _ in range(attempts):
        time.sleep(delay)
        c = client.get_campaign(cid)
        c = c.get("data", c)
        sent, to_send, status = c.get("sent", 0), c.get("to_send", 0), c.get("status", "")
        if to_send and sent >= to_send:
            print(f"campaign {cid}: Listmonk reports {sent}/{to_send} sent")
            return
    print(f"WARNING campaign {cid}: Listmonk reports {sent}/{to_send} sent after "
          f"{attempts * delay:.0f} s (status {status}); the count is unreliable, check the inbox")


# --- main -----------------------------------------------------------------------------------------------


def load_payload() -> dict:
    local = os.getenv("DASHBOARD_PAYLOAD")  # a local JSON file, for testing
    if local:
        return json.loads(Path(local).read_text(encoding="utf-8"))
    import ocha_stratus as stratus

    return json.loads(stratus.load_blob_data(PAYLOAD_BLOB, stage=STAGE, container_name="projects"))


def main() -> None:
    dry = env_flag("DRY_RUN", True)
    test = env_flag("TEST_EMAIL", True)
    list_id = target_list()
    print(f"email mode: DRY_RUN={dry} TEST_EMAIL={test} list={list_id}")
    p = load_payload()
    blocks = versions(p)
    issued = p["issued"]  # version 4 issue (the log key kept from before version 5)
    issued_v5 = p["v5"]["issued"] if v5_processed(p) else None
    tag = f"v5 {issued_v5}, v4 {issued}"
    newest = max((b for _, b in blocks), key=lambda b: b["issued"])
    # the newest issue decides: a version 4 issue held back on EWDS stays in the window after the season
    if not any(r["in_window"] for r in newest["rivers_status"].values()):
        print(f"issues {tag}: the newest issue has no forecast day in October to December, no email")
        return
    log = [] if test else read_log()
    if any(e.get("issued") == issued and e.get("issued_v5") == issued_v5 for e in log):
        print(f"issues {tag}: email already sent (or its send started), nothing to do")
        return
    final = env_flag("EMAIL_FINAL_RUN", True)
    if issued_v5 is None and not final:
        print(f"issues {tag}: version 5 not processed; the email waits for the catch-up run")
        return
    short = [v for v, b in blocks if b.get("n_members") is not None and b["n_members"] < ENSEMBLE_MEMBERS]
    if short and not final:
        print(f"issues {tag}: version {short} short of {ENSEMBLE_MEMBERS} members; the email waits for the catch-up run")
        return
    if issued_v5 is not None and issued_v5 < issued and not final:
        print(f"issues {tag}: version 5 behind version 4; the email waits for the catch-up run")
        return

    pngs = {v: chart(b, OUT_DIR / f"eth_flood_watch_{b['issued']}_v{v}.png") for v, b in blocks}
    if dry:
        subject, body = render(p, {v: png.name for v, png in pngs.items()})
        html = OUT_DIR / f"eth_flood_watch_{max(b['issued'] for _, b in blocks)}.html"
        html.write_text(f"<h2>{escape(subject)}</h2>{body}", encoding="utf-8")
        print(f"DRY_RUN: wrote {html}; subject {subject!r}; not sent")
        return

    from ocha_relay.listmonk import ListmonkClient

    client = ListmonkClient.from_env()
    urls = {v: client.upload_media(png.read_bytes(), png.name) for v, png in pngs.items()}
    subject, body = render(p, urls)
    name = f"eth-flood-watch-{issued_v5 or issued}"
    if test:
        subject, name = f"[TEST] {subject}", f"[test] {name}"
    cid = client.create_campaign(name=name, subject=subject, body=body, list_ids=[list_id])
    if not test:
        # recorded BEFORE sending: if the send or anything after it fails, the catch-up run
        # does not send the issue again (a possible missed email, never a duplicate)
        log.append({"issued": issued, "issued_v5": issued_v5, "campaign": cid, "list": list_id, "subject": subject,
                    "send_started": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")})
        write_log(log)
    client.send_campaign(cid, skip_confirmation=True)
    print(f"sent campaign {cid} to list {list_id}: {subject}")
    try:
        verify_delivery(client, cid)
    except Exception as err:  # noqa: BLE001 - the email is out; the check only adds to the log
        print(f"WARNING campaign {cid}: delivery check failed ({type(err).__name__}: {err})")


if __name__ == "__main__":
    main()
