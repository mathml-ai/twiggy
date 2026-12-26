# Twiggy Genie
 
Food ordering with three entry points over one commerce layer: a REST API, a remote MCP server with per-user auth, and **Genie**, a chat agent built on Gemini.
 
- Deployed app: https://twiggy-genie-943143498562.asia-south1.run.app/app
- Data: 120 restaurants and 3,000 dishes across Bengaluru, Mumbai, Delhi, Hyderabad, Chennai and Pune (`twiggy_genie_v1/`)
- Design notes: [ARCHITECTURE.md](ARCHITECTURE.md)
 
## Setup
 
Needs Python 3.11+ and a [Gemini API key](https://aistudio.google.com/apikey).
 
```bash
git clone https://github.com/mathml-ai/twiggy
cd twiggy
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # then add your key
uvicorn main:app --reload --port 8000 --env-file .env
```
 
Open http://127.0.0.1:8000/app.
 
`--env-file .env` is required. The Gemini clients are created at import time, before the app loads `.env`, so startup fails with `No API key was provided` without it.
 
### Docker
 
```bash
docker build -f dockerfile -t twiggy .
docker run -p 8080:8080 --env-file .env twiggy
```
 
## .env.example
 
Create this file in the repo root (it is not in the repo yet). Write values without quotes, so Docker reads them correctly.
 
```bash
# Required
GEMINI_API_KEY=your-gemini-api-key
 
# Optional: set this so every agent uses the same model.
# If unset, the workers default to gemini-3.5-flash-lite and the
# orchestrator and memory jobs default to gemini-2.5-flash.

 
# Optional: geocodes street addresses. Without it, the city centre is used.
GOOGLE_MAPS_API_KEY=
 
# Optional tuning
TWIGGY_SAFETY_MAX_HOPS=12
TWIGGY_LOG_MAX_LEN=1500
```
 
## Test logins
 
No accounts are seeded. With the server running, create these demo users once:
 
```bash
BASE=http://127.0.0.1:8000
signup() { curl -s -X POST $BASE/api/auth/signup -H 'Content-Type: application/json' -d "$1"; echo; }
 
signup '{"email":"veg@twiggy.test","password":"demo1234","city":"Bengaluru","diet":"veg","allergens":["peanut"]}'
signup '{"email":"jain@twiggy.test","password":"demo1234","city":"Mumbai","diet":"jain"}'
signup '{"email":"nonveg@twiggy.test","password":"demo1234","city":"Pune","diet":"nonveg","allergens":["egg"],"budget":800}'
```
 
| Email | Password | Profile |
|---|---|---|
| veg@twiggy.test | demo1234 | Bengaluru, veg, peanut allergy |
| jain@twiggy.test | demo1234 | Mumbai, Jain |
| nonveg@twiggy.test | demo1234 | Pune, non-veg, egg allergy, ₹800 budget |
 
For the deployed app, run the same commands with `BASE` set to its host. The database is a local SQLite file, so accounts there can disappear when the service restarts or scales.
 
Automated tests can get a throwaway token from `POST /api/eval/token` with `{"diet","allergens","city","budget"}`.
 
## Using the MCP server
 
- Endpoint: `/mcp` (Streamable HTTP)
- Auth: `Authorization: Bearer <token>`, where the token comes from signup or login
- Tools: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`
 
## Tests and evals
 
```bash
python be_test.py                                   # catalog filter checks, no server needed
python evals.py --base-url http://127.0.0.1:8000    # 40 intents, server must be running
python evals.py --judge                             # adds a Gemini judge
python test_chat_manual.py                          # terminal chat
```
 
## Feature status
 
**Verified** means run locally against the current code with a dummy Gemini key. **In code** means implemented but not run for this document.
 
| Feature | Status |
|---|---|
| Signup, login | Verified |
| Restaurant search and nearby search | Verified |
| Cart, preview, place order, reused confirmation rejected | Verified |
| Order status and cancellation | Verified |
| Shared cart link (guest views and adds) | Verified |
| MCP: auth rejection, tool listing, cart, preview, place | Verified |
| Catalog checks (`be_test.py`) | Verified, 0 failures |
| Diet, allergen and closed-restaurant blocking | In code |
| Extra confirmation above ₹2,000 | In code |
| Live order updates over SSE | In code |
| Genie chat (orchestrator and three workers) | In code (needs a real key) |
| Conversation summary and preference memory | In code (needs a real key) |
| Address geocoding | In code (needs a Maps key) |
| Web UI (chat, browse, cart, checkout, profile) | Page loads; interactions not tested |
| Real payments and delivery | Not built; order status is simulated |
 
### Saved eval results
 
These are the files committed in the repo. They were not re-run.
 
| File | Passed | Avg latency | p95 latency |
|---|---|---|---|
| `eval_results_full.json` | 39/40 (97.5%) | 3.54 s | 5.57 s |
| `eval_results_.json` | 35/40 (87.5%) | 6.00 s | 10.05 s |
 
A check can pass when no dish was added to the cart, so read the pass rate alongside the per-intent details.
 
### Known limitations
 
- MCP clients can call `preview_order` and `place_order` back to back. The wait-for-the-user rule is enforced only in the Genie agent.
- An allergen mentioned in chat but absent from the profile is not filtered in code.
- Passwords are unsalted SHA-256, and tokens never expire.
- `/api/eval/token` is open to anyone.
 
## AI usage log
 
| Area | AI tool | What it did | How it was checked |
|---|---|---|---|
| Product runtime | Google Gemini | Routing, worker agents, memory summaries, optional eval judge | `evals.py` |
| README.md, ARCHITECTURE.md | Claude | Drafted from the source code | Local API and MCP run; author review pending |
| Application code |Gemini | 
| Agent prompts (`prompts/`) | Gemini
| Tests and evals |Gemini
 