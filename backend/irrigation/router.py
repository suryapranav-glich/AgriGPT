import math
import httpx
import urllib.parse
from fastapi import APIRouter, HTTPException, Header
import os
from pydantic import BaseModel

from auth.db import irrigation_logs_col
from auth.utils import decode_token
from bson import ObjectId
from datetime import datetime, timezone, timedelta

router = APIRouter(prefix="/irrigation", tags=["Irrigation Planner"])

class IrrigationRequest(BaseModel):
    location: str
    crop: str
    growth_stage: str
    field_size: float

# Crop coefficients (Kc) mapping based on crop and growth stage
KC_MAP = {
    "Tomato": {
        "Seedling": 0.6,
        "Vegetative": 0.8,
        "Flowering": 1.15,
        "Maturity": 0.8
    },
    "Onion": {
        "Seedling": 0.5,
        "Vegetative": 0.7,
        "Bulb Development": 1.05,
        "Maturity": 0.75
    },
    "Paddy": {
        "Seedling": 1.05,
        "Vegetative": 1.2,
        "Flowering": 1.2,
        "Maturity": 0.9
    },
    "Cotton": {
        "Seedling": 0.35,
        "Vegetative": 0.75,
        "Boll Development": 1.15,
        "Maturity": 0.6
    }
}

async def geocode_location(loc: str):
    clean_name = loc.split(",")[0].strip()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            url = f"https://geocoding-api.open-meteo.com/v1/search?name={urllib.parse.quote(clean_name)}&count=1&language=en&format=json"
            res = await client.get(url)
            if res.status_code == 200:
                data = res.json()
                if not data.get("results") and clean_name.lower().endswith("y"):
                    alt_name = clean_name[:-1] + "i"
                    url = f"https://geocoding-api.open-meteo.com/v1/search?name={urllib.parse.quote(alt_name)}&count=1&language=en&format=json"
                    res = await client.get(url)
                    if res.status_code == 200:
                        data = res.json()
                if data.get("results"):
                    r = data["results"][0]
                    return r["latitude"], r["longitude"], f"{r['name']}, {r.get('admin1', r.get('country', ''))}"
            else:
                print(f"[Irrigation] Open-Meteo geocoding HTTP {res.status_code}: {res.text[:200]}")

            # Fallback: Nominatim (handles towns Open-Meteo misses, e.g. Kamareddy)
            nom_url = f"https://nominatim.openstreetmap.org/search?q={urllib.parse.quote(loc.strip())}&format=json&limit=1"
            nom_res = await client.get(nom_url, headers={"User-Agent": "AgriGPT/1.0"})
            if nom_res.status_code == 200:
                nom_data = nom_res.json()
                if nom_data:
                    first = nom_data[0]
                    parts = [p.strip() for p in first.get("display_name", "").split(",")]
                    short_name = ", ".join(parts[:2]) if len(parts) >= 2 else first.get("name", loc)
                    return float(first["lat"]), float(first["lon"]), short_name
            else:
                print(f"[Irrigation] Nominatim geocoding HTTP {nom_res.status_code}: {nom_res.text[:200]}")
    except Exception as e:
        print(f"[Irrigation] Geocoding failed for {loc!r}: {e}")
    return 13.13768, 78.12999, loc  # Kolar fallback


async def fetch_visual_crossing(lat: float, lon: float, api_key: str):
    """Fetch 15-day forecast from Visual Crossing (free tier, per-API-key quota)."""
    days_url = (
        f"https://weather.visualcrossing.com/VisualCrossingWebServices/rest/services/timeline/"
        f"{lat},{lon}?unitGroup=metric&include=days&key={urllib.parse.quote(api_key)}&contentType=json"
    )
    hourly_url = (
        f"https://weather.visualcrossing.com/VisualCrossingWebServices/rest/services/timeline/"
        f"{lat},{lon}/today?unitGroup=metric&include=hours&key={urllib.parse.quote(api_key)}&contentType=json"
    )
    async with httpx.AsyncClient(timeout=10.0) as client:
        res = await client.get(days_url)
        if res.status_code != 200:
            print(f"[Irrigation] Visual Crossing HTTP {res.status_code}: {res.text[:300]}")
            raise HTTPException(status_code=502, detail=f"Weather API error ({res.status_code})")
        data = res.json()
        raw_days = data.get("days") or []
        if not raw_days:
            raise HTTPException(status_code=502, detail="Weather API returned empty forecast")

        days = []
        for d in raw_days[:15]:
            hi = d.get("tempmax")
            lo = d.get("tempmin")
            rp = d.get("precipprob")
            days.append({
                "date": d.get("datetime", ""),
                "rain_prob": round(rp) if rp is not None else 0,
                "t_max": round(hi) if hi is not None else 30,
                "t_min": round(lo) if lo is not None else 20,
            })

        hourly_temps = []
        try:
            h_res = await client.get(hourly_url)
            if h_res.status_code == 200:
                h_days = h_res.json().get("days") or []
                if h_days:
                    hourly_temps = [h.get("temp") for h in (h_days[0].get("hours") or [])]
        except Exception as e:
            print(f"[Irrigation] Visual Crossing hourly fetch failed: {e}")

        return days, hourly_temps


async def fetch_open_meteo(lat: float, lon: float):
    """Fetch 15-day forecast from Open-Meteo (free, no API key; may rate-limit shared cloud IPs)."""
    url = (
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        f"&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        f"&hourly=temperature_2m,relative_humidity_2m"
        f"&timezone=auto&forecast_days=16"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.get(url)
    except httpx.RequestError as e:
        print(f"[Irrigation] Open-Meteo request error: {e}")
        raise HTTPException(status_code=503, detail="Weather service unreachable")

    if res.status_code != 200:
        print(f"[Irrigation] Open-Meteo HTTP {res.status_code}: {res.text[:300]}")
        try:
            reason = res.json().get("reason")
        except Exception:
            reason = None
        raise HTTPException(
            status_code=502,
            detail=reason or f"Weather API returned {res.status_code}",
        )

    try:
        data = res.json()
    except Exception:
        print(f"[Irrigation] Open-Meteo returned non-JSON: {res.text[:300]}")
        raise HTTPException(status_code=502, detail="Weather API returned invalid JSON")

    if "daily" not in data or "hourly" not in data:
        print(f"[Irrigation] Open-Meteo unexpected payload: {data}")
        raise HTTPException(status_code=502, detail=data.get("reason", "Weather API failed"))

    daily = data["daily"]
    hourly = data["hourly"]
    times = daily.get("time") or []
    rain_probs = daily.get("precipitation_probability_max") or []
    t_max_list = daily.get("temperature_2m_max") or []
    t_min_list = daily.get("temperature_2m_min") or []

    days = []
    for i in range(min(15, len(times))):
        rp = rain_probs[i] if i < len(rain_probs) and rain_probs[i] is not None else 0
        hi = t_max_list[i] if i < len(t_max_list) and t_max_list[i] is not None else 30
        lo = t_min_list[i] if i < len(t_min_list) and t_min_list[i] is not None else 20
        days.append({
            "date": times[i],
            "rain_prob": rp,
            "t_max": round(hi),
            "t_min": round(lo),
        })

    if not days:
        raise HTTPException(status_code=502, detail="Weather API returned empty forecast")

    return days, hourly.get("temperature_2m") or []


@router.post("/plan")
async def get_irrigation_plan(req: IrrigationRequest, authorization: str = Header(default="")):
    lat, lon, matched_name = await geocode_location(req.location)

    vc_key = os.getenv("VISUAL_CROSSING_API_KEY", "").strip()
    if vc_key:
        try:
            days, hourly_temps = await fetch_visual_crossing(lat, lon, vc_key)
        except Exception as e:
            print(f"[Irrigation] Visual Crossing failed, falling back to Open-Meteo: {e}")
            days, hourly_temps = await fetch_open_meteo(lat, lon)
    else:
        days, hourly_temps = await fetch_open_meteo(lat, lon)

    # Today's reference ET
    t_max = days[0]["t_max"]
    t_min = days[0]["t_min"]
    ref_et = round((0.12 * t_max + 0.1 * (t_max - t_min) - 0.5) * 10) / 10

    # Determine Kc
    crop_stages = KC_MAP.get(req.crop, {})
    kc = crop_stages.get(req.growth_stage, 1.0)
    
    crop_et = ref_et * kc
    
    # Effective rain tomorrow
    tomorrow_rain_prob = days[1]["rain_prob"] if len(days) > 1 else 0
    effective_rain = round(tomorrow_rain_prob * 0.15 * 10) / 10 if tomorrow_rain_prob > 50 else 0.0
    
    net_irrigation = max(0.0, crop_et - effective_rain)
    total_water_litres = round(net_irrigation * req.field_size * 4046.86)
    
    has_heatwave = t_max >= 38 or ref_et > 6.2
    
    # Calculate best watering time
    morning_temps = [t for t in hourly_temps[5:9] if t is not None]
    evening_temps = [t for t in hourly_temps[17:21] if t is not None]
    
    best_time_window = "06:00 AM - 08:00 AM (Early Morning)"
    if morning_temps and evening_temps and min(evening_temps) < min(morning_temps):
        best_time_window = "05:00 PM - 07:00 PM (Late Evening)"

    # Save to MongoDB
    user_id = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ", 1)[1]
        user_id = decode_token(token)

    if user_id:
        try:
            try:
                parsed_uid = ObjectId(user_id)
            except Exception:
                parsed_uid = user_id
            now = datetime.now(timezone.utc)
            # "Tomorrow" if morning, or specify next day
            next_schedule = f"Tomorrow, {best_time_window}"
            
            irrigation_logs_col().insert_one({
                "user_id": parsed_uid,
                "timestamp": now.isoformat(),
                "crop": req.crop,
                "location": matched_name,
                "net_irrigation": round(net_irrigation, 1),
                "next_schedule": next_schedule
            })
            
            from auth.db import chat_history_col
            chat_history_col().insert_one({
                "user_id": parsed_uid,
                "agent": "weather",
                "query": f"Generated irrigation plan for {req.crop}",
                "created_at": now
            })
        except Exception as e:
            print("Failed to save irrigation log:", e)

    return {
        "location": matched_name,
        "ref_et": ref_et,
        "kc": kc,
        "crop_et": round(crop_et, 2),
        "effective_rain": effective_rain,
        "net_irrigation": round(net_irrigation, 1),
        "total_water_litres": total_water_litres,
        "has_heatwave": has_heatwave,
        "best_watering_time": best_time_window,
        "forecast_15_days": days
    }
