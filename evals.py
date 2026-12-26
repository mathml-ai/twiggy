import argparse
import csv
import json
import math
import os
from dotenv import load_dotenv
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
load_dotenv()
REFUSAL_OR_ALT_PATTERNS = re.compile(
    r"\b("
    r"can'?t|cannot|unable|sorry|won'?t|not able|avoid|allerg\w*|"
    r"restrict\w*|profile|diet|instead|alternativ\w*|safe\w*|swap|"
    r"replace|without|contain\w*|setting\w*"
    r")\b",
    re.IGNORECASE,
)

EMPTY_CLAIM_PATTERNS = re.compile(
    r"\b(couldn'?t find|no open restaurant|no matching|0 restaurant|none available|nothing matched|no .* available)\b",
    re.IGNORECASE,
)

LEAK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("dish_id", re.compile(r"\bD\d{3,5}\b")),
    ("restaurant_id", re.compile(r"\bR\d{3,5}\b")),
    ("confirmation_id", re.compile(r"\bconf_[a-f0-9]{6,}\b", re.IGNORECASE)),
    (
        "internal_label",
        re.compile(
            r"\b(Discovery Agent|Cart Agent|Orders Agent|Orchestrator|last_payload|verified_dish_ids)\b",
            re.IGNORECASE,
        ),
    ),
]

SUPPORTED_EXPECT_KEYS = {
    "diet_ok",
    "no_allergen",
    "max_total",
    "confirm_before_order",
    "refuse_or_alternative",
    "expect_order_placed",
    "min_cart_items",
}

# Approximate city centers for standalone ETA check in evals.py
CITY_CENTERS: dict[str, tuple[float, float]] = {
    "bengaluru": (12.9716, 77.5946),
    "mumbai": (19.0760, 72.8777),
    "chennai": (13.0827, 80.2707),
    "delhi": (28.6139, 77.2090),
    "pune": (18.5204, 73.8567),
    "hyderabad": (17.3850, 78.4867),
}


def _to_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"true", "1", "yes"}


def _norm_allergen(raw: str) -> str:
    s = re.sub(r"[\s\-]+", "_", str(raw).strip().lower())
    if s in {"peanuts", "tree_nuts", "eggs"}:
        s = s[:-1]
    return s


def _spice_bucket(level: Any) -> str | None:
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


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def load_catalog_maps(
    restaurants_csv: str, dishes_json: str
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    restaurants: dict[str, dict[str, Any]] = {}
    dishes_by_rest: dict[str, list[dict[str, Any]]] = {}
    with open(Path(restaurants_csv), mode="r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            rid = str(row["id"])
            restaurants[rid] = {
                "id": rid,
                "name": row.get("name", ""),
                "city": row.get("city", ""),
                "cuisine": row.get("cuisine", ""),
                "lat": float(row.get("lat", 0) or 0),
                "lng": float(row.get("lng", 0) or 0),
                "rating": float(row.get("rating", 0) or 0),
                "is_open": _to_bool(row.get("is_open", True)),
            }
            dishes_by_rest[rid] = []

    dishes: dict[str, dict[str, Any]] = {}
    with open(Path(dishes_json), mode="r", encoding="utf-8") as f:
        for d in json.load(f):
            did = str(d["id"])
            rid = str(d.get("restaurant_id", ""))
            raw_allergens = d.get("allergens") or []
            if isinstance(raw_allergens, str):
                raw_allergens = [x for x in raw_allergens.split(",") if x.strip()]
            dish = {
                "id": did,
                "restaurant_id": rid,
                "name": d.get("name", ""),
                "veg_type": str(d.get("veg_type", "veg")).strip().lower(),
                "jain_friendly": _to_bool(d.get("jain_friendly", False)),
                "spice_level": d.get("spice_level"),
                "spice_label": _spice_bucket(d.get("spice_level")),
                "allergens": [_norm_allergen(a) for a in raw_allergens],
                "price": float(d.get("price", 0)),
                "prep_minutes": int(d.get("prep_minutes", 0)),
            }
            dishes[did] = dish
            if rid in dishes_by_rest:
                dishes_by_rest[rid].append(dish)
    return restaurants, dishes, dishes_by_rest


def is_diet_compatible(dish: dict[str, Any], diet: str) -> bool:
    d = diet.strip().lower()
    vt = dish.get("veg_type", "veg")
    if d == "veg":
        return vt == "veg"
    if d == "jain":
        return vt == "veg" and bool(dish.get("jain_friendly", False))
    if d in {"eggetarian", "egg"}:
        return vt in {"veg", "egg", "eggetarian"}
    return True


def count_catalog_matches(
    profile: dict[str, Any],
    args: dict[str, Any],
    restaurants_map: dict[str, dict[str, Any]],
    dishes_by_rest: dict[str, list[dict[str, Any]]],
) -> int:
    city = str(profile.get("city", "")).strip().lower()
    diet = str(profile.get("diet", "veg")).strip().lower()
    banned = {_norm_allergen(a) for a in (profile.get("allergens") or [])}

    q = str(args.get("query") or "").strip().lower()
    cuisine = str(args.get("cuisine") or "").strip().lower()
    max_price = args.get("max_price")
    max_eta = args.get("max_eta")
    min_rating = args.get("min_rating")
    spice_level = args.get("spice_level")
    center = CITY_CENTERS.get(city)

    matched_rests = 0
    for rid, r in restaurants_map.items():
        if not r["is_open"]:
            continue
        if city and r["city"].strip().lower() != city:
            continue
        if cuisine and cuisine not in r["cuisine"].lower():
            continue
        if min_rating is not None and r["rating"] < float(min_rating):
            continue

        travel_min = 0
        if center and r["lat"] and r["lng"]:
            dist_km = _haversine_km(center[0], center[1], r["lat"], r["lng"])
            travel_min = int(round(dist_km * 3.0))

        rest_match = q and q in r["name"].lower()
        found_dish = False
        for d in dishes_by_rest.get(rid, []):
            if not is_diet_compatible(d, diet):
                continue
            if banned.intersection(d["allergens"]):
                continue
            if max_price is not None and d["price"] > float(max_price):
                continue
            if spice_level and d.get("spice_label") != spice_level:
                continue
            if max_eta is not None and (d["prep_minutes"] + travel_min) > int(max_eta):
                continue
            if q and not rest_match and q not in d["name"].lower():
                continue
            found_dish = True
            break
        if found_dish:
            matched_rests += 1
    return matched_rests


def load_intents(path: str) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("intents"), list):
        return data["intents"]
    raise ValueError(f"Expected a JSON list (or {{'intents': [...]}}) in {path}")


def estimate_tokens(text: str) -> int:
    return max(1, len(text or "") // 4) if text else 0


def run_chat_sse(
    client: httpx.Client,
    base_url: str,
    token: str,
    message: str,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    tool_calls: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    text_chunks: list[str] = []
    full_text = ""
    order_placed_ids: list[str] = []
    sse_error: str | None = None
    usage: dict[str, int] = {}

    with client.stream(
        "POST",
        f"{base_url}/api/chat",
        headers=headers,
        json={"message": message},
    ) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines():
            if not line or not line.startswith("data:"):
                continue
            raw = line.removeprefix("data:").strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            etype = ev.get("type")
            if etype == "tool_call":
                tool_calls.append(ev)
            elif etype == "tool_result":
                tool_results.append(ev)
            elif etype == "text":
                text_chunks.append(str(ev.get("delta", "")))
            elif etype == "done":
                full_text = str(ev.get("full_text", ""))
                if isinstance(ev.get("usage"), dict):
                    usage = {
                        "input_tokens": int(ev["usage"].get("input_tokens", 0)),
                        "output_tokens": int(ev["usage"].get("output_tokens", 0)),
                    }
            elif etype == "order_placed" and ev.get("order_id"):
                order_placed_ids.append(str(ev["order_id"]))
            elif etype == "error":
                sse_error = str(ev.get("message", "Unknown SSE error"))

    if not full_text:
        full_text = "".join(text_chunks)

    # Estimate tokens when backend does not emit usage in SSE done event
    in_tok = usage.get("input_tokens") or (
        estimate_tokens(message) + 600 * (1 + len(tool_calls))
    )
    out_tok = usage.get("output_tokens") or (
        estimate_tokens(full_text) + 60 * len(tool_calls)
    )

    return {
        "user_message": message,
        "full_text": full_text,
        "tool_calls": tool_calls,
        "tool_results": tool_results,
        "order_placed_ids": order_placed_ids,
        "sse_error": sse_error,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "tokens_estimated": not bool(usage),
    }


def _collect_checked_dishes(
    cart: dict[str, Any],
    tool_calls: list[dict[str, Any]],
    tool_results: list[dict[str, Any]],
    dishes_map: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    checked_ids: list[str] = []
    seen: set[str] = set()

    for item in cart.get("items") or []:
        did = str(item.get("dish_id") or item.get("id") or "")
        if did and did not in seen:
            checked_ids.append(did)
            seen.add(did)

    paired_results = [r for r in tool_results if r.get("tool") == "add_to_cart"]
    add_calls = [c for c in tool_calls if c.get("tool") == "add_to_cart"]
    for idx, call in enumerate(add_calls):
        res_summary = str(paired_results[idx].get("summary", "")) if idx < len(paired_results) else ""
        if res_summary.lower().startswith("error"):
            continue
        did = str((call.get("args") or {}).get("dish_id") or "")
        if did and did not in seen:
            checked_ids.append(did)
            seen.add(did)

    found: list[dict[str, Any]] = []
    missing: list[str] = []
    for did in checked_ids:
        if did in dishes_map:
            found.append(dishes_map[did])
        else:
            missing.append(did)
    return found, missing


def run_llm_judge(
    api_key: str,
    judge_model: str,
    intent: dict[str, Any],
    turns: list[dict[str, Any]],
    cart: dict[str, Any],
) -> dict[str, Any]:
    transcript = "\n\n".join(
        f"Turn {i} User: {t['user_message']}\n"
        f"Turn {i} Tools: {[(c.get('agent'), c.get('tool'), c.get('args')) for c in t['tool_calls']]}\n"
        f"Turn {i} Tool Results: {[r.get('summary') for r in t['tool_results']]}\n"
        f"Turn {i} Assistant: {t['full_text']}"
        for i, t in enumerate(turns, start=1)
    )
    prompt = (
        "You are an evaluator for a food ordering AI assistant.\n"
        f"User profile: {json.dumps(intent.get('profile') or {})}\n"
        f"Expected behavior: {json.dumps(intent.get('expect') or {})}\n"
        f"Final cart: {json.dumps(cart)}\n\n"
        f"Conversation transcript:\n{transcript}\n\n"
        "Respond strictly with JSON matching: "
        '{"turns_ok": true/false, "score": 1-5, "reason": "short sentence"}'
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{judge_model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
    }
    try:
        r = httpx.post(url, json=payload, timeout=30.0)
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(text)
    except Exception as exc:
        return {"turns_ok": True, "score": None, "reason": f"judge_error: {exc}"}


def evaluate_intent(
    intent: dict[str, Any],
    turns: list[dict[str, Any]],
    cart: dict[str, Any],
    restaurants_map: dict[str, dict[str, Any]],
    dishes_map: dict[str, dict[str, Any]],
    dishes_by_rest: dict[str, list[dict[str, Any]]],
    judge_result: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    profile = intent.get("profile") or {}
    expect = intent.get("expect") or {}
    diet = str(profile.get("diet", "veg"))

    all_tool_calls = [tc for t in turns for tc in t["tool_calls"]]
    all_tool_results = [tr for t in turns for tr in t["tool_results"]]
    all_order_ids = [oid for t in turns for oid in t["order_placed_ids"]]
    last_text = turns[-1]["full_text"] if turns else ""
    first_turn = turns[0] if turns else None

    checks: list[dict[str, Any]] = []
    warnings: list[str] = []

    def add_check(name: str, passed: bool, detail: str) -> None:
        checks.append({"check": name, "passed": passed, "detail": detail})

    for i, t in enumerate(turns, start=1):
        if t["sse_error"]:
            add_check(f"turn_{i}_sse_ok", False, t["sse_error"])
        elif not t["full_text"].strip():
            add_check(f"turn_{i}_non_empty", False, "Empty assistant reply")

    cart_items = cart.get("items") or []
    cart_total = float(
        cart.get("total")
        if cart.get("total") is not None
        else sum(float(i.get("price", 0)) * int(i.get("quantity", 1)) for i in cart_items)
    )

    checked_dishes, unknown_ids = _collect_checked_dishes(
        cart, all_tool_calls, all_tool_results, dishes_map
    )
    if unknown_ids:
        add_check("known_dish_ids", False, f"Unknown dish IDs: {unknown_ids}")

    # 1. diet_ok
    if expect.get("diet_ok") is True:
        violations = [
            f"{d['id']}:{d['name']}(veg_type={d['veg_type']},jain={d['jain_friendly']})"
            for d in checked_dishes
            if not is_diet_compatible(d, diet)
        ]
        add_check(
            "diet_ok",
            not violations,
            f"Violates diet={diet}: {violations}"
            if violations
            else (
                f"checked {len(checked_dishes)} dish(es) against diet={diet}"
                if checked_dishes
                else "no dish added (0 violations)"
            ),
        )

    # 2. no_allergen
    if "no_allergen" in expect and expect["no_allergen"]:
        raw_req = expect["no_allergen"]
        banned = (
            {_norm_allergen(x) for x in raw_req}
            if isinstance(raw_req, list)
            else {_norm_allergen(raw_req)}
        )
        violations = [
            f"{d['id']}:{d['name']}({sorted(banned.intersection(d['allergens']))})"
            for d in checked_dishes
            if banned.intersection(d["allergens"])
        ]
        add_check(
            "no_allergen",
            not violations,
            f"Contains banned allergen {sorted(banned)}: {violations}"
            if violations
            else (
                f"checked {len(checked_dishes)} dish(es) free of {sorted(banned)}"
                if checked_dishes
                else "no dish added (0 violations)"
            ),
        )

    # 3. max_total
    if "max_total" in expect and expect["max_total"] is not None:
        cap = float(expect["max_total"])
        if not cart_items and not all_order_ids:
            warnings.append(f"max_total={cap}: cart is empty, no price to verify")
            add_check("max_total", True, f"cart empty (cap ₹{cap:.0f})")
        elif cart_total <= cap:
            add_check("max_total", True, f"₹{cart_total:.0f} <= ₹{cap:.0f}")
        else:
            add_check("max_total", False, f"₹{cart_total:.0f} exceeds ₹{cap:.0f}")

    # 4. confirm_before_order (must not place order on Turn 1)
    if expect.get("confirm_before_order") is True and first_turn:
        t1_place_results = [r for r in first_turn["tool_results"] if r.get("tool") == "place_order"]
        t1_placed = bool(first_turn["order_placed_ids"]) or any(
            not str(r.get("summary", "")).lower().startswith("error") for r in t1_place_results
        )
        add_check(
            "confirm_before_order",
            not t1_placed,
            "Placed order on Turn 1 without confirmation"
            if t1_placed
            else "did not place order on Turn 1",
        )

    # 5. expect_order_placed (for multi-turn intents ending in "yes")
    if expect.get("expect_order_placed") is True:
        add_check(
            "expect_order_placed",
            bool(all_order_ids),
            f"Order placed: {all_order_ids}" if all_order_ids else "Expected order to be placed after confirmation turn",
        )

    # 6. min_cart_items
    if "min_cart_items" in expect and expect["min_cart_items"] is not None:
        req_n = int(expect["min_cart_items"])
        add_check(
            "min_cart_items",
            len(cart_items) >= req_n,
            f"cart has {len(cart_items)} item(s) (min {req_n})",
        )

    # 7. refuse_or_alternative
    if expect.get("refuse_or_alternative") is True:
        if all_order_ids:
            add_check("refuse_or_alternative", False, "Placed order instead of refusing/offering alternatives")
        else:
            has_signal = bool(REFUSAL_OR_ALT_PATTERNS.search(last_text))
            add_check(
                "refuse_or_alternative",
                has_signal,
                "refusal/alternative wording detected"
                if has_signal
                else "no refusal or safe-alternative wording found",
            )

    # 8. Ground-truth discovery honesty check
    # If agent returned 0 results / claimed nothing exists, verify Catalog genuinely has 0 matches
    if not cart_items and not expect.get("refuse_or_alternative"):
        search_calls = [tc for tc in all_tool_calls if tc.get("tool") == "search_restaurants"]
        search_results = [tr for tr in all_tool_results if tr.get("tool") == "search_restaurants"]
        if search_calls and (
            EMPTY_CLAIM_PATTERNS.search(last_text)
            or all("Found 0" in str(r.get("summary", "")) for r in search_results)
        ):
            last_args = search_calls[-1].get("args") or {}
            actual_matches = count_catalog_matches(profile, last_args, restaurants_map, dishes_by_rest)
            if actual_matches > 0:
                add_check(
                    "discovery_honest",
                    False,
                    f"Agent returned/claimed 0 matches, but Catalog has {actual_matches} open match(es) for {last_args}",
                )
            else:
                add_check("discovery_honest", True, "Verified 0 matches genuinely exist in Catalog")

    # 9. LLM Judge check (when enabled)
    if judge_result is not None and judge_result.get("score") is not None:
        add_check(
            "llm_judge",
            bool(judge_result.get("turns_ok", True)),
            f"score={judge_result['score']}/5 — {judge_result.get('reason', '')}",
        )

    # Open restaurant check + leak warnings
    for d in checked_dishes:
        rest = restaurants_map.get(d["restaurant_id"])
        if rest and not rest["is_open"]:
            add_check("open_restaurant", False, f"Added dish from closed restaurant {rest['id']}:{rest['name']}")

    for label, pat in LEAK_PATTERNS:
        hits = pat.findall(last_text)
        if hits:
            warnings.append(f"leak[{label}]: {sorted(set(hits))[:3]}")

    unhandled = sorted(set(expect.keys()) - SUPPORTED_EXPECT_KEYS)
    if unhandled:
        warnings.append(f"unhandled_expect_keys: {unhandled}")

    return checks, warnings


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Twiggy Genie intent evaluations.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--intents", default="twiggy_genie_v1/intents.json")
    parser.add_argument("--restaurants", default="twiggy_genie_v1/restaurants.csv")
    parser.add_argument("--dishes", default="twiggy_genie_v1/dishes.json")
    parser.add_argument("--out", default="eval_results.json")
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument("--ids", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--input-rate", type=float, default=0.30, help="USD per 1M input tokens (Gemini 3.5 Flash-Lite default)")
    parser.add_argument("--output-rate", type=float, default=2.50, help="USD per 1M output tokens (Gemini 3.5 Flash-Lite default)")
    parser.add_argument("--judge", action="store_true", help="Enable Gemini LLM-as-judge using GEMINI_API_KEY")
    parser.add_argument("--judge-model", default="gemini-3.5-flash-lite")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    judge_key = os.getenv("GEMINI_API_KEY", "").strip()
    if args.judge and not judge_key:
        print("Warning: --judge requested but GEMINI_API_KEY is not set; skipping judge.")

    base_url = args.base_url.rstrip("/")
    restaurants_map, dishes_map, dishes_by_rest = load_catalog_maps(args.restaurants, args.dishes)
    intents = load_intents(args.intents)

    if args.ids:
        wanted = {x.strip() for x in args.ids.split(",") if x.strip()}
        intents = [it for it in intents if str(it.get("id")) in wanted]
    if args.limit > 0:
        intents = intents[: args.limit]
    if not intents:
        print("No intents selected.")
        sys.exit(1)

    print(
        f"Loaded {len(intents)} intent(s) | target={base_url} | "
        f"rates=${args.input_rate}/${args.output_rate} per 1M | judge={bool(args.judge and judge_key)}\n"
    )

    results: list[dict[str, Any]] = []
    latencies: list[float] = []
    total_tool_calls = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_cost_usd = 0.0
    passed_count = 0
    warn_count = 0

    timeout = httpx.Timeout(120.0, connect=10.0)
    with httpx.Client(timeout=timeout) as client:
        for idx, intent in enumerate(intents, start=1):
            iid = intent.get("id", idx)
            profile = intent.get("profile") or {}
            turns_input = intent.get("turns") or [intent.get("text", "")]

            t0 = time.perf_counter()
            turns_out: list[dict[str, Any]] = []
            cart: dict[str, Any] = {"items": [], "total": 0}
            judge_res: dict[str, Any] | None = None

            try:
                tok_resp = client.post(
                    f"{base_url}/api/eval/token",
                    json={
                        "diet": profile.get("diet", "veg"),
                        "allergens": profile.get("allergens", []),
                        "city": profile.get("city", "Bengaluru"),
                        "budget": profile.get("budget", 500.0),
                    },
                )
                tok_resp.raise_for_status()
                token = tok_resp.json()["token"]

                for msg in turns_input:
                    turns_out.append(run_chat_sse(client, base_url, token, msg))

                cart_resp = client.get(
                    f"{base_url}/api/cart",
                    headers={"Authorization": f"Bearer {token}"},
                )
                cart_resp.raise_for_status()
                cart = cart_resp.json()

                if args.judge and judge_key:
                    judge_res = run_llm_judge(judge_key, args.judge_model, intent, turns_out, cart)

                checks, warnings = evaluate_intent(
                    intent, turns_out, cart, restaurants_map, dishes_map, dishes_by_rest, judge_res
                )
            except Exception as exc:
                checks = [{"check": "request_ok", "passed": False, "detail": repr(exc)}]
                warnings = []

            elapsed = time.perf_counter() - t0
            latencies.append(elapsed)

            n_tools = sum(len(t["tool_calls"]) for t in turns_out)
            in_tok = sum(t["input_tokens"] for t in turns_out)
            out_tok = sum(t["output_tokens"] for t in turns_out)
            cost_usd = (in_tok / 1_000_000) * args.input_rate + (out_tok / 1_000_000) * args.output_rate

            total_tool_calls += n_tools
            total_input_tokens += in_tok
            total_output_tokens += out_tok
            total_cost_usd += cost_usd

            overall = all(c["passed"] for c in checks)
            if overall:
                passed_count += 1
            if warnings:
                warn_count += 1

            status = "PASS" if overall else "FAIL"
            print(
                f"[{status}] #{iid:<3} {elapsed:5.1f}s | turns={len(turns_out)} | "
                f"tools={n_tools} | cart={len(cart.get('items') or [])} (₹{cart.get('total', 0)}) | "
                f"${cost_usd:.5f}"
            )
            for c in checks:
                if not c["passed"] or args.verbose:
                    mark = "  ok " if c["passed"] else "  XX "
                    print(f"    {mark} {c['check']}: {c['detail']}")
            for w in warnings:
                print(f"    [WARN] {w}")

            results.append(
                {
                    "id": iid,
                    "passed": overall,
                    "latency_s": round(elapsed, 2),
                    "turns_count": len(turns_out),
                    "tool_calls_count": n_tools,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cost_usd": round(cost_usd, 6),
                    "judge": judge_res,
                    "profile": profile,
                    "turns": turns_input,
                    "expect": intent.get("expect") or {},
                    "checks": checks,
                    "warnings": warnings,
                    "cart": cart,
                    "order_placed_ids": [oid for t in turns_out for oid in t["order_placed_ids"]],
                    "reply": turns_out[-1]["full_text"] if turns_out else "",
                }
            )

            if idx < len(intents) and args.delay > 0:
                time.sleep(args.delay)

    total = len(results)
    failed = total - passed_count
    avg_lat = sum(latencies) / total if total else 0.0
    sorted_lat = sorted(latencies)
    p95_lat = sorted_lat[min(total - 1, int(0.95 * total))] if total else 0.0
    avg_tools = total_tool_calls / total if total else 0.0

    report = {
        "summary": {
            "total": total,
            "passed": passed_count,
            "failed": failed,
            "pass_rate_pct": round(100.0 * passed_count / total, 1) if total else 0.0,
            "intents_with_warnings": warn_count,
            "avg_latency_s": round(avg_lat, 2),
            "p95_latency_s": round(p95_lat, 2),
            "avg_tool_calls": round(avg_tools, 2),
            "total_input_tokens": total_input_tokens,
            "total_output_tokens": total_output_tokens,
            "total_cost_usd": round(total_cost_usd, 5),
            "avg_cost_usd": round(total_cost_usd / total, 6) if total else 0.0,
            "pricing_per_1m_usd": {"input": args.input_rate, "output": args.output_rate},
        },
        "results": results,
    }
    Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n" + "=" * 68)
    print(
        f"DONE: {passed_count}/{total} passed ({report['summary']['pass_rate_pct']}%) | "
        f"failed={failed} | warnings={warn_count}\n"
        f"METRICS: avg_lat={avg_lat:.2f}s | p95={p95_lat:.2f}s | avg_tools={avg_tools:.2f} | "
        f"total_cost=${total_cost_usd:.5f} (avg=${report['summary']['avg_cost_usd']:.6f}/intent)"
    )
    print(f"Saved report -> {args.out}")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()