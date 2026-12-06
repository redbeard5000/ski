#!/usr/bin/env python3
"""Check every resort, save SNOTEL readings for the app, and push powder alerts via ntfy.

Standard library only. Resort list comes from site/index.html, so there is one place to edit.
Environment: NTFY_TOPIC, NOTIFY (true/false), TEST (true/false), POWDER_INCHES, APP_URL.
"""
import json
import os
import re
import statistics
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DENVER = ZoneInfo("America/Denver")
UA = {"User-Agent": "family-powder-app (personal use)"}
MODELS = ["gfs_seamless", "ecmwf_ifs025", "gem_seamless", "icon_seamless"]
NBM = "ncep_nbm_conus"  # supplies its own snow ratio


def get_json(url):
    last = None
    for _ in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return json.load(r)
        except Exception as e:  # network errors are retried, then reported
            last = e
    raise last


def load_config():
    html = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    return json.loads(re.search(r'id="config">(.*?)</script>', html, re.S).group(1))


def bucket_hours(hours, min_hours):
    """hours = [(utc start of hour, inches)]. Totals for the 24h ending 6 a.m. Denver."""
    total, count = {}, {}
    for start, inches in hours:
        if inches is None:
            continue
        day = (start + timedelta(hours=18)).astimezone(DENVER).date()
        total[day] = total.get(day, 0) + inches
        count[day] = count.get(day, 0) + 1
    return {d: v for d, v in total.items() if count[d] >= min_hours}


def snow_ratio(c):
    """Kuchera formula applied to 2 m temperature (deg C), held between 5 and 18 to 1."""
    x = -1.99 - c
    return min(18, max(5, 12 + (2 * x if x < 0 else x)))


def model_set(resorts, models):
    q = urllib.parse.urlencode({
        "latitude": ",".join(str(r["lat"]) for r in resorts),
        "longitude": ",".join(str(r["lon"]) for r in resorts),
        "elevation": ",".join(str(r["elev"]) for r in resorts),
        "hourly": "snowfall,temperature_2m", "models": ",".join(models), "precipitation_unit": "inch",
        "timeformat": "unixtime", "timezone": "America/Denver", "past_days": 2, "forecast_days": 4,
    })
    res = get_json("https://api.open-meteo.com/v1/forecast?" + q)
    res = res if isinstance(res, list) else [res]
    out = {}
    for r, loc in zip(resorts, res):
        hourly, sources = loc["hourly"], []
        for m in models:
            # Field names carry the model name only when more than one model is requested.
            def field(f):
                return hourly.get(f"{f}_{m}") or (hourly.get(f) if len(models) == 1 else None)
            vals, temps = field("snowfall"), field("temperature_2m")
            if not vals:
                continue
            if m != NBM and temps:
                # Open-Meteo uses a flat 7 to 1; replace it with the temperature estimate.
                vals = [v if v is None or c is None else v * snow_ratio(c) / 7 for v, c in zip(vals, temps)]
            starts = [datetime.fromtimestamp(x - 3600, timezone.utc) for x in hourly["time"]]
            sources.append(bucket_hours(zip(starts, vals), 20))
        out[r["id"]] = sources
    return out


def model_forecasts(resorts):
    out = model_set(resorts, MODELS)
    try:  # asked for separately so a problem with NBM cannot take down the others
        for rid, sources in model_set(resorts, [NBM]).items():
            out[rid] += sources
    except Exception as e:
        print("WARNING: NBM:", e, file=sys.stderr)
    return out


def nws_forecast(r):
    pt = get_json(f"https://api.weather.gov/points/{r['lat']:.4f},{r['lon']:.4f}")
    snow = get_json(pt["properties"]["forecastGridData"])["properties"]["snowfallAmount"]
    per = 39.3701 if snow.get("uom", "").endswith(":m") else 1 / 25.4
    hours = []
    for v in snow["values"]:
        start, dur = v["validTime"].split("/")
        m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?)?", dur)
        if not m or v["value"] is None:
            continue
        n = int(m.group(1) or 0) * 24 + int(m.group(2) or 0)
        t0 = datetime.fromisoformat(start.replace("Z", "+00:00"))
        hours += [(t0 + timedelta(hours=h), v["value"] * per / n) for h in range(n)]
    today = datetime.now(DENVER).date()
    return {d: x for d, x in bucket_hours(hours, 18).items() if d > today}


def snotel(resorts):
    """24-hour snow depth change at each resort's nearby gauge."""
    ids = {f"{r['snotel']}:CO:SNTL": r["id"] for r in resorts if r.get("snotel")}
    now = datetime.now(DENVER)
    mst = timezone(timedelta(hours=-7))
    std_now = now.astimezone(mst).replace(tzinfo=None)
    cur = now.date() + timedelta(days=1 if now.hour >= 6 else 0)  # window ending 6 a.m. on this date is running

    def six_am(d):
        return datetime.combine(d, datetime.min.time().replace(hour=6), DENVER).astimezone(mst).replace(tzinfo=None)

    cur_start, prev_start = six_am(cur) - timedelta(hours=24), six_am(cur) - timedelta(hours=48)
    q = urllib.parse.urlencode({
        "stationTriplets": ",".join(ids), "elements": "SNWD", "duration": "HOURLY",
        "beginDate": (now - timedelta(days=2)).strftime("%Y-%m-%d"),
        "endDate": (now + timedelta(days=1)).strftime("%Y-%m-%d"),  # a bare date means 00:00
    })
    out = {}
    for station in get_json("https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data?" + q):
        rid = ids.get(station.get("stationTriplet"))
        if not rid or not station.get("data"):
            continue
        series = {}
        for v in station["data"][0].get("values", []):
            if v.get("value") is not None:
                series[datetime.fromisoformat(v["date"])] = v["value"]
        if not series:
            continue
        latest = max(series)
        # Gauge clocks are local standard time; reject anything more than ~6h old.
        if std_now - latest > timedelta(hours=6):
            continue

        def at(t0):
            """Depth reading closest to t0, if one is within 90 minutes."""
            near = min(series, key=lambda k: abs(k - t0))
            return series[near] if abs(near - t0) <= timedelta(minutes=90) else None

        def change(t0, t1):
            x, y = at(t0), (series[latest] if t1 is None else at(t1))
            if x is None or y is None or abs(y - x) > 48:  # missing data or sensor glitch
                return None
            return round(y - x)

        c24 = change(latest - timedelta(hours=24), None)
        if c24 is None or series[latest] < 0:
            continue
        entry = {"change24": c24, "depth": round(series[latest]),
                 "time": latest.strftime("%-m/%-d %-I %p")}
        # Same 24h-ending-6-a.m. windows the app uses for forecasts.
        sofar = change(cur_start, None)      # the window that is still running
        night = change(prev_start, cur_start)  # the last finished window
        if sofar is not None:
            entry["sofar"] = sofar
        if night is not None:
            entry["night"] = night
        out[rid] = entry
    return out


def send(topic, title, body):
    headers = {**UA, "Title": title, "Tags": "snowflake", "Priority": "high"}
    if os.environ.get("APP_URL"):
        headers["Click"] = os.environ["APP_URL"]
    req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode(), headers=headers)
    urllib.request.urlopen(req, timeout=30).close()


def pass_note(r, day, cfg):
    def out(p):
        return (not p or any(a <= str(day) <= b for a, b in p.get("blackout", []))
                or ("only" in p and not any(a <= str(day) <= b for a, b in p["only"])))
    missing = [n for n, p in (("Dad", r["dad"]), ("Mom", r["mom"]),
                              ("Kids", {"blackout": [] if r.get("kidsFree") else cfg["passportBlackout"]})) if out(p)]
    return "all on pass" if not missing else "ticket needed: " + ", ".join(missing)


def build_message(cfg, forecasts, observed, now, threshold):
    today = now.date()
    morning = now.hour < 12
    finished = morning and now.hour >= 6   # this morning's 6 a.m. window is over and has gauge totals
    days = ([today + timedelta(1)] if finished else [today, today + timedelta(1)]) if morning else [today + timedelta(1), today + timedelta(2)]
    lines = []
    if finished:
        for r in cfg["resorts"]:
            o = observed.get(r["id"])
            if o and o.get("night") is not None and o["night"] >= threshold:
                lines.append(f"Measured this morning at {r['name']}: +{o['night']}\" ({pass_note(r, today, cfg)})")
        lines.sort(key=lambda s: -int(re.search(r'\+(\d+)', s).group(1)))
    for day in days:
        hits = []
        for r in cfg["resorts"]:
            vals = [s[day] for s in forecasts.get(r["id"], []) if day in s]
            if vals and statistics.median(vals) >= threshold:
                hits.append((statistics.median(vals), r))
        for inches, r in sorted(hits, key=lambda h: -h[0]):
            lines.append(f"{day:%a %-m/%-d} forecast: {r['name']} {inches:.0f}\" ({pass_note(r, day, cfg)})")
    if morning and not finished:
        for r in cfg["resorts"]:
            o = observed.get(r["id"])
            if o and o["change24"] >= threshold:
                lines.insert(0, f"Measured near {r['name']}: +{o['change24']}\" in 24h ({pass_note(r, today, cfg)})")
    return "\n".join(lines[:30])


def main():
    cfg = load_config()
    # Alert only where the kids and at least one parent have pass access.
    cfg["resorts"] = [r for r in cfg["resorts"] if r["state"] == "CO" and r.get("kids", True) and (r["dad"] or r["mom"])]
    resorts = cfg["resorts"]
    threshold = float(os.environ.get("POWDER_INCHES") or 5)
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    errors = []

    observed, window = {}, None
    try:
        observed = snotel(resorts)
        window = (datetime.now(DENVER).date() + timedelta(days=1 if datetime.now(DENVER).hour >= 6 else 0)).isoformat()
    except Exception as e:
        errors.append(f"SNOTEL: {e}")
    path = ROOT / "site" / "data" / "observed.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"generated": datetime.now(timezone.utc).isoformat(), "day": window, "resorts": observed}))

    forecasts = {r["id"]: [] for r in resorts}
    try:
        for rid, sources in model_forecasts(resorts).items():
            forecasts[rid] += sources
    except Exception as e:
        errors.append(f"Open-Meteo: {e}")
    for r in resorts:
        try:
            forecasts[r["id"]].append(nws_forecast(r))
        except Exception as e:
            errors.append(f"NOAA {r['name']}: {e}")

    message = build_message(cfg, forecasts, observed, datetime.now(DENVER), threshold)
    print(message or f"No {threshold:g}\"+ powder right now.")
    for e in errors:
        print("WARNING:", e, file=sys.stderr)

    if os.environ.get("TEST") == "true":
        if not topic:
            sys.exit("NTFY_TOPIC secret is not set")
        send(topic, "Powder app test", "Alerts are working.\n" + (message or "No powder right now."))
    elif os.environ.get("NOTIFY") == "true":
        if not topic:
            sys.exit("NTFY_TOPIC secret is not set")
        if message:
            send(topic, f"Powder alert ({threshold:g}in+)", message)

    # Fail loudly (GitHub emails you) when there is no forecast at all, so silence never means "broken".
    if not any(forecasts.values()):
        sys.exit("No forecast data from any source")


if __name__ == "__main__":
    main()
