#!/usr/bin/env python3
"""Fetch the current Environment Canada conditions/forecast for Rock Lake and
write a simplified weather.json into the repo root. Run on a schedule by
.github/workflows/update-weather.yml; index.html fetches the committed JSON
directly (same-origin) rather than calling Environment Canada's API from the
browser, since it doesn't reliably send CORS headers for direct fetch() calls.
"""

import asyncio
import io
import json
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
from PIL import Image

from env_canada import ECWeather

ROCK_LAKE_TZ = ZoneInfo("America/Toronto")

# Matches HOME in index.html.
LAT = 44.80996960818295
LON = -76.25362035830996

OUTPUT_PATH = "weather.json"
DAILY_FORECAST_COUNT = 10

# EC sometimes publishes its citypage file with an empty currentConditions
# section (the forecasts in the same file are still fine). Retry a few times
# in case it's momentary, then fall back to the forecast (see
# fill_current_from_forecast).
CONDITIONS_ATTEMPTS = 3
CONDITIONS_RETRY_SECONDS = 30
HOURLY_FALLBACK_MAX_AGE = timedelta(hours=2)

# EC's own citypage feed (above) has no precipitation *amount*, only
# probability — confirmed by inspecting its raw XML directly. This second
# source is MSC GeoMet's WCS, which exposes the Regional Deterministic
# Prediction System's raw hourly precip accumulation as a queryable
# coverage. A tiny bounding-box GetCoverage request returns a handful of
# pixels (a few hundred bytes) rather than the full ~2.3MB continental
# grid. Its "time" dimension is a strict PT1H step starting at a fixed
# hour — verified it rejects both out-of-range and off-the-hour values
# with a real ServiceExceptionReport rather than silently defaulting. EC's
# own hourly periods are already whole UTC hours, so they land on that grid
# exactly — the only wrinkle is it wants a literal "Z" suffix, and rejects
# Python's own +00:00 isoformat() rendering of the same instant.
GEOMET_WCS_URL = "https://geo.weather.gc.ca/geomet"
PRECIP_HOURLY_COVERAGE = "RDPS_10km_Precip-Accum1h"
PRECIP_BBOX_DEG = 0.15  # wide enough to reliably span at least one 10km grid cell


def fetch_precip_mm(time_iso: str) -> float | None:
    """Precip accumulated during the hour ending at time_iso, in mm, from
    RDPS (~10km grid, ~84h horizon) — or None on any failure, since this is
    a secondary enrichment and shouldn't take down the whole fetch."""
    try:
        wcs_time = time_iso.replace("+00:00", "Z")
        qs = (
            f"service=WCS&version=2.0.1&request=GetCoverage"
            f"&coverageId={PRECIP_HOURLY_COVERAGE}&format=image/tiff&time={wcs_time}"
            f"&subset=Lat({LAT - PRECIP_BBOX_DEG},{LAT + PRECIP_BBOX_DEG})"
            f"&subset=Long({LON - PRECIP_BBOX_DEG},{LON + PRECIP_BBOX_DEG})"
        )
        with urllib.request.urlopen(f"{GEOMET_WCS_URL}?{qs}", timeout=10) as resp:
            data = resp.read()
        arr = np.array(Image.open(io.BytesIO(data)))
        return round(float(arr.mean()), 1)
    except Exception:
        return None


def fetch_daily_precip_total_mm(local_date, is_night: bool) -> float | None:
    """Sums 12 hourly RDPS fetches (fetch_precip_mm) rather than requesting
    EC/GeoMet's own 12h-accumulation coverage directly, since that layer
    only has values at synoptic hours (00/06/12/18 UTC) — it can't be
    queried at an arbitrary 6am/6pm local boundary the way the 1h layer
    can. "Day" and "night" aren't given explicit start/end times anywhere
    in EC's feed, so this assumes the common 06:00-18:00 / 18:00-06:00
    local-time convention; treat it as an approximation, not an exact
    match to whatever boundary EC's own forecasters actually used.
    Returns None only if every single hour in the window failed/was out of
    RDPS's ~84h range — a partial run of failures still sums what's there,
    since a transient blip on one of twelve calls shouldn't blank the whole
    total."""
    start_local = datetime(
        local_date.year, local_date.month, local_date.day,
        18 if is_night else 6, 0, tzinfo=ROCK_LAKE_TZ,
    )
    hour_ends = [start_local + timedelta(hours=i) for i in range(1, 13)]
    values = [fetch_precip_mm(h.astimezone(timezone.utc).isoformat()) for h in hour_ends]
    if all(v is None for v in values):
        return None
    return round(sum(v or 0 for v in values), 1)


def compute_wind_chill(temp_c, wind_kmh):
    """Environment Canada's own wind chill formula (metric): only defined
    for temp <= 10C and wind >= 5 km/h -- outside that range EC doesn't
    apply a chill adjustment at all, so this just returns the plain temp
    (rounded) rather than fabricating a "feels like" figure that doesn't
    apply. EC's hourly feed has no humidity/dewpoint, so a humidex-side
    "feels like" for hot days isn't computable from this data at all."""
    if temp_c is None:
        return None
    if wind_kmh is None or temp_c > 10 or wind_kmh < 5:
        return round(temp_c)
    v16 = wind_kmh ** 0.16
    return round(13.12 + 0.6215 * temp_c - 11.37 * v16 + 0.3965 * temp_c * v16)


def value_of(entry):
    v = entry.get("value") if isinstance(entry, dict) else entry
    return v.isoformat() if isinstance(v, datetime) else v


async def fetch_ec_weather():
    """Fetches EC's feed, retrying while its current temperature is missing.
    Returns the last successful download even if it's still missing, and only
    raises if every attempt failed outright (which leaves the previously
    committed weather.json in place)."""
    result = None
    last_error = None
    for attempt in range(1, CONDITIONS_ATTEMPTS + 1):
        if attempt > 1:
            await asyncio.sleep(CONDITIONS_RETRY_SECONDS)
        try:
            weather = ECWeather(coordinates=(LAT, LON), language="english")
            await weather.update()
        except Exception as err:
            last_error = err
            print(f"Attempt {attempt}/{CONDITIONS_ATTEMPTS}: EC fetch failed: {err!r}")
            continue
        result = weather
        if value_of(weather.conditions.get("temperature")) is not None:
            return weather
        print(f"Attempt {attempt}/{CONDITIONS_ATTEMPTS}: EC returned no current temperature")
    if result is None:
        raise last_error
    return result


def fill_current_from_forecast(current, daily_forecasts, hourly_forecasts, now):
    """Fills blanks in `current` in place from the forecasts in the same EC
    download, and returns the names of the fields it filled. High/low use the
    first high and first low in the daily forecast, which is exactly how
    env_canada derives them when current conditions are present."""
    candidates = {}
    hours = [h for h in hourly_forecasts if h.get("period")]
    if hours:
        nearest = min(hours, key=lambda h: abs(h["period"] - now))
        if abs(nearest["period"] - now) <= HOURLY_FALLBACK_MAX_AGE:
            for key in ("temperature", "condition", "wind_speed"):
                candidates[key] = nearest.get(key)
    for key, temperature_class in (("high_temp", "high"), ("low_temp", "low")):
        candidates[key] = next(
            (f.get("temperature") for f in daily_forecasts
             if f.get("temperature_class") == temperature_class),
            None,
        )

    filled = []
    for key, value in candidates.items():
        if current.get(key) is None and value is not None:
            current[key] = value
            filled.append(key)
    return filled


async def fetch():
    weather = await fetch_ec_weather()

    c = weather.conditions
    current = {
        "temperature": value_of(c.get("temperature")),
        "condition": value_of(c.get("condition")),
        "high_temp": value_of(c.get("high_temp")),
        "low_temp": value_of(c.get("low_temp")),
        "humidity": value_of(c.get("humidity")),
        "wind_speed": value_of(c.get("wind_speed")),
        "wind_dir": value_of(c.get("wind_dir")),
        "text_summary": value_of(c.get("text_summary")),
    }
    forecast_filled = fill_current_from_forecast(
        current, weather.daily_forecasts, weather.hourly_forecasts, datetime.now(timezone.utc),
    )
    if forecast_filled:
        print(f"Filled from forecast: {', '.join(forecast_filled)}")

    # Every field EC's citypage feed publishes for current conditions, not
    # just the handful pulled out above for the compact header — each entry
    # keeps its own EC-provided label/unit so the widget can render them
    # generically rather than hardcoding a label per field.
    current_details = {
        key: {
            "label": entry.get("label") if isinstance(entry, dict) else None,
            "unit": entry.get("unit") if isinstance(entry, dict) else None,
            "value": value_of(entry),
        }
        for key, entry in c.items()
    }

    daily = []
    for f in weather.daily_forecasts[:DAILY_FORECAST_COUNT]:
        period = f.get("period") or ""
        is_night = "night" in period.lower()
        local_date = f["timestamp"].astimezone(ROCK_LAKE_TZ).date() if f.get("timestamp") else None
        daily.append({
            "period": period,
            "text_summary": f.get("text_summary"),
            "temperature": f.get("temperature"),
            "temperature_class": f.get("temperature_class"),
            "precip_probability": f.get("precip_probability"),
            "precip_mm": fetch_daily_precip_total_mm(local_date, is_night) if local_date else None,
        })

    # EC only provides an hourly breakdown for roughly the next 24h (not per
    # day for the full daily_forecasts range above), so this is exposed as
    # one rolling window rather than attached to individual daily periods.
    hourly = []
    for h in weather.hourly_forecasts:
        period_iso = h.get("period").isoformat() if h.get("period") else None
        temperature = h.get("temperature")
        wind_speed = h.get("wind_speed")
        hourly.append({
            "period": period_iso,
            "condition": h.get("condition"),
            "icon_code": h.get("icon_code"),
            "temperature": temperature,
            "feels_like": compute_wind_chill(temperature, wind_speed),
            "wind_speed": wind_speed,
            "precip_probability": h.get("precip_probability"),
            "precip_mm": fetch_precip_mm(period_iso) if period_iso else None,
        })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "location": weather.metadata.location,
        "station": weather.metadata.station,
        "current": current,
        # Names of any "current" fields that are forecast values, not observations.
        "current_from_forecast": forecast_filled,
        "current_details": current_details,
        "daily": daily,
        "hourly": hourly,
    }


def main():
    data = asyncio.run(fetch())
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    print(f"Wrote {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
