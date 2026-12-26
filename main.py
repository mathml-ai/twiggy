import asyncio
import json
import logging
import secrets
from typing import Literal

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
import database as db
from agent.memory import (
    append_turn_and_trim,
    roll_session_summary_bg,
    update_user_memory_bg,
)
from agent.runner import stream_genie_turn
from catalog import Catalog
from geocoding import geocode_address
from mcp_server import create_mcp_server, current_mcp_user

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("twiggy.main")

DietType = Literal["veg", "jain", "eggetarian", "nonveg"]

db.init_db()
catalog = Catalog("twiggy_genie_v1/restaurants.csv", "twiggy_genie_v1/dishes.json")
security = HTTPBearer()
mcp = create_mcp_server(catalog)
mcp_app = mcp.http_app(path="/mcp", transport="streamable-http")

app = FastAPI(title="Twiggy Commerce + MCP", lifespan=mcp_app.lifespan)


def resolve_user_location(
    address: str,
    city: str,
    lat: float | None = None,
    lng: float | None = None,
) -> tuple[float, float, str]:
    if lat is not None and lng is not None:
        logger.info(
            "[GEO] Using provided GPS coords | city=%r address=%r -> lat=%s lng=%s source=gps",
            city, address, lat, lng,
        )
        return float(lat), float(lng), "gps"

    res_lat, res_lng, loc_source = geocode_address(address, city)
    logger.info(
        "[GEO] Geocoded address | city=%r address=%r -> lat=%s lng=%s source=%s",
        city, address, res_lat, res_lng, loc_source,
    )
    return res_lat, res_lng, loc_source


@app.middleware("http")
async def mcp_auth_middleware(request: Request, call_next):
    if request.url.path.startswith("/mcp") and request.method != "OPTIONS":
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return JSONResponse({"error": "Missing Bearer token"}, status_code=401)
        user = db.get_user_by_token(auth.removeprefix("Bearer ").strip())
        if not user:
            return JSONResponse({"error": "Invalid token"}, status_code=401)
        token_ctx = current_mcp_user.set(user)
        try:
            return await call_next(request)
        finally:
            current_mcp_user.reset(token_ctx)
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["mcp-session-id"],
)


# --- Auth Dependency ---
def current_user(creds: HTTPAuthorizationCredentials = Depends(security)) -> dict:
    user = db.get_user_by_token(creds.credentials)
    if not user:
        raise HTTPException(401, "Invalid token")
    return user


# --- Schemas ---
class SignupReq(BaseModel):
    email: str
    password: str
    city: str = "Bengaluru"
    address: str = ""
    lat: float | None = None
    lng: float | None = None
    diet: DietType = "veg"
    allergens: list[str] = []
    budget: float = 500.0


class LoginReq(BaseModel):
    email: str
    password: str


class EvalTokenReq(BaseModel):
    diet: DietType = "veg"
    allergens: list[str] = []
    city: str = "Bengaluru"
    budget: float = 500.0


class ProfileUpdateReq(BaseModel):
    city: str | None = None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    diet: DietType | None = None
    allergens: list[str] | None = None
    budget: float | None = None


class CartItemReq(BaseModel):
    dish_id: str
    quantity: int = 1


class PlaceOrderReq(BaseModel):
    confirmation_id: str
    confirm_high_value: bool = False


class ChatReq(BaseModel):
    message: str


class ShareAddReq(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=1)


# --- Auth & Eval Contract ---
@app.post("/api/eval/token")
def eval_token(req: EvalTokenReq):
    lat, lng, loc_source = resolve_user_location("", req.city)
    user = db.create_user(
        email=f"eval_{secrets.token_hex(6)}@twiggy.test",
        password=secrets.token_hex(8),
        city=req.city,
        lat=lat,
        lng=lng,
        location_source=loc_source,
        diet=req.diet,
        allergens=req.allergens,
        budget=req.budget,
    )
    return {"token": user["token"]}


@app.post("/api/auth/signup")
def signup(req: SignupReq):
    try:
        lat, lng, loc_source = resolve_user_location(
            address=req.address,
            city=req.city,
            lat=req.lat,
            lng=req.lng,
        )
        payload = req.model_dump()
        payload["lat"] = lat
        payload["lng"] = lng
        payload["location_source"] = loc_source
        return db.create_user(**payload)
    except Exception:
        logger.exception("Signup failed for email=%s", req.email)
        raise HTTPException(400, "Email already registered")


@app.post("/api/auth/login")
def login(req: LoginReq):
    user = db.authenticate_user(req.email, req.password)
    if not user:
        raise HTTPException(401, "Invalid credentials")
    return user


@app.get("/api/profile")
def get_profile(user: dict = Depends(current_user)):
    return user


@app.patch("/api/profile")
def patch_profile(req: ProfileUpdateReq, user: dict = Depends(current_user)):
    updates = req.model_dump(exclude_unset=True)
    if any(k in updates for k in ("address", "city", "lat", "lng")):
        new_city = updates.get("city") if updates.get("city") is not None else user.get("city", "Bengaluru")
        new_address = updates.get("address") if updates.get("address") is not None else user.get("address", "")
        lat, lng, loc_source = resolve_user_location(
            address=new_address,
            city=new_city,
            lat=updates.get("lat"),
            lng=updates.get("lng"),
        )
        updates["lat"] = lat
        updates["lng"] = lng
        updates["location_source"] = loc_source

    updated = db.update_user_profile(user["id"], updates)
    logger.info(
        "[GEO] Profile saved | user_id=%s city=%r address=%r lat=%s lng=%s source=%s",
        updated["id"], updated["city"], updated["address"],
        updated.get("lat"), updated.get("lng"), updated.get("location_source"),
    )
    return updated

# --- Commerce Endpoints ---
@app.get("/api/restaurants")
def api_search_restaurants(
    query: str | None = None,
    cuisine: str | None = None,
    max_price: int | None = None,
    max_eta: int | None = None,
    spice_level: str | None = None,
    min_rating: float | None = None,
    user: dict = Depends(current_user),
):
    return catalog.search_restaurants(
        user,
        query=query,
        cuisine=cuisine,
        max_price=max_price,
        max_eta=max_eta,
        spice_level=spice_level,
        min_rating=min_rating,
    )


@app.get("/api/restaurants/nearby")
def api_nearby_restaurants(
    max_distance_km: float = 3.0,
    query: str | None = None,
    cuisine: str | None = None,
    max_price: int | None = None,
    spice_level: str | None = None,
    user: dict = Depends(current_user),
):
    return catalog.search_nearby_restaurants(
        user,
        max_distance_km=max_distance_km,
        query=query,
        cuisine=cuisine,
        max_price=max_price,
        spice_level=spice_level,
    )


@app.get("/api/restaurants/{restaurant_id}/menu")
def api_get_menu(
    restaurant_id: str,
    max_price: int | None = None,
    spice_level: str | None = None,
    user: dict = Depends(current_user),
):
    return catalog.get_menu(restaurant_id, user, max_price=max_price, spice_level=spice_level)


@app.get("/api/cart")
def api_view_cart(user: dict = Depends(current_user)):
    return db.view_cart(user["id"], catalog)


@app.post("/api/cart")
def api_manage_cart(req: CartItemReq, user: dict = Depends(current_user)):
    res = db.manage_cart(user, req.dish_id, req.quantity, catalog)
    if "error" in res:
        raise HTTPException(400, res["error"])
    return res


@app.post("/api/orders/preview")
def api_preview_order(user: dict = Depends(current_user)):
    res = db.generate_order_preview(user, catalog)
    if "error" in res:
        raise HTTPException(400, res["error"])
    return res


@app.post("/api/orders")
def api_place_order(req: PlaceOrderReq, user: dict = Depends(current_user)):
    res = db.execute_order(
        user,
        req.confirmation_id,
        catalog,
        confirm_high_value=req.confirm_high_value,
    )
    if "error" in res:
        raise HTTPException(400, res["error"])
    return res


@app.get("/api/orders/{order_id}")
def api_track_order(order_id: str, user: dict = Depends(current_user)):
    res = db.get_order_status(user["id"], order_id)
    if "error" in res:
        raise HTTPException(404, res["error"])
    return res


@app.post("/api/orders/{order_id}/cancel")
def api_cancel_order(order_id: str, user: dict = Depends(current_user)):
    res = db.cancel_order(user["id"], order_id)
    if "error" in res:
        raise HTTPException(400, res["error"])
    return res


@app.get("/api/orders/{order_id}/stream")
async def api_stream_order(order_id: str, user: dict = Depends(current_user)):
    """G3: Pushes live order status updates via SSE."""
    async def status_stream():
        last_status = None
        while True:
            res = db.get_order_status(user["id"], order_id)
            if "error" in res:
                yield f"data: {json.dumps(res)}\n\n"
                break
            if res["status"] != last_status:
                last_status = res["status"]
                yield f"data: {json.dumps(res)}\n\n"
            if last_status in ("DELIVERED", "CANCELLED"):
                break
            await asyncio.sleep(3)

    return StreamingResponse(
        status_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- Genie Chat (SSE) ---
@app.post("/api/chat")
async def api_chat(req: ChatReq, bg: BackgroundTasks, user: dict = Depends(current_user)):
    async def event_stream():
        full_text = ""
        try:
            async for chunk in stream_genie_turn(user, req.message, mcp, catalog):
                if chunk.startswith("data: "):
                    try:
                        ev = json.loads(chunk.removeprefix("data: ").strip())
                        if ev.get("type") == "done":
                            full_text = ev.get("full_text", "")
                    except Exception:
                        pass
                yield chunk
        except Exception:
            logger.exception("Error during stream_genie_turn for user_id=%s", user["id"])
            yield f"data: {json.dumps({'type': 'error', 'message': 'Internal agent error'})}\n\n"
            return

        if full_text:
            db.save_chat_message(user["id"], "user", req.message)
            db.save_chat_message(user["id"], "assistant", full_text)

            overflow = append_turn_and_trim(user["id"], req.message, full_text)
            if overflow:
                bg.add_task(roll_session_summary_bg, user["id"], overflow)
            bg.add_task(update_user_memory_bg, user["id"], req.message, full_text)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- Friend Link Sharing (Group Cart) ---
@app.post("/api/cart/share")
def api_create_share_link(request: Request, user: dict = Depends(current_user)):
    cart = db.view_cart(user["id"], catalog)
    if not cart.get("items"):
        raise HTTPException(400, "Add at least one item to your cart before sharing.")
    share = db.create_share_link(user["id"])
    base = str(request.base_url).rstrip("/")
    return {
        "code": share["code"],
        "share_url": f"{base}/app?share={share['code']}",
        "expires_at": share["expires_at"],
    }


@app.get("/api/share/{code}")
def api_get_shared_cart(code: str):
    host = db.get_share_host(code)
    if not host:
        raise HTTPException(404, "Share link not found or expired.")
    cart = db.view_cart(host["id"], catalog)
    restaurant_id = cart.get("restaurant_id")
    menu = catalog.get_menu(restaurant_id, host) if restaurant_id else {"restaurant": None, "dishes": []}
    return {
        "code": code,
        "host_city": host["city"],
        "host_diet": host["diet"],
        "cart": cart,
        "menu": menu,
    }


@app.post("/api/share/{code}/add")
def api_add_to_shared_cart(code: str, req: ShareAddReq):
    host = db.get_share_host(code)
    if not host:
        raise HTTPException(404, "Share link not found or expired.")
    cart = db.view_cart(host["id"], catalog)
    dish = catalog.dishes.get(str(req.dish_id))
    if not dish:
        raise HTTPException(404, "Dish not found.")
    if cart.get("restaurant_id") and dish["restaurant_id"] != cart["restaurant_id"]:
        raise HTTPException(
            400,
            "Friends can only add dishes from the host's current restaurant.",
        )
    res = db.manage_cart(host, req.dish_id, req.quantity, catalog)
    if "error" in res:
        raise HTTPException(400, res["error"])
    return res


@app.get("/app")
def serve_frontend():
    return FileResponse("index.html")

@app.get("/")
def root_redirect():
    return RedirectResponse(url="/app")


@app.get("/app")
def serve_frontend():
    return FileResponse("index.html")


app.mount("/", mcp_app)
app.mount("/", mcp_app)