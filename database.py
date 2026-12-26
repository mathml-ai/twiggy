import hashlib
import json
import secrets
import sqlite3
import time
from typing import Any
from collections import Counter

from catalog import Catalog

DB_PATH = "twiggy.db"
HIGH_VALUE_THRESHOLD = 2000.0
CONFIRMATION_TTL_SEC = 300  # 5 minutes
STATUS_STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            email TEXT UNIQUE,
            password_hash TEXT,
            token TEXT UNIQUE,
            city TEXT,
            address TEXT,
            diet TEXT,
            allergens_json TEXT,
            budget REAL,
            lat REAL,
            lng REAL,
            location_source TEXT DEFAULT 'city_center'
        );
        CREATE TABLE IF NOT EXISTS carts (
            user_id TEXT PRIMARY KEY,
            restaurant_id TEXT,
            items_json TEXT,
            updated_at REAL
        );
        CREATE TABLE IF NOT EXISTS confirmations (
            id TEXT PRIMARY KEY,
            user_id TEXT,
            cart_hash TEXT,
            total REAL,
            requires_high_value_confirm INTEGER,
            expires_at REAL,
            used INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            user_id TEXT,
            restaurant_id TEXT,
            items_json TEXT,
            total REAL,
            status TEXT,
            created_at REAL
        );
        CREATE TABLE IF NOT EXISTS user_memory (
            user_id TEXT PRIMARY KEY,
            summary TEXT,
            updated_at REAL
        );
        CREATE TABLE IF NOT EXISTS chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            role TEXT,
            content TEXT,
            created_at REAL
        );
        CREATE INDEX IF NOT EXISTS idx_chat_user ON chat_messages(user_id, id);
        CREATE TABLE IF NOT EXISTS chat_sessions (
            user_id TEXT PRIMARY KEY,
            summary TEXT DEFAULT '',
            recent_json TEXT DEFAULT '[]',
            updated_at REAL
        );
        CREATE TABLE IF NOT EXISTS shared_carts (
            code TEXT PRIMARY KEY,
            host_user_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL
        );
        """)

        # Safe migration for existing twiggy.db files created before lat/lng were added
        for col_def in (
            "lat REAL",
            "lng REAL",
            "location_source TEXT DEFAULT 'city_center'",
        ):
            try:
                c.execute(f"ALTER TABLE users ADD COLUMN {col_def}")
            except sqlite3.OperationalError:
                pass  # column already exists
        


def _hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()


def _cart_hash(restaurant_id: str, items: list[dict]) -> str:
    canonical = json.dumps(
        {"r": restaurant_id, "i": sorted([(x["dish_id"], x["quantity"]) for x in items])},
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def create_user(
    email: str,
    password: str,
    city: str,
    diet: str,
    allergens: list[str],
    budget: float = 500.0,
    address: str = "",
    lat: float | None = None,
    lng: float | None = None,
    location_source: str = "city_center",
) -> dict:
    uid = f"u_{secrets.token_hex(6)}"
    token = secrets.token_urlsafe(24)
    with _conn() as c:
        c.execute(
            """
            INSERT INTO users (
                id, email, password_hash, token, city, address,
                diet, allergens_json, budget, lat, lng, location_source
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                email,
                _hash_pw(password),
                token,
                city,
                address or f"Central {city}",
                diet,
                json.dumps(allergens),
                budget,
                lat,
                lng,
                location_source,
            ),
        )
    return get_user_by_token(token)  # type: ignore


def update_user_profile(user_id: str, updates: dict) -> dict:
    allowed = {"city", "address", "diet", "budget", "lat", "lng", "location_source"}
    sets, vals = [], []
    for k, v in updates.items():
        if k in allowed and v is not None:
            sets.append(f"{k}=?")
            vals.append(v)
        elif k == "allergens" and v is not None:
            sets.append("allergens_json=?")
            vals.append(json.dumps(v))
    if sets:
        vals.append(user_id)
        with _conn() as c:
            c.execute(f"UPDATE users SET {', '.join(sets)} WHERE id=?", vals)
    with _conn() as c:
        row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return _row_to_user(row)


def _row_to_user(row: sqlite3.Row) -> dict:
    keys = row.keys()
    return {
        "id": row["id"],
        "email": row["email"],
        "token": row["token"],
        "city": row["city"],
        "address": row["address"],
        "diet": row["diet"],
        "allergens": json.loads(row["allergens_json"] or "[]"),
        "budget": row["budget"],
        "lat": row["lat"] if "lat" in keys else None,
        "lng": row["lng"] if "lng" in keys else None,
        "location_source": (row["location_source"] if "location_source" in keys else None) or "city_center",
    }

def authenticate_user(email: str, password: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM users WHERE email=? AND password_hash=?", (email, _hash_pw(password))).fetchone()
    return _row_to_user(row) if row else None


def get_user_by_token(token: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM users WHERE token=?", (token,)).fetchone()
    return _row_to_user(row) if row else None





def view_cart(user_id: str, catalog: Catalog) -> dict:
    with _conn() as c:
        row = c.execute("SELECT * FROM carts WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        return {"restaurant_id": None, "restaurant_name": None, "items": [], "total": 0.0}
    items = json.loads(row["items_json"])
    rest = catalog.restaurants.get(row["restaurant_id"])
    total = sum(x["price"] * x["quantity"] for x in items)
    return {
        "restaurant_id": row["restaurant_id"],
        "restaurant_name": rest["name"] if rest else None,
        "items": items,
        "total": round(total, 2),
    }


def manage_cart(user: dict, dish_id: str, quantity: int, catalog: Catalog) -> dict:
    dish = catalog.dishes.get(str(dish_id))
    if not dish:
        return {"error": f"Dish {dish_id} not found."}
    rest = catalog.restaurants.get(dish["restaurant_id"])
    if not rest:
        return {"error": "Restaurant not found."}

    cart = view_cart(user["id"], catalog)
    items = cart["items"]

    if quantity <= 0:
        # No-op if the dish isn't in the cart; prevents overwriting restaurant_id
        if not any(x["dish_id"] == dish["id"] for x in items):
            return cart
        items = [x for x in items if x["dish_id"] != dish["id"]]
        target_rest_id = cart["restaurant_id"]
    else:
        # Code-level guardrail check (only when adding/keeping item)
        ok, reason = catalog.validate_dish_for_user(dish, rest, user)
        if not ok:
            return {"error": reason}

        # Enforce single-restaurant cart
        if cart["restaurant_id"] and cart["restaurant_id"] != rest["id"]:
            items = []

        items = [x for x in items if x["dish_id"] != dish["id"]]
        items.append({
            "dish_id": dish["id"],
            "name": dish["name"],
            "price": dish["price"],
            "quantity": quantity,
        })
        target_rest_id = rest["id"]

    with _conn() as c:
        if not items:
            c.execute("DELETE FROM carts WHERE user_id=?", (user["id"],))
        else:
            c.execute(
                "INSERT OR REPLACE INTO carts VALUES (?, ?, ?, ?)",
                (user["id"], target_rest_id, json.dumps(items), time.time()),
            )
    return view_cart(user["id"], catalog)


def generate_order_preview(user: dict, catalog: Catalog) -> dict:
    cart = view_cart(user["id"], catalog)
    if not cart["items"]:
        return {"error": "Cart is empty."}
    rest = catalog.restaurants[cart["restaurant_id"]]
    ok, reason = catalog.check_restaurant_status(rest)
    if not ok:
        return {"error": reason}

    conf_id = f"conf_{secrets.token_hex(6)}"
    chash = _cart_hash(cart["restaurant_id"], cart["items"])
    high_val = cart["total"] > HIGH_VALUE_THRESHOLD

    with _conn() as c:
        c.execute(
            "INSERT INTO confirmations VALUES (?, ?, ?, ?, ?, ?, 0)",
            (conf_id, user["id"], chash, cart["total"], int(high_val), time.time() + CONFIRMATION_TTL_SEC),
        )

    return {
        "confirmation_id": conf_id,
        "restaurant_name": rest["name"],
        "items": cart["items"],
        "total": cart["total"],
        "requires_high_value_confirm": high_val,
        "budget_warning": cart["total"] > user["budget"],
        "expires_in_seconds": CONFIRMATION_TTL_SEC,
    }


def execute_order(user: dict, confirmation_id: str, catalog: Catalog, confirm_high_value: bool = False) -> dict:
    with _conn() as c:
        conf = c.execute("SELECT * FROM confirmations WHERE id=? AND user_id=?", (confirmation_id, user["id"])).fetchone()
    if not conf:
        return {"error": "Invalid confirmation_id."}
    if conf["used"]:
        return {"error": "Confirmation already used."}
    if time.time() > conf["expires_at"]:
        return {"error": "Confirmation expired. Please call preview_order again."}

    cart = view_cart(user["id"], catalog)
    if not cart["items"] or _cart_hash(cart["restaurant_id"], cart["items"]) != conf["cart_hash"]:
        return {"error": "Cart changed after preview. Please call preview_order again."}

    rest = catalog.restaurants[cart["restaurant_id"]]
    ok, reason = catalog.check_restaurant_status(rest)
    if not ok:
        return {"error": reason}

    if conf["requires_high_value_confirm"] and not confirm_high_value:
        return {
            "error": f"Order total ₹{cart['total']} exceeds ₹{int(HIGH_VALUE_THRESHOLD)}. Ask the user to confirm again and pass confirm_high_value=True."
        }

    order_id = f"ord_{secrets.token_hex(6)}"
    now = time.time()
    with _conn() as c:
        c.execute("UPDATE confirmations SET used=1 WHERE id=?", (confirmation_id,))
        c.execute(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)",
            (order_id, user["id"], rest["id"], json.dumps(cart["items"]), cart["total"], "PLACED", now),
        )
        c.execute("DELETE FROM carts WHERE user_id=?", (user["id"],))

    return {"order_id": order_id, "status": "PLACED", "total": cart["total"], "restaurant_name": rest["name"]}


def get_order_status(user_id: str, order_id: str) -> dict:
    with _conn() as c:
        row = c.execute("SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, user_id)).fetchone()
    if not row:
        return {"error": f"Order {order_id} not found."}
    status = row["status"]
    if status != "CANCELLED":
        # Simulator: advances 1 stage every 15 seconds
        idx = min(len(STATUS_STEPS) - 1, int((time.time() - row["created_at"]) // 15))
        status = STATUS_STEPS[idx]
    return {
        "order_id": row["id"],
        "status": status,
        "total": row["total"],
        "items": json.loads(row["items_json"]),
    }
def get_active_confirmation(user_id: str) -> dict | None:
    with _conn() as c:
        row = c.execute(
            """
            SELECT id, total, expires_at
            FROM confirmations
            WHERE user_id = ? AND used = 0 AND expires_at > ?
            ORDER BY expires_at DESC
            LIMIT 1
            """,
            (user_id, time.time()),
        ).fetchone()
    if not row:
        return None
    return {"confirmation_id": row["id"], "total": row["total"], "expires_at": row["expires_at"]}
def create_share_link(host_user_id: str, ttl_seconds: int = 3600) -> dict:
    code = f"shr_{secrets.token_hex(4)}"
    now = time.time()
    with _conn() as c:
        c.execute(
            "INSERT INTO shared_carts (code, host_user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (code, host_user_id, now, now + ttl_seconds),
        )
    return {"code": code, "expires_at": now + ttl_seconds}


def get_share_host(code: str) -> dict | None:
    with _conn() as c:
        row = c.execute(
            "SELECT host_user_id, expires_at FROM shared_carts WHERE code = ?",
            (code,),
        ).fetchone()
        if not row or row["expires_at"] < time.time():
            return None
        user_row = c.execute(
            "SELECT * FROM users WHERE id = ?",
            (row["host_user_id"],),
        ).fetchone()
        if not user_row:
            return None
        return _row_to_user(user_row)
def cancel_order(user_id: str, order_id: str) -> dict:
    live = get_order_status(user_id, order_id)
    if "error" in live:
        return live
    if live["status"] in ("OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"):
        return {"error": f"Cannot cancel order in state {live['status']}."}
    with _conn() as c:
        c.execute("UPDATE orders SET status='CANCELLED' WHERE id=? AND user_id=?", (order_id, user_id))
    return {"order_id": order_id, "status": "CANCELLED"}
def get_user_memory(user_id: str) -> str:
    with _conn() as c:
        row = c.execute("SELECT summary FROM user_memory WHERE user_id=?", (user_id,)).fetchone()
    return row["summary"] if row else ""


def save_user_memory(user_id: str, summary: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO user_memory VALUES (?, ?, ?)",
            (user_id, summary, time.time()),
        )
def get_recent_messages(user_id: str, limit: int = 6) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT role, content FROM chat_messages WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def save_chat_message(user_id: str, role: str, content: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT INTO chat_messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content, time.time()),
        )
def get_chat_session(user_id: str) -> dict:
    with _conn() as c:
        row = c.execute("SELECT summary, recent_json FROM chat_sessions WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        return {"summary": "", "recent": []}
    return {"summary": row["summary"] or "", "recent": json.loads(row["recent_json"] or "[]")}


def save_chat_session(user_id: str, summary: str, recent: list[dict]) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO chat_sessions VALUES (?, ?, ?, ?)",
            (user_id, summary, json.dumps(recent), time.time()),
        )
def get_top_past_orders(user_id: str, catalog: Catalog, limit: int = 3) -> list[str]:
    with _conn() as c:
        rows = c.execute(
            "SELECT restaurant_id, items_json FROM orders WHERE user_id=? AND status!='CANCELLED'",
            (user_id,),
        ).fetchall()
    counts = Counter()
    for r in rows:
        rest = catalog.restaurants.get(r["restaurant_id"])
        rname = rest["name"] if rest else r["restaurant_id"]
        for item in json.loads(r["items_json"]):
            counts[(rname, item["name"])] += item["quantity"]
    return [f"{dish} from {rest} ({cnt}x)" for (rest, dish), cnt in counts.most_common(limit)]