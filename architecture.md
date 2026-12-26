# Architecture
 
## Diagram
 
```mermaid
flowchart TB
    UI["Web app (index.html)"]
    EXT["External MCP client"]
 
    subgraph APP["FastAPI service (main.py)"]
        REST["REST API /api/*"]
        CHAT["/api/chat (SSE)"]
        MCP["MCP server /mcp"]
        ORCH["Orchestrator"]
        DISC["Discovery worker"]
        CART["Cart worker"]
        ORD["Orders worker"]
        CAT["Catalog: filters, safety, ETA"]
        DBL["database.py: cart, orders, memory"]
    end
 
    GEM["Gemini API"]
    DB[("SQLite twiggy.db")]
    FILES[("restaurants.csv, dishes.json")]
    GEO["Google Geocoding"]
    WX["Open-Meteo"]
 
    UI --> REST
    UI --> CHAT
    EXT -->|Bearer token| MCP
    CHAT --> ORCH
    ORCH --> DISC & CART & ORD
    DISC & CART & ORD -->|in-process MCP client| MCP
    ORCH & DISC & CART & ORD -.-> GEM
    MCP --> CAT & DBL
    REST --> CAT & DBL
    DBL --> DB
    CAT --> FILES
    REST -.-> GEO
    ORCH -.-> WX
```
 
REST and MCP call the same `Catalog` and `database` functions, so the diet, allergen and cart rules live in one place.
 
## A chat turn
 
1. The orchestrator returns structured JSON: reply directly, or route to one worker.
2. The worker sees only its own tools:
 
| Worker | Tools |
|---|---|
| Discovery | `search_restaurants`, `get_menu` |
| Cart | `add_to_cart`, `view_cart`, `preview_order`, `place_order` |
| Orders | `track_order`, `cancel_order` |
 
3. The worker streams its answer to the user, or hands results back for another hop.
4. After the reply, background tasks update the conversation summary and preference memory.
 
SSE event types: `text`, `tool_call`, `tool_result`, `cart_update`, `order_placed`, `done`, `error`.
 
### Guardrails
 
| Guardrail | Where |
|---|---|
| Diet, allergen and closed-restaurant blocks | `catalog.py` |
| Confirmation expires in 5 minutes, single use, tied to a cart hash | `database.py` |
| `confirm_high_value` flag required above ₹2,000 | `database.py` |
| No placing an order in the same turn as its preview | `agent/runner.py` |
| Only dish IDs seen in this turn's search, or already in the cart, can be added | `agent/runner.py` |
| Tool budgets, duplicate-call block, stall detection, hop limit | `agent/runner.py` |
| Injection patterns stripped from restaurant descriptions and dish names | `catalog.py` |
 
## Data model
 
The catalog is read from files into memory at startup. Everything that changes is in SQLite.
 
```mermaid
erDiagram
    RESTAURANT ||--o{ DISH : serves
    USER ||--o| CART : has
    USER ||--o{ CONFIRMATION : requests
    USER ||--o{ ORDER : places
    USER ||--o{ CHAT_MESSAGE : sends
    USER ||--o| CHAT_SESSION : has
    USER ||--o| USER_MEMORY : has
    USER ||--o{ SHARED_CART : hosts
```
 
| Entity (table) | Fields |
|---|---|
| Restaurant (in memory) | id, name, city, cuisine, description, lat, lng, rating, open_hours, is_open, price_band |
| Dish (in memory) | id, restaurant_id, name, veg_type, jain_friendly, spice_level, allergens, price, prep_minutes, rating |
| `users` | id, email, password_hash, token, city, address, diet, allergens_json, budget, lat, lng, location_source |
| `carts` | user_id, restaurant_id, items_json, updated_at |
| `confirmations` | id, user_id, cart_hash, total, requires_high_value_confirm, expires_at, used |
| `orders` | id, user_id, restaurant_id, items_json, total, status, created_at |
| `chat_messages` | id, user_id, role, content, created_at |
| `chat_sessions` | user_id, summary, recent_json (last 10 messages), updated_at |
| `user_memory` | user_id, summary, updated_at |
| `shared_carts` | code, host_user_id, created_at, expires_at (1 hour) |
 
Relationships are by convention; the schema declares no foreign keys.
 
- ETA = `prep_minutes` + max(5, distance in km × 3).
- Order status advances one step every 15 s, computed from `created_at`: PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED. Only CANCELLED is written back.
 
## Trade-offs
 
| Choice | Gain | Cost | Next step |
|---|---|---|---|
| SQLite in the container | No setup | Data is lost with the instance; instances don't share it | Postgres (Cloud SQL) |
| Catalog in memory | Fast, simple filtering | Changes need a restart; linear scans | Database with indexes |
| Orchestrator plus workers | Narrow tools and prompts per step | Extra model calls and latency per hop | Skip routing for plain confirmations |
| Agent uses the MCP server | Same tool contract as external clients | Protocol overhead in one process | Keep |
| Safety checks in code | Prompts can't override them | Covers only saved profile and server rules | Add per-request allergen exclusions |
| One restaurant per cart | Simple pricing and ETA | Adding from another restaurant silently clears the cart | Ask before clearing |
| Simulated order status | Demoable without a delivery system | Not real tracking | Event-driven status updates |
 
## Known gaps
 
- **Human approval over MCP:** the server accepts `place_order` immediately after `preview_order`. Fixing it needs an approval step outside the model's control.
- **Concurrent orders:** `execute_order` checks `used` and marks it in separate steps, so two simultaneous requests could both succeed. A conditional update in one transaction would close this.
- **Blocking calls:** Gemini requests are synchronous inside async code, so one slow turn can stall other requests. Streamed worker text is also buffered until the round ends.
- **Auth:** unsalted SHA-256, permanent tokens, open CORS and an open eval-token endpoint.
- **Shared carts:** anyone with the link can add items and see the host's city and diet.
- **Cleanup:** the `/app` route and MCP mount are declared twice; the LangChain and LangGraph requirements are unused; `google-genai` is not listed directly, and versions are unpinned.
 