from pathlib import Path
import database as db
from catalog import Catalog
from agent.memory import get_context_hints

PROMPTS_DIR = Path("prompts")
catalog = Catalog("twiggy_genie_v1/restaurants.csv", "twiggy_genie_v1/dishes.json")


def format_user_profile(user: dict, cart: dict | None = None) -> str:
    missing = []
    if not user.get("city"):
        missing.append("city")
    if not user.get("diet"):
        missing.append("diet (veg/nonveg/jain/eggetarian)")
    if user.get("allergens") is None:
        missing.append("allergens")
    if not user.get("budget"):
        missing.append("budget")

    user_id = user.get("id")
    user_city = user.get("city") or ""
    user_memory = db.get_user_memory(user_id=user_id) if user_id else ""
    top_past_orders = db.get_top_past_orders(user_id=user_id, catalog=catalog) if user_id else []
    context_hints = get_context_hints(user_city) if user_city else "City not set"

    allergens = ", ".join(user.get("allergens") or []) or "None"
    past_orders_str = ", ".join(top_past_orders) or "None"
    cart_summary = "Empty"
    if cart and cart.get("items"):
        items_str = ", ".join(f"{i['quantity']}x {i['name']} (₹{i['price']})" for i in cart["items"])
        cart_summary = f"{cart['restaurant_name']} | {items_str} | Total: ₹{cart['total']}"

    return (
        "\n\n---\n"
        "## Current User Profile\n"
        f"- City: {user_city or 'MISSING'}\n"
        f"- Address: {user.get('address') or 'Not set'}\n"
        f"- Diet: {user.get('diet') or 'MISSING'}\n"
        f"- Allergens: {allergens}\n"
        f"- Default Budget: ₹{user.get('budget') or 'MISSING'}\n"
        f"- Missing Required Fields: {', '.join(missing) if missing else 'None'}\n"
        f"- Current Cart: {cart_summary}\n"
        f"- Memory: {user_memory or 'None'}\n"
        f"- Top Past Orders: {past_orders_str}\n"
        f"- Context Hints: {context_hints}\n"
    )


def load_prompt(name: str, user: dict, cart: dict | None = None) -> str:
    path = PROMPTS_DIR / f"{name}.md"
    base_prompt = path.read_text(encoding="utf-8")
    return base_prompt + format_user_profile(user, cart)