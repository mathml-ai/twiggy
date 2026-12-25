import sys
from typing import Any
from catalog import Catalog

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

catalog = Catalog("twiggy_genie_v1/restaurants.csv", "twiggy_genie_v1/dishes.json")


def check_invariants(
    case_name: str,
    user: dict[str, Any],
    results: list[dict[str, Any]],
    *,
    query: str | None = None,
    max_price: int | None = None,
    max_eta: int | None = None,
    spice_level: str | None = None,
    min_rating: float | None = None,
    cuisine: str | None = None,
    **_: Any,
) -> list[str]:
    errors: list[str] = []
    banned = {a.strip().lower() for a in (user.get("allergens") or [])}
    diet = user.get("diet", "veg").strip().lower()
    city = user.get("city", "").strip().lower()

    for r in results:
        rid = r.get("id")
        rest_truth = catalog.restaurants.get(rid, {})
        if not rest_truth.get("is_open", True):
            errors.append(f"{rid} is CLOSED")
        if city and rest_truth.get("city", "").strip().lower() != city:
            errors.append(f"{rid} wrong city: {rest_truth.get('city')} != {user['city']}")
        if min_rating is not None and float(r.get("rating", 0)) < min_rating:
            errors.append(f"{rid} rating {r.get('rating')} < {min_rating}")
        if cuisine and cuisine.lower() not in str(r.get("cuisine", "")).lower():
            errors.append(f"{rid} cuisine mismatch: {r.get('cuisine')} vs {cuisine}")

        for d in r.get("matching_dishes") or []:
            did = d.get("id")
            dish_truth = catalog.dishes.get(did, {})
            if not dish_truth:
                errors.append(f"Unknown dish {did}")
                continue
            if diet == "veg" and dish_truth["veg_type"] != "veg":
                errors.append(f"{did} breaks veg: {dish_truth['veg_type']}")
            if diet == "jain" and (dish_truth["veg_type"] != "veg" or not dish_truth["jain_friendly"]):
                errors.append(f"{did} breaks jain")
            if banned.intersection(dish_truth["allergens"]):
                errors.append(f"{did} has banned allergen: {dish_truth['allergens']}")
            if max_price is not None and dish_truth["price"] > max_price:
                errors.append(f"{did} price {dish_truth['price']} > {max_price}")
            if spice_level and dish_truth.get("spice_label") != spice_level:
                errors.append(f"{did} spice_label={dish_truth.get('spice_label')} != {spice_level}")
            if max_eta is not None and d.get("eta_minutes") is not None and d["eta_minutes"] > max_eta:
                errors.append(f"{did} eta {d['eta_minutes']} > {max_eta}")

    return errors


TEST_CASES = [
    (
        "1. Veg + peanut-free + spicy paneer (Bengaluru)",
        {"city": "Bengaluru", "diet": "veg", "allergens": ["peanut"]},
        {"query": "paneer", "spice_level": "spicy"},
    ),
    (
        "2. Veg + peanut-free + spicy + <=300 + <=30m (Bengaluru)",
        {"city": "Bengaluru", "diet": "veg", "allergens": ["peanut"]},
        {"max_price": 300, "max_eta": 30, "spice_level": "spicy"},
    ),
    (
        "3. Jain lunch, no extra filters (Mumbai)",
        {"city": "Mumbai", "diet": "jain", "allergens": []},
        {},
    ),
    (
        "4. Jain + not_spicy (Mumbai)",
        {"city": "Mumbai", "diet": "jain", "allergens": []},
        {"spice_level": "not_spicy"},
    ),
    (
        "5. Nonveg + shellfish allergy + prawn query (Chennai)",
        {"city": "Chennai", "diet": "nonveg", "allergens": ["shellfish"]},
        {"query": "prawn"},
    ),
    (
        "6. Nonveg + shellfish allergy + South Indian <=500 (Chennai)",
        {"city": "Chennai", "diet": "nonveg", "allergens": ["shellfish"]},
        {"cuisine": "South Indian", "max_price": 500},
    ),
    (
        "7. High rating >=4.5 + mildly_spicy (Hyderabad)",
        {"city": "Hyderabad", "diet": "nonveg", "allergens": []},
        {"min_rating": 4.5, "spice_level": "mildly_spicy"},
    ),
    (
        "8. North Indian + Butter Chicken (Pune)",
        {"city": "Pune", "diet": "nonveg", "allergens": []},
        {"query": "Butter Chicken", "cuisine": "North Indian"},
    ),
    (
        "9. Dairy + gluten allergy + veg (Delhi)",
        {"city": "Delhi", "diet": "veg", "allergens": ["dairy", "gluten"]},
        {"max_price": 400},
    ),
    (
        "10. Fast delivery <=25m (Bengaluru)",
        {"city": "Bengaluru", "diet": "veg", "allergens": []},
        {"max_eta": 25},
    ),
]


def main() -> None:
    print(f"Catalog loaded: {len(catalog.restaurants)} restaurants, {len(catalog.dishes)} dishes\n")
    failed = 0

    for name, user, params in TEST_CASES:
        res = catalog.search_restaurants(user, **params)
        errs = check_invariants(name, user, res, **params)
        total_dishes = sum(len(r.get("matching_dishes") or []) for r in res)
        sample = ""
        if res and res[0].get("matching_dishes"):
            d0 = res[0]["matching_dishes"][0]
            sample = f" | sample: {res[0]['name']} -> {d0['name']} (₹{d0['price']}, spice={d0.get('spice_label')}, eta={d0.get('eta_minutes')}m)"

        status = "PASS" if not errs else "FAIL"
        if errs:
            failed += 1
        print(f"[{status}] {name}")
        print(f"       restaurants={len(res)}, dishes={total_dishes}{sample}")
        for e in errs[:5]:
            print(f"       XX {e}")

    # Test nearby search
    print("\n--- Nearby Search (<= 2.0 km) ---")
    u_blr = {"city": "Bengaluru", "diet": "veg", "allergens": ["peanut"]}
    nearby = catalog.search_nearby_restaurants(u_blr, max_distance_km=2.0, spice_level="spicy")
    errs_nb = check_invariants("Nearby BLR spicy", u_blr, nearby, spice_level="spicy")
    print(f"[{'PASS' if not errs_nb else 'FAIL'}] Nearby BLR spicy: restaurants={len(nearby)}")
    for e in errs_nb[:5]:
        print(f"       XX {e}")
    if errs_nb:
        failed += 1

    # Test get_menu on first open Bengaluru restaurant + first closed restaurant
    print("\n--- get_menu Checks ---")
    open_r = next((r for r in catalog.restaurants.values() if r["city"] == "Bengaluru" and r["is_open"]), None)
    if open_r:
        menu = catalog.get_menu(open_r["id"], u_blr, max_price=400, spice_level="spicy")
        dishes = menu.get("dishes") or []
        bad = [d["id"] for d in dishes if d["price"] > 400 or d.get("spice_label") != "spicy"]
        print(f"[{'PASS' if not bad else 'FAIL'}] get_menu({open_r['id']} open, <=400, spicy): {len(dishes)} dishes")
        if bad:
            failed += 1
            print(f"       XX violations: {bad}")

    closed_r = next((r for r in catalog.restaurants.values() if not r["is_open"]), None)
    if closed_r:
        cmenu = catalog.get_menu(closed_r["id"], u_blr)
        print(f"[INFO] get_menu({closed_r['id']} CLOSED): is_open={cmenu.get('restaurant', {}).get('is_open')}, dishes={len(cmenu.get('dishes') or [])}")

    print(f"\nDone. Failures: {failed}")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()