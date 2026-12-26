import logging
import os
import httpx
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger("twiggy.geocoding")

CITY_CENTERS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Chennai": (13.0827, 80.2707),
    "Delhi": (28.6139, 77.2090),
    "Pune": (18.5204, 73.8567),
    "Hyderabad": (17.3850, 78.4867),
}

GOOGLE_GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"


def geocode_address(address: str, city: str) -> tuple[float, float, str]:
    fallback = CITY_CENTERS.get(city, (12.9716, 77.5946))
    api_key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()

    if not address or not address.strip() or not api_key:
        return fallback[0], fallback[1], "city_center"

    full_query = f"{address.strip()}, {city}, India"
    try:
        resp = httpx.get(
            GOOGLE_GEOCODE_URL,
            params={"address": full_query, "key": api_key, "region": "in"},
            timeout=8.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") == "OK" and data.get("results"):
            loc = data["results"][0]["geometry"]["location"]
            return float(loc["lat"]), float(loc["lng"]), "google_maps"
        logger.warning("Geocode non-OK status=%s error=%s", data.get("status"), data.get("error_message"))
    except Exception as exc:
        logger.warning("Geocode failed for %r: %r", full_query, exc)

    return fallback[0], fallback[1], "city_center"