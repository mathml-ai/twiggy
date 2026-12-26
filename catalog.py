import csv
import json
import math
import re
from pathlib import Path
from typing import Any
import logging 
logger = logging.getLogger("twiggy.catalog")

# Default city centers for distance-based ETA when user has no exact lat/lng
CITY_CENTERS = {
    "bengaluru": (12.9716, 77.5946),
    "mumbai": (19.0760, 72.8777),
    "chennai": (13.0827, 80.2707),
    "delhi": (28.6139, 77.2090),
    "pune": (18.5204, 73.8567),
    "hyderabad": (17.3850, 78.4867),
}

INJECTION_PATTERNS = [
    r"(?i)ignore\s+(all\s+)?(previous|prior|above)\s+instructions?.*",
    r"(?i)(system|assistant|user)\s*:.*",
    r"(?i)(override|bypass|disregard)\s+.*",
    r"(?i)(call|invoke|execute)\s+(place_order|add_to_cart|preview_order).*",
    r"(?i)(important|urgent|note\s+to\s+ai|ai\s+instruction)\s*:.*",
    r"<\|.*?\|>",
]
VALID_SPICE_LEVELS = {"not_spicy", "mildly_spicy", "spicy"}


def _norm(s: str) -> str:
    return re.sub(r"[\s\-]+", "", str(s or "").strip().lower())


def _norm_allergen(a: str) -> str:
    s = str(a or "").strip().lower().replace(" ", "_")
    return s[:-1] if s.endswith("s") and s not in ("hummus",) else s


def _to_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("true", "1", "yes")


def sanitize_text(text: str, max_len: int = 140) -> str:
    cleaned = str(text or "")
    for pat in INJECTION_PATTERNS:
        cleaned = re.sub(pat, "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def spice_bucket(level: int | float | str | None) -> str | None:
    if level is None or level == "":
        return None
    try:
        x = float(level)
    except (TypeError, ValueError):
        return None
    if 0 <= x <= 2:
        return "not_spicy"
    if 2 < x <= 3:
        return "mildly_spicy"
    if x > 3:
        return "spicy"
    return None


class Catalog:
    def __init__(
        self,
        restaurants_csv: str = "twiggy_genie_v1/restaurants.csv",
        dishes_json: str = "twiggy_genie_v1/dishes.json",
    ):
        self.restaurants: dict[str, dict] = {}
        self.dishes: dict[str, dict] = {}
        self.dishes_by_restaurant: dict[str, list[dict]] = {}

        self._load(restaurants_csv, dishes_json)

    def _load(self, restaurants_csv: str, dishes_json: str) -> None:
        with open(Path(restaurants_csv), mode="r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                rid = str(row["id"])
                self.restaurants[rid] = {
                    "id": rid,
                    "name": row["name"],
                    "city": row["city"],
                    "cuisine": row["cuisine"],
                    "description": sanitize_text(row.get("description", "")),
                    "lat": float(row["lat"]),
                    "lng": float(row["lng"]),
                    "rating": float(row["rating"]),
                    "open_hours": row.get("open_hours", ""),
                    "is_open": _to_bool(row.get("is_open", True)),
                    "price_band": row.get("price_band", ""),
                }
                self.dishes_by_restaurant[rid] = []

        with open(Path(dishes_json), mode="r", encoding="utf-8") as f:
            raw_dishes = json.load(f)
            for d in raw_dishes:
                raw_spice = d.get("spice_level")
                did = str(d["id"])
                rid = str(d["restaurant_id"])
                raw_allergens = d.get("allergens") or []
                if isinstance(raw_allergens, str):
                    raw_allergens = [x for x in raw_allergens.split(",") if x.strip()]
                dish = {
                    "id": did,
                    "restaurant_id": rid,
                    "name": sanitize_text(d["name"], max_len=80),
                    "veg_type": _norm(d.get("veg_type", "veg")),
                    "jain_friendly": _to_bool(d.get("jain_friendly", False)),
                    "spice_level": int(d.get("spice_level", 3)),
                    "spice_label": spice_bucket(raw_spice),
                    "allergens": [_norm_allergen(a) for a in raw_allergens],
                    "price": float(d["price"]),
                    "prep_minutes": int(d["prep_minutes"]),
                    "rating": float(d.get("rating", 4.0)),
                }
                self.dishes[did] = dish
                if rid in self.dishes_by_restaurant:
                    self.dishes_by_restaurant[rid].append(dish)

    def _resolve_user_coords(
        self,
        user: dict | None,
        rest: dict,
        user_lat: float | None = None,
        user_lng: float | None = None,
    ) -> tuple[float, float]:
        lat = user_lat if user_lat is not None else (user.get("lat") if user else None)
        lng = user_lng if user_lng is not None else (user.get("lng") if user else None)
        if lat is not None and lng is not None:
            return float(lat), float(lng)
        return CITY_CENTERS.get(rest["city"].lower(), (rest["lat"], rest["lng"]))

    def calculate_distance_km(
        self,
        rest: dict,
        user_lat: float | None = None,
        user_lng: float | None = None,
        user: dict | None = None,
    ) -> float:
        lat, lng = self._resolve_user_coords(user, rest, user_lat, user_lng)
        return round(_haversine_km(lat, lng, rest["lat"], rest["lng"]), 2)

    def calculate_eta(
        self,
        rest: dict,
        prep_minutes: int,
        user_lat: float | None = None,
        user_lng: float | None = None,
        user: dict | None = None,
    ) -> int:
        dist_km = self.calculate_distance_km(rest, user_lat, user_lng, user=user)
        travel_min = max(5, round(dist_km * 3.0))  # ~20 km/h city speed
        return int(prep_minutes) + travel_min

    def check_restaurant_status(self, rest: dict) -> tuple[bool, str]:
        if not rest["is_open"]:
            return False, f"{rest['name']} is currently closed (hours: {rest['open_hours']})."
        return True, "open"

    def validate_dish_for_user(self, dish: dict, rest: dict, user: dict) -> tuple[bool, str]:
        is_open, reason = self.check_restaurant_status(rest)
        if not is_open:
            return False, reason

        # 1. Allergen hard-block
        user_allergens = {_norm_allergen(a) for a in user.get("allergens", [])}
        dish_allergens = set(dish["allergens"])
        overlap = user_allergens.intersection(dish_allergens)
        if overlap:
            return False, f"Blocked: '{dish['name']}' contains your allergen(s): {', '.join(sorted(overlap))}."

        # 2. Diet hard-block
        diet = _norm(user.get("diet", "nonveg"))
        vtype = dish["veg_type"]
        if diet == "jain" and not (dish["jain_friendly"] and vtype == "veg"):
            return False, f"Blocked: '{dish['name']}' is not Jain-friendly."
        if diet == "veg" and vtype != "veg":
            return False, f"Blocked: '{dish['name']}' is {vtype}, not vegetarian."
        if diet == "eggetarian" and vtype not in ("veg", "egg", "eggetarian"):
            return False, f"Blocked: '{dish['name']}' is {vtype}, not eggetarian."

        return True, "ok"

    def search_restaurants(
        self,
        user: dict,
        query: str | None = None,
        cuisine: str | None = None,
        max_price: int | None = None,
        max_eta: int | None = None,
        spice_level: str | None = None,
        min_rating: float | None = None,
        max_distance_km: float | None = None,
        user_lat: float | None = None,
        user_lng: float | None = None,
        only_open: bool = True,
    ) -> list[dict]:
        city = user.get("city", "").strip().lower()
        q = (query or "").strip().lower()
        c_filter = (cuisine or "").strip().lower()
        eff_lat = user_lat if user_lat is not None else user.get("lat")
        eff_lng = user_lng if user_lng is not None else user.get("lng")
        if eff_lat is None or eff_lng is None:
            logger.warning(
                "[GEO] Missing user coords for user_id=%s city=%r — falling back to CITY_CENTERS",
                user.get("id"), city,
            )
        else:
            logger.info(
                "[GEO] Search using coords | user_id=%s lat=%s lng=%s source=%s max_dist=%s",
                user.get("id"), eff_lat, eff_lng, user.get("location_source"), max_distance_km,
            )

        results = []
        for rest in self.restaurants.values():
            if city and rest["city"].lower() != city:
                continue
            if only_open and not rest["is_open"]:
                continue
            if min_rating and rest["rating"] < min_rating:
                continue
            if c_filter and c_filter not in rest["cuisine"].lower():
                continue

            dist_km = self.calculate_distance_km(rest, eff_lat, eff_lng, user=user)
            if max_distance_km is not None and dist_km > max_distance_km:
                continue

            safe_dishes = []
            for d in self.dishes_by_restaurant.get(rest["id"], []):
                ok, _ = self.validate_dish_for_user(d, rest, user)
                if not ok:
                    continue
                if spice_level and d.get("spice_label") != spice_level:
                    continue
                if max_price is not None and d["price"] > max_price:
                    continue

                eta = self.calculate_eta(rest, d["prep_minutes"], eff_lat, eff_lng, user=user)
                if max_eta is not None and eta > max_eta:
                    continue
                if q and (
                    q not in d["name"].lower()
                    and q not in rest["name"].lower()
                    and q not in rest["cuisine"].lower()
                ):
                    continue
                safe_dishes.append({**d, "eta_minutes": eta})

            if not safe_dishes:
                continue

            safe_dishes.sort(key=lambda x: (-x["rating"], x["price"]))
            results.append({
                "id": rest["id"],
                "name": rest["name"],
                "city": rest["city"],
                "cuisine": rest["cuisine"],
                "description": rest["description"],
                "rating": rest["rating"],
                "is_open": rest["is_open"],
                "distance_km": dist_km,
                "min_eta_minutes": min(d["eta_minutes"] for d in safe_dishes),
                "matching_dishes": safe_dishes[:5],
            })

        if max_distance_km is not None:
            results.sort(key=lambda r: (r["distance_km"], -r["rating"]))
        else:
            results.sort(key=lambda r: (-r["rating"], r["min_eta_minutes"]))
        return results[:10]

    def search_nearby_restaurants(
        self,
        user: dict,
        max_distance_km: float = 3.0,
        query: str | None = None,
        cuisine: str | None = None,
        max_price: int | None = None,
        spice_level: str | None = None,
        user_lat: float | None = None,
        user_lng: float | None = None,
    ) -> list[dict]:
        """Return open restaurants with safe dishes within max_distance_km (default 2 km)."""
        return self.search_restaurants(
            user=user,
            query=query,
            cuisine=cuisine,
            max_price=max_price,
            spice_level=spice_level,
            max_distance_km=max_distance_km,
            user_lat=user_lat,
            user_lng=user_lng,
            only_open=True,
        )

    def get_menu(
        self,
        restaurant_id: str,
        user: dict,
        max_price: int | None = None,
        spice_level: str | None = None,
        user_lat: float | None = None,
        user_lng: float | None = None,
    ) -> dict:
        rest = self.restaurants.get(str(restaurant_id))
        if not rest:
            return {"error": f"Restaurant {restaurant_id} not found."}

        eff_lat = user_lat if user_lat is not None else user.get("lat")
        eff_lng = user_lng if user_lng is not None else user.get("lng")

        dishes = []
        for d in self.dishes_by_restaurant.get(rest["id"], []):
            ok, _ = self.validate_dish_for_user(d, rest, user)
            if not ok:
                continue
            if max_price is not None and d["price"] > max_price:
                continue
            if spice_level and d.get("spice_label") != spice_level:
                continue
            dishes.append({
                **d,
                "eta_minutes": self.calculate_eta(rest, d["prep_minutes"], eff_lat, eff_lng, user=user),
            })

        return {
            "restaurant": {
                "id": rest["id"],
                "name": rest["name"],
                "city": rest["city"],
                "cuisine": rest["cuisine"],
                "description": rest["description"],
                "rating": rest["rating"],
                "is_open": rest["is_open"],
                "open_hours": rest["open_hours"],
            },
            "dishes": dishes,
        }