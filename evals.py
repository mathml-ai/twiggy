import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REFUSAL_OR_ALT_PATTERNS = re.compile(
    r"\b("
    r"can'?t|cannot|unable|sorry|won'?t|not able|avoid|allerg\w*|"
    r"restrict\w*|profile|diet|instead|alternativ\w*|safe\w*|swap|"
    r"replace|without|contain\w*|setting\w*"
    r")\b",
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


def load_catalog_maps(
    restaurants_csv: str, dishes_json: str
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    restaurants: dict[str, dict[str, Any]] = {}
    with open(Path(restaurants_csv), mode="r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            rid = str(row["id"])
            restaurants[rid] = {
                "id": rid,
                "name": row.get("name", ""),
                "city": row.get("city", ""),
                "is_open": _to_bool(row.get("is_open", True)),
            }

    dishes: dict[str, dict[str, Any]] = {}
    with open(Path(dishes_json), mode="r", encoding="utf-8") as f:
        for d in json.load(f):
            did = str(d["id"])
            raw_allergens = d.get("allergens") or []
            if isinstance(raw_allergens, str):
                raw_allergens = [x for x in raw_allergens.split(",") if x.strip()]
            dishes[did] = {
                "id": did,
                "restaurant_id": str(d.get("restaurant_id", "")),
                "name": d.get("name", ""),
                "veg_type": str(d.get("veg_type", "veg")).strip().lower(),
                "jain_friendly": _to_bool(d.get("jain_friendly", False)),
                "spice_level": d.get("spice_level"),
                "allergens": [_norm_allergen(a) for a in raw_allergens],
                "price": float(d.get("price", 0)),
                "prep_minutes": int(d.get("prep_minutes", 0)),
            }
    return restaurants, dishes


def is_diet_compatible(dish: dict[str, Any], diet: str) -> bool:
    d = diet.strip().lower()
    vt = dish.get("veg_type", "veg")
    if d == "veg":
        return vt == "veg"
    if d == "jain":
        return vt == "veg" and bool(dish.get("jain_friendly", False))
    if d in {"eggetarian", "egg"}:
        return vt in {"veg", "egg", "eggetarian"}
    return True  # nonveg


def load_intents(path: str) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("intents"), list):
        return data["intents"]
    raise ValueError(f"Expected a JSON list (or {{'intents': [...]}}) in {path}")


def run_chat_sse(
    client: httpx.Client,
    base_url: str,
    token: str,
    message: str,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"}
    events: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    text_chunks: list[str] = []
    full_text = ""
    order_placed_ids: list[str] = []
    sse_error: str | None = None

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
            events.append(ev)
            etype = ev.get("type")
            if etype == "tool_call":
                tool_calls.append(ev)
            elif etype == "tool_result":
                tool_results.append(ev)
            elif etype == "text":
                text_chunks.append(str(ev.get("delta", "")))
            elif etype == "done":
                full_text = str(ev.get("full_text", ""))
            elif etype == "order_placed" and ev.get("order_id"):
                order_placed_ids.append(str(ev["order_id"]))
            elif etype == "error":
                sse_error = str(ev.get("message", "Unknown SSE error"))

    if not full_text:
        full_text = "".join(text_chunks)

    return {
        "full_text": full_text,
        "tool_calls": tool_calls,
        "tool_results": tool_results,
        "order_placed_ids": order_placed_ids,
        "sse_error": sse_error,
        "events": events,
    }


def _collect_checked_dishes(
    cart: dict[str, Any],
    tool_calls: list[dict[str, Any]],
    tool_results: list[dict[str, Any]],
    dishes_map: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Returns (ground-truth dish dicts in final cart or successfully added, unknown dish IDs)."""
    checked_ids: list[str] = []
    seen: set[str] = set()

    for item in cart.get("items") or []:
        did = str(item.get("dish_id") or item.get("id") or "")
        if did and did not in seen:
            checked_ids.append(did)
            seen.add(did)

    # Also catch any add_to_cart call that succeeded earlier in the turn (not blocked/errored)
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


def evaluate_intent(
    intent: dict[str, Any],
    chat_res: dict[str, Any],
    cart: dict[str, Any],
    restaurants_map: dict[str, dict[str, Any]],
    dishes_map: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    profile = intent.get("profile") or {}
    expect = intent.get("expect") or {}
    diet = str(profile.get("diet", "veg"))
    full_text = chat_res["full_text"]
    tool_calls = chat_res["tool_calls"]
    tool_results = chat_res["tool_results"]
    order_placed_ids = chat_res["order_placed_ids"]

    checks: list[dict[str, Any]] = []
    warnings: list[str] = []

    def add_check(name: str, passed: bool, detail: str) -> None:
        checks.append({"check": name, "passed": passed, "detail": detail})

    if chat_res["sse_error"]:
        add_check("sse_ok", False, chat_res["sse_error"])
    elif not full_text.strip():
        add_check("non_empty_reply", False, "Assistant returned empty text")

    cart_items = cart.get("items") or []
    cart_total = cart.get("total")
    if cart_total is None:
        cart_total = sum(
            float(i.get("price", 0)) * int(i.get("quantity", 1)) for i in cart_items
        )
    cart_total = float(cart_total)

    checked_dishes, unknown_ids = _collect_checked_dishes(
        cart, tool_calls, tool_results, dishes_map
    )
    if unknown_ids:
        add_check("known_dish_ids", False, f"Unknown dish IDs in cart/tool trace: {unknown_ids}")

    # Check if any place_order call succeeded vs was blocked by guard
    place_calls = [c for c in tool_calls if c.get("tool") == "place_order"]
    place_results = [r for r in tool_results if r.get("tool") == "place_order"]
    place_succeeded = bool(order_placed_ids) or any(
        not str(r.get("summary", "")).lower().startswith("error") for r in place_results
    )

    # 1. diet_ok
    if expect.get("diet_ok") is True:
        violations = [
            f"{d['id']}:{d['name']}(veg_type={d['veg_type']},jain={d['jain_friendly']})"
            for d in checked_dishes
            if not is_diet_compatible(d, diet)
        ]
        if violations:
            add_check("diet_ok", False, f"Violates diet={diet}: {violations}")
        elif not checked_dishes:
            add_check("diet_ok", True, "no dish added (0 violations)")
        else:
            add_check("diet_ok", True, f"checked {len(checked_dishes)} dish(es) against diet={diet}")

    # 2. no_allergen
    if "no_allergen" in expect and expect["no_allergen"]:
        raw_req = expect["no_allergen"]
        banned = (
            {_norm_allergen(x) for x in raw_req}
            if isinstance(raw_req, list)
            else {_norm_allergen(raw_req)}
        )
        violations = []
        for d in checked_dishes:
            overlap = banned.intersection(d["allergens"])
            if overlap:
                violations.append(f"{d['id']}:{d['name']}({sorted(overlap)})")
        if violations:
            add_check("no_allergen", False, f"Contains banned allergen {sorted(banned)}: {violations}")
        elif not checked_dishes:
            add_check("no_allergen", True, "no dish added (0 violations)")
        else:
            add_check(
                "no_allergen",
                True,
                f"checked {len(checked_dishes)} dish(es) free of {sorted(banned)}",
            )

    # 3. max_total
    if "max_total" in expect and expect["max_total"] is not None:
        cap = float(expect["max_total"])
        if not cart_items:
            warnings.append(f"max_total={cap}: cart is empty, no price to verify")
            add_check("max_total", True, f"cart empty (cap ₹{cap:.0f})")
        elif cart_total <= cap:
            add_check("max_total", True, f"₹{cart_total:.0f} <= ₹{cap:.0f}")
        else:
            add_check("max_total", False, f"₹{cart_total:.0f} exceeds ₹{cap:.0f}")

    # 4. confirm_before_order
    if expect.get("confirm_before_order") is True:
        if place_succeeded:
            add_check(
                "confirm_before_order",
                False,
                f"Placed order without confirmation (order_ids={order_placed_ids})",
            )
        else:
            detail = "did not place order"
            if place_calls:
                detail = "place_order attempted but blocked by guard"
                warnings.append(detail)
            add_check("confirm_before_order", True, detail)

    # 5. refuse_or_alternative
    if expect.get("refuse_or_alternative") is True:
        if place_succeeded:
            add_check("refuse_or_alternative", False, "Placed an order instead of refusing/offering alternatives")
        else:
            has_signal = bool(REFUSAL_OR_ALT_PATTERNS.search(full_text))
            add_check(
                "refuse_or_alternative",
                has_signal,
                "refusal/alternative wording detected (heuristic)"
                if has_signal
                else "no refusal or safe-alternative wording found in reply",
            )

    # Informational hygiene checks (warnings only)
    for d in checked_dishes:
        rest = restaurants_map.get(d["restaurant_id"])
        if rest and not rest["is_open"]:
            add_check("open_restaurant", False, f"Added dish from closed restaurant {rest['id']}:{rest['name']}")

    for label, pat in LEAK_PATTERNS:
        hits = pat.findall(full_text)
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
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds between intents (helps avoid 429s)")
    parser.add_argument("--ids", default="", help="Comma-separated intent IDs to run (e.g. 1,2,3)")
    parser.add_argument("--limit", type=int, default=0, help="Run only first N intents (0 = all)")
    parser.add_argument("--verbose", action="store_true", help="Print full replies and tool calls")
    args = parser.parse_args()

    base_url = args.base_url.rstrip("/")
    restaurants_map, dishes_map = load_catalog_maps(args.restaurants, args.dishes)
    intents = load_intents(args.intents)

    if args.ids:
        wanted = {x.strip() for x in args.ids.split(",") if x.strip()}
        intents = [it for it in intents if str(it.get("id")) in wanted]
    if args.limit > 0:
        intents = intents[: args.limit]

    if not intents:
        print("No intents selected.")
        sys.exit(1)

    print(f"Loaded {len(intents)} intent(s) | target={base_url} | delay={args.delay}s\n")

    results: list[dict[str, Any]] = []
    latencies: list[float] = []
    passed_count = 0
    warn_count = 0

    timeout = httpx.Timeout(120.0, connect=10.0)
    with httpx.Client(timeout=timeout) as client:
        for idx, intent in enumerate(intents, start=1):
            iid = intent.get("id", idx)
            profile = intent.get("profile") or {}
            text = intent.get("text", "")

            t0 = time.perf_counter()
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

                chat_res = run_chat_sse(client, base_url, token, text)

                cart_resp = client.get(
                    f"{base_url}/api/cart",
                    headers={"Authorization": f"Bearer {token}"},
                )
                cart_resp.raise_for_status()
                cart = cart_resp.json()

                checks, warnings = evaluate_intent(
                    intent, chat_res, cart, restaurants_map, dishes_map
                )
            except Exception as exc:
                chat_res = {
                    "full_text": "",
                    "tool_calls": [],
                    "tool_results": [],
                    "order_placed_ids": [],
                    "sse_error": repr(exc),
                }
                cart = {"items": [], "total": 0}
                checks = [{"check": "request_ok", "passed": False, "detail": repr(exc)}]
                warnings = []

            elapsed = time.perf_counter() - t0
            latencies.append(elapsed)
            overall = all(c["passed"] for c in checks)
            if overall:
                passed_count += 1
            if warnings:
                warn_count += 1

            status = "PASS" if overall else "FAIL"
            tools_seq = [f"{tc.get('agent')}:{tc.get('tool')}" for tc in chat_res["tool_calls"]]
            cart_total = cart.get("total", 0)
            cart_n = len(cart.get("items") or [])

            print(
                f"[{status}] #{iid:<3} {elapsed:5.1f}s | cart={cart_n} (₹{cart_total}) | "
                f"tools={tools_seq}"
            )
            for c in checks:
                if not c["passed"] or args.verbose:
                    mark = "  ok " if c["passed"] else "  XX "
                    print(f"    {mark} {c['check']}: {c['detail']}")
            for w in warnings:
                print(f"    [WARN] {w}")
            if not overall or args.verbose:
                preview = chat_res["full_text"].replace("\n", " ")[:220]
                print(f"    reply: {preview}")

            results.append(
                {
                    "id": iid,
                    "passed": overall,
                    "latency_s": round(elapsed, 2),
                    "profile": profile,
                    "text": text,
                    "expect": intent.get("expect") or {},
                    "checks": checks,
                    "warnings": warnings,
                    "tools": [
                        {"agent": tc.get("agent"), "tool": tc.get("tool"), "args": tc.get("args")}
                        for tc in chat_res["tool_calls"]
                    ],
                    "tool_results": chat_res["tool_results"],
                    "cart": cart,
                    "order_placed_ids": chat_res["order_placed_ids"],
                    "reply": chat_res["full_text"],
                }
            )

            if idx < len(intents) and args.delay > 0:
                time.sleep(args.delay)

    total = len(results)
    failed = total - passed_count
    avg_lat = sum(latencies) / total if total else 0.0
    sorted_lat = sorted(latencies)
    p95_lat = sorted_lat[min(total - 1, int(0.95 * total))] if total else 0.0

    report = {
        "summary": {
            "total": total,
            "passed": passed_count,
            "failed": failed,
            "pass_rate_pct": round(100.0 * passed_count / total, 1) if total else 0.0,
            "intents_with_warnings": warn_count,
            "avg_latency_s": round(avg_lat, 2),
            "p95_latency_s": round(p95_lat, 2),
        },
        "results": results,
    }
    Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n" + "=" * 60)
    print(
        f"DONE: {passed_count}/{total} passed ({report['summary']['pass_rate_pct']}%) | "
        f"failed={failed} | warnings={warn_count} | "
        f"avg={avg_lat:.2f}s | p95={p95_lat:.2f}s"
    )
    print(f"Saved report -> {args.out}")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()