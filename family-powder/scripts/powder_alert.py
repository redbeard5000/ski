#!/usr/bin/env python3
"""Check every resort, save SNOTEL readings for the app, and push powder alerts via ntfy.

Standard library only. Resort list comes from site/index.html, so there is one place to edit.
Environment: NTFY_TOPIC, NOTIFY (true/false), TEST (true/false), POWDER_INCHES, APP_URL,
ANTHROPIC_API_KEY (optional: lets the script write a 1-2 sentence summary of the OpenSnow Colorado post).
"""
import html as htmllib
import json
import os
import time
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
        "timeformat": "unixtime", "timezone": "America/Denver", "past_days": 4, "forecast_days": 9,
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
        "stationTriplets": ",".join(ids), "elements": "SNWD,WTEQ", "duration": "HOURLY",
        "beginDate": (now - timedelta(days=5)).strftime("%Y-%m-%d"),
        "endDate": (now + timedelta(days=1)).strftime("%Y-%m-%d"),  # a bare date means 00:00
    })
    out = {}
    for station in get_json("https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data?" + q):
        rid = ids.get(station.get("stationTriplet"))
        if not rid or not station.get("data"):
            continue
        by_el = {}
        for blk in station["data"]:
            code = (blk.get("stationElement") or {}).get("elementCode")
            by_el[code] = {datetime.fromisoformat(v["date"]): v["value"]
                           for v in blk.get("values", []) if v.get("value") is not None}
        series = by_el.get("SNWD") or {}
        swe = by_el.get("WTEQ") or {}
        if not series:
            continue
        latest = max(series)
        # Gauge clocks are local standard time; reject anything more than ~6h old.
        if std_now - latest > timedelta(hours=6):
            continue

        def at(t0, ser=series):
            """Reading closest to t0, if one is within 90 minutes."""
            if not ser:
                return None
            near = min(ser, key=lambda k: abs(k - t0))
            return ser[near] if abs(near - t0) <= timedelta(minutes=90) else None

        def change(t0, t1):
            x, y = at(t0), (series[latest] if t1 is None else at(t1))
            if x is None or y is None or abs(y - x) > 48:  # missing data or sensor glitch
                return None
            return round(y - x)

        def fell(t0, t1):
            """New snow: depth change, or water gain at ~10:1 when settling hides it."""
            d = change(t0, t1)
            w0, w1 = at(t0, swe), at(t1, swe)
            if d is None:
                return None
            if w0 is not None and w1 is not None and w1 > w0:
                d = max(d, round((w1 - w0) * 10))
            return d

        c24 = change(latest - timedelta(hours=24), None)
        if c24 is None or series[latest] < 0:
            continue
        entry = {"change24": c24, "depth": round(series[latest]),
                 "time": latest.strftime("%-m/%-d %-I %p")}
        # Same 24h-ending-6-a.m. windows the app uses for forecasts.
        sofar = change(cur_start, None)      # the window that is still running
        if sofar is not None:
            entry["sofar"] = sofar
        # The three finished windows, keyed by the date of the 6 a.m. they end on.
        hist = {}
        for n in (1, 2, 3):
            end = cur - timedelta(days=n)
            v = fell(six_am(end) - timedelta(hours=24), six_am(end))
            if v is not None:
                hist[end.isoformat()] = v
        if hist:
            entry["hist"] = hist
            night = hist.get((cur - timedelta(days=1)).isoformat())
            if night is not None:
                entry["night"] = night
        out[rid] = entry
    return out


JOEL_URL = "https://opensnow.com/dailysnow/colorado"


def joel_post():
    """Headline, date and (when an API key is set) a short own-words summary of Joel Gratz's
    OpenSnow Colorado Daily Snow. Only the headline and the summary are kept, never his text."""
    req = urllib.request.Request(JOEL_URL, headers={"User-Agent": "Mozilla/5.0 (family-powder-app, personal use)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", "replace")
    raw = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", raw)
    text = htmllib.unescape(re.sub(r"(?s)<[^>]+>", "\n", raw))
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    skip = {"add alert", "add to favorites", "colorado daily snow", "colorado", "summary"}
    try:
        i = next(k for k, ln in enumerate(lines) if ln.lower() == "summary")
    except StopIteration:
        raise RuntimeError("no Summary section on the page")
    headline = next((ln for ln in reversed(lines[:i]) if ln.lower() not in skip and len(ln) < 120), "")
    body = []
    for ln in lines[i + 1:]:
        if ln.lower().startswith("short term forecast") or ln.lower().startswith("about our forecaster"):
            break
        body.append(ln)
    body = " ".join(body)[:3000]
    when = re.search(r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4}",
                     " ".join(lines[max(0, i - 8):i + 1]))
    return {"headline": headline, "date": when.group(0) if when else "", "url": JOEL_URL, "body": body}


def blend(data_text, joel):
    """With an API key: one 1-2 sentence storm story that folds Joel's outlook into the app's own data read."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key or not joel or not joel.get("body"):
        return None
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps({
            "model": "claude-haiku-5-5", "max_tokens": 200,
            "messages": [{"role": "user", "content":
                "Write the storm story for a Colorado ski family's weather app in 1 or 2 plain sentences, under 55 words. "
                "Cover what just fell, whether the storm is lingering or over, where and when the next best snow is, and how "
                "confident the outlook is. Use the DATA READ as the facts and fold in the forecaster's view where it adds "
                "something (say 'Joel' once if you use it). Own words only: no quotes, no hype, no emoji. Reply with the "
                "sentences only.\n\nDATA READ: " + (data_text or "none") + "\n\nFORECASTER'S POST (Joel Gratz, OpenSnow): " + joel["body"]}],
        }).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)["content"][0]["text"].strip()


def read_of_the_day(cfg, forecasts, observed, now):
    """Two plain sentences on the pattern: what just fell, whether the storm lingers, what is next, how sure.
    Built only from the app's own data (gauges, model estimates, forecasts), no outside text."""
    cur = now.date() + timedelta(days=1 if now.hour >= 6 else 0)   # window ending 6 a.m. on this date is running
    rs = cfg["resorts"]
    early = now.hour < 6          # the 6 a.m. window ending today is almost done: use its gauge total so far
    past = [cur - timedelta(days=n) for n in ((2, 1, 0) if early else (3, 2, 1))]
    fut = [cur + timedelta(days=k) for k in range(1 if early else 0, 9 if early else 8)]

    def measured(rid, d):
        o = observed.get(rid) or {}
        return o.get("sofar") if early and d == cur else (o.get("hist") or {}).get(d.isoformat())

    def resort_vals(rid, d):
        return [src[d] for src in forecasts.get(rid, []) if d in src]

    def mean(xs):
        xs = [x for x in xs if x is not None]
        return sum(xs) / len(xs) if xs else None

    # What the gauges measured vs what the models estimated for the same mornings
    gauged = [r for r in rs if any(measured(r["id"], d) is not None for d in past)]
    meas, est = [], []
    for d in past:
        m = mean([measured(r["id"], d) for r in gauged])
        e = mean([statistics.median(v) for r in gauged if (v := [x for x in resort_vals(r["id"], d)])] or [None])
        meas.append(m); est.append(e)
    # Forecast for each coming morning: average of the resorts' middle values, plus how much the sources disagree
    fc = []
    for d in fut:
        mids, spreads, top = [], [], None
        for r in rs:
            v = resort_vals(r["id"], d)
            if not v:
                continue
            mid = statistics.median(v)
            mids.append(mid); spreads.append(max(v) - min(v))
            if top is None or mid > top[0]:
                top = (mid, r["name"])
        fc.append({"d": d, "avg": mean(mids), "spread": mean(spreads), "top": top})
    have = [f for f in fc if f["avg"] is not None]
    if not have and not any(m is not None for m in meas):
        return None

    def amt(x):
        return f'{x:.0f}"' if x >= 1.5 else ('under 1"' if x < 0.5 else 'about 1"')

    # ---- sentence 1: what just happened, and is it a fluke ----
    got = [m for m in meas if m is not None]
    last_m, last_e = meas[-1], est[-1]
    if got:
        series = ", ".join(f"+{max(0, round(m))}\"" for m in got)
        trend = ("building" if len(got) > 1 and got[-1] >= got[0] + 1 else
                 "fading" if len(got) > 1 and got[-1] <= got[0] - 1 else "steady")
        s1 = f"Gauges read {series} the last {len(got)} mornings ({trend}{'; latest is overnight so far' if early else ''})"
        if last_m is not None and last_e is not None:
            if last_e - last_m >= 2 and last_m < 0.5 * last_e:
                s1 += f", well under the {last_e:.0f}\" the models estimated"
            elif last_m - last_e >= 2 and last_m > 2 * last_e:
                s1 += f", well over the {last_e:.0f}\" the models estimated"
        nxt = have[:2]
        soon = mean([f["avg"] for f in nxt]) if nxt else None
        if soon is not None and last_m is not None:
            if soon >= 1.5 and last_m >= 1.5:
                s1 += f"; storm is lingering, about {amt(soon)} more over the next two mornings"
            elif soon < 1 and last_m >= 2:
                s1 += "; storm has moved out"
        sentence1 = s1 + "."
    else:
        sentence1 = "No fresh gauge readings today."

    # ---- sentence 2: what is next, and how sure ----
    thr = float(os.environ.get("POWDER_INCHES") or 5)
    best = max(have, key=lambda f: f["avg"]) if have else None
    if best and best["avg"] >= 1.5:
        spread_ratio = (best["spread"] or 0) / (best["avg"] + 0.5)
        sure = "models agree" if spread_ratio < 0.7 else "models disagree, so a hint only" if spread_ratio > 1.2 else "models partly agree"
        top = f" (up to {best['top'][0]:.0f}\" at {best['top'][1]})" if best["top"] and best["top"][0] >= thr else ""
        later = [f for f in have if f["d"] > best["d"]]
        tail = ", with more after" if later and max(f["avg"] for f in later) >= 1.5 else ""
        sentence2 = f"Best morning ahead: {best['d']:%a %-m/%-d}, about {amt(best['avg'])}{top}; {sure}{tail}."
    else:
        sentence2 = "No meaningful snow in the next week."
    return f"{sentence1} {sentence2}"


def existing_read(today):
    """The summary the 5 a.m. run published, so later runs keep it all day."""
    base = os.environ.get("APP_URL", "").strip()
    if not base:
        return None
    try:
        j = get_json(base.rstrip("/") + "/data/summary.json")
        return j if j.get("date") == today.isoformat() and j.get("text") else None
    except Exception:
        return None


STATE_SLUG = {"CO": "colorado", "UT": "utah", "WY": "wyoming", "CA": "california", "OR": "oregon",
              "NM": "new-mexico", "AZ": "arizona", "NV": "nevada"}
ALIASES = {"bigbear": ["snow summit", "bear mountain", "big bear"], "snowbowl": ["arizona snowbowl", "snowbowl"],
           "palisades": ["palisades tahoe", "palisades", "squaw valley"], "bachelor": ["bachelor"],
           "taos": ["taos"], "sandia": ["sandia peak", "sandia"], "sierra": ["sierra at tahoe", "sierra"]}


def norm_name(n):
    n = re.sub(r"\(.*?\)", " ", n.lower()).replace("&", " ").replace("-", " ").replace(".", " ")
    words = [w for w in re.split(r"[^a-z]+", n) if w and w not in
             {"ski", "area", "resort", "mountain", "mountains", "mt", "mtn", "the", "and", "at", "of"}]
    return " ".join(words)


def parse_ots(html):
    """Rows of (name, base inches, lifts open, lifts total, runs open, runs total, 3-day snowfall)
    from an OnTheSnow state report page. Works on the visible text so small markup changes do not break it."""
    html = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", html)
    toks = [re.sub(r"\s+", " ", t).strip() for t in htmllib.unescape(re.sub(r"(?s)<[^>]+>", "\n", html)).split("\n")]
    toks = [t for t in toks if t]
    merged = []
    for t in toks:                                   # "9" "/" "24" -> "9 / 24"
        if t == "/" and merged and len(merged) >= 1 and merged[-1].isdigit():
            merged.append("/")
        elif merged and merged[-1] == "/" and t.isdigit() and len(merged) >= 2 and merged[-2].isdigit():
            merged.pop(); a = merged.pop(); merged.append(f"{a} / {t}")
        else:
            merged.append(t)
    pair = re.compile(r"^(\d+) ?/ ?(\d+)$")
    base_re = re.compile(r"^(\d+) ?(?:\"|in|inches)?$|^[-\u2013\u2014]+$|^(?:N/?A|n/?a)$")
    junk = {"open", "closed", "hold", "scheduled", "base", "lifts open", "runs open"}
    rows, seen = [], set()
    for i, t in enumerate(merged):
        m = pair.match(t)
        if not m or i < 2 or i + 1 >= len(merged) or not pair.match(merged[i + 1]):
            continue
        b = base_re.match(merged[i - 1])
        if not b:
            continue
        name = next((x for x in reversed(merged[max(0, i - 5):i - 1]) if re.search(r"[A-Za-z]{3}", x) and x.lower() not in junk), None)
        if not name or name in seen:
            continue
        seen.add(name)
        runs = pair.match(merged[i + 1])
        snow3 = re.match(r"^(\d+(?:\.\d+)?)", merged[i + 2]) if i + 2 < len(merged) else None
        rows.append({"name": name, "base": int(b.group(1)) if b.group(1) else None,
                     "lifts": [int(m.group(1)), int(m.group(2))], "runs": [int(runs.group(1)), int(runs.group(2))],
                     "snow3": float(snow3.group(1)) if snow3 else None})
    return rows


def conditions(resorts):
    """Resort-reported base depth and lifts open, from OnTheSnow's state report pages."""
    out, rows_total, problems = {}, 0, []
    states = sorted({st for r in resorts for st in r["state"].split("/")})
    pages = {}
    for st in states:
        slug = STATE_SLUG.get(st)
        if not slug:
            continue
        try:
            req = urllib.request.Request(f"https://www.onthesnow.com/{slug}/skireport",
                                         headers={"User-Agent": "Mozilla/5.0 (family-powder-app, personal use)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                pages[st] = parse_ots(r.read().decode("utf-8", "replace"))
            rows_total += len(pages[st])
        except Exception as e:
            problems.append(f"{st}: {e}")
        time.sleep(1)
    allrows = [row for rows in pages.values() for row in rows]
    keyed = {}
    for row in allrows:
        keyed.setdefault(norm_name(row["name"]), row)
    for r in resorts:
        cands = [norm_name(r["name"])] + [norm_name(a) for a in ALIASES.get(r["id"], [])]
        hit = next((keyed[c] for c in cands if c in keyed), None)
        if not hit:
            near = [row for k, row in keyed.items() for c in cands if len(c) >= 5 and (c == k or c in k.split() or k in c.split())]
            hit = near[0] if len({id(x) for x in near}) == 1 else None
        if hit:
            out[r["id"]] = {k: hit[k] for k in ("base", "lifts", "runs", "snow3")}
    return {"generated": datetime.now(timezone.utc).isoformat(), "resorts": out, "rows": rows_total,
            "missing": [r["id"] for r in resorts if r["id"] not in out], "problems": problems}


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
    all_resorts = list(cfg["resorts"])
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

    try:
        (path.parent / "conditions.json").write_text(json.dumps(conditions(all_resorts)))
    except Exception as e:
        errors.append(f"conditions: {e}")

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

    try:
        now_ = datetime.now(DENVER)
        keep = None if os.environ.get("TEST") == "true" else existing_read(now_.date())
        if keep:
            read = keep
        else:
            text = read_of_the_day(cfg, forecasts, observed, now_)
            try:
                joel = joel_post()
            except Exception as e:
                joel = None
                errors.append(f"OpenSnow: {e}")
            blended = None
            try:
                blended = blend(text, joel)
            except Exception as e:
                errors.append(f"summary blend: {e}")
            read = {"date": now_.date().isoformat(), "generated": datetime.now(timezone.utc).isoformat(),
                    "text": blended or text, "blended": bool(blended),
                    "joel": {k: joel[k] for k in ("headline", "date", "url")} if joel else None}
        if read.get("text"):
            (path.parent / "summary.json").write_text(json.dumps(read))
            print("TODAY'S READ:", read["text"])
    except Exception as e:
        errors.append(f"daily read: {e}")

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
