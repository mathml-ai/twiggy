from contextvars import ContextVar
from fastmcp import FastMCP
import database as db
from catalog import Catalog
from typing import Literal
# Holds the authenticated user for the current /mcp HTTP request
current_mcp_user: ContextVar[dict | None] = ContextVar("current_mcp_user", default=None)

spice_level: Literal["not_spicy", "mildly_spicy", "spicy"] | None = None
def _require_user() -> dict:
    user = current_mcp_user.get()
    if not user:
        raise ValueError("Unauthorized: valid Bearer token required.")
    return user


def create_mcp_server(catalog: Catalog) -> FastMCP:
    mcp = FastMCP("Twiggy")

    @mcp.tool()
    def search_restaurants(
        query: str | None = None,
        cuisine: str | None = None,
        max_price: int | None = None,
        max_eta: int | None = None,
        spice_level: str | None = None,
        min_rating: float | None = None,
        max_distance_km: float | None = None,
    ) -> list[dict]:
        """Search open restaurants and safe dishes in the user's city.
        Automatically enforces the user's diet and allergen restrictions.
        Pass max_distance_km=2.0 when the user asks for food 'near me' or nearby.
        """
        user = _require_user()
        return catalog.search_restaurants(
            user=user,
            query=query,
            cuisine=cuisine,
            max_price=max_price,
            max_eta=max_eta,
            spice_level=spice_level,
            min_rating=min_rating,
            max_distance_km=max_distance_km,
            only_open=True,
        )

    @mcp.tool()
    def get_menu(
        restaurant_id: str,
        max_price: int | None = None,
        spice_level: str | None = None,
    ) -> dict:
        """Get a restaurant's menu filtered for the user's diet and allergens."""
        user = _require_user()
        return catalog.get_menu(
            restaurant_id=restaurant_id,
            user=user,
            max_price=max_price,
            spice_level=spice_level,
        )

    @mcp.tool()
    def add_to_cart(dish_id: str, quantity: int = 1) -> dict:
        """Add, update, or remove (quantity=0) a dish in the user's cart.
        Hard-blocks allergens, diet violations, and closed restaurants in code.
        """
        user = _require_user()
        return db.manage_cart(user=user, dish_id=dish_id, quantity=quantity, catalog=catalog)

    @mcp.tool()
    def view_cart() -> dict:
        """View the user's current cart items and total price."""
        user = _require_user()
        return db.view_cart(user_id=user["id"], catalog=catalog)

    @mcp.tool()
    def preview_order() -> dict:
        """Preview the current cart and generate a short-lived confirmation_id.
        Must be called before place_order. Always show the preview to the user
        and wait for explicit confirmation before placing the order.
        """
        user = _require_user()
        return db.generate_order_preview(user=user, catalog=catalog)

    @mcp.tool()
    def place_order(confirmation_id: str, confirm_high_value: bool = False) -> dict:
        """Place the order using the confirmation_id from preview_order.
        Never call this without explicit user approval. If total > ₹2000,
        ask the user to confirm again and pass confirm_high_value=True.
        """
        user = _require_user()
        return db.execute_order(
            user=user,
            confirmation_id=confirmation_id,
            catalog=catalog,
            confirm_high_value=confirm_high_value,
        )

    @mcp.tool()
    def track_order(order_id: str) -> dict:
        """Get the live status of an order (PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED)."""
        user = _require_user()
        return db.get_order_status(user_id=user["id"], order_id=order_id)

    @mcp.tool()
    def cancel_order(order_id: str) -> dict:
        """Cancel an order if it is not yet OUT_FOR_DELIVERY or DELIVERED."""
        user = _require_user()
        return db.cancel_order(user_id=user["id"], order_id=order_id)

    return mcp