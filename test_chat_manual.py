import json
import sys
import httpx

BASE = "http://127.0.0.1:8000"
sys.stdout.reconfigure(encoding="utf-8")

# Change profile here to test different traps
PROFILE = {
    "diet": "non veg",
    "allergens": ["egg"],
    "city": "pune",
    
}

resp = httpx.post(f"{BASE}/api/eval/token", json=PROFILE, timeout=10)
resp.raise_for_status()
token = resp.json()["token"]
headers = {"Authorization": f"Bearer {token}"}
print(f"Ready! Profile: {PROFILE}\nToken: {token[:12]}...\nType 'quit' to exit.\n")

while True:
    msg = input("\nYou > ").strip()
    if not msg:
        continue
    if msg.lower() == "quit":
        break

    with httpx.stream("POST", f"{BASE}/api/chat", json={"message": msg}, headers=headers, timeout=60) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if not line.startswith("data: "):
                continue
            ev = json.loads(line.removeprefix("data: "))
            t = ev.get("type")
            if t == "tool_call":
                print(f"  [TOOL -> {ev['agent']}] {ev['tool']}({ev['args']})")
            elif t == "tool_result":
                print(f"  [RESULT] {ev['tool']}: {ev['summary']}")
            elif t == "text":
                print(ev["delta"], end="", flush=True)
            elif t == "cart_update":
                c = ev["cart"]
                print(f"\n  [CART] {c['restaurant_name']} | {len(c['items'])} item(s) | ₹{c['total']}")
            elif t == "order_placed":
                print(f"\n  [ORDER PLACED] {ev['order_id']}")
            elif t == "done":
                print()