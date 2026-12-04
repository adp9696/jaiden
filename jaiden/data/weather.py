"""Game-time weather from Open-Meteo (free, no key)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from jaiden.data import cache, teams

URL = "https://api.open-meteo.com/v1/forecast"
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def forecast(sport: str, home: str, kickoff_iso: str) -> dict[str, Any]:
    v = teams.venue(sport, home)
    if not v:
        return {"error": f"no venue on file for {home}"}
    if v["roof"] == "dome":
        return {"venue_roof": "dome", "impact": "indoors - weather not a factor"}
    t = datetime.fromisoformat(kickoff_iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    data = cache.get_json(URL, params={
        "latitude": v["lat"], "longitude": v["lon"],
        "hourly": "temperature_2m,precipitation_probability,precipitation,wind_speed_10m,wind_gusts_10m,wind_direction_10m",
        "temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "timezone": "UTC",
        "start_date": t.date().isoformat(), "end_date": t.date().isoformat(),
    }, ttl=1800)
    h = data.get("hourly") or {}
    times = h.get("time") or []
    if not times:
        return {"error": "forecast not available (too far out?)"}
    idx = min(range(len(times)), key=lambda i: abs(datetime.fromisoformat(times[i]).replace(tzinfo=timezone.utc) - t))
    wd = h["wind_direction_10m"][idx]
    out = {
        "venue_roof": v["roof"],
        "temp_f": h["temperature_2m"][idx],
        "wind_mph": h["wind_speed_10m"][idx],
        "gusts_mph": h["wind_gusts_10m"][idx],
        "wind_from": COMPASS[int((wd % 360) / 22.5 + 0.5) % 16] if wd is not None else None,
        "precip_prob_pct": h["precipitation_probability"][idx],
        "precip_in": h["precipitation"][idx],
        "forecast_hour_utc": times[idx],
    }
    notes = []
    if v["roof"] == "retractable":
        notes.append("retractable roof - likely closed in bad weather")
    if (out["wind_mph"] or 0) >= 15:
        notes.append("wind 15+ mph: historically suppresses passing/kicking (NFL) - check under angles")
    if (out["temp_f"] or 99) <= 25:
        notes.append("very cold")
    if (out["precip_prob_pct"] or 0) >= 50:
        notes.append("rain/snow likely")
    out["impact"] = "; ".join(notes) or "no major weather impact expected"
    return out
