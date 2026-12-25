from dataclasses import dataclass, field
import json
import logging
import os
from typing import Any, AsyncGenerator, Literal

from dotenv import load_dotenv
from fastmcp import Client as MCPClient
from fastmcp import FastMCP
from google import genai
from google.genai import types

import database as db
from agent.memory import format_conversation_context
from agent.orchestrator import run_orchestrator
from agent.prompt_loader import load_prompt
from catalog import Catalog
from mcp_server import current_mcp_user

logger = logging.getLogger("twiggy.agent")
load_dotenv()

client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

MAX_HOPS = 4
MAX_TOOL_ROUNDS = 5

AGENT_TOOLS: dict[str, set[str]] = {
    "discovery": {"search_restaurants", "get_menu"},
    "cart": {"add_to_cart", "view_cart", "preview_order", "place_order"},
    "orders": {"track_order", "cancel_order"},
}


@dataclass
class TurnState:
    verified_dish_ids: set[str] = field(default_factory=set)
    created_conf_ids: set[str] = field(default_factory=set)
    hop_count: int = 0
    last_worker: str | None = None
    last_status: Literal["ok", "empty", "blocked", "error", "rejected"] | None = None
    last_summary: str = ""
    last_payload: Any = None
    history_trace: list[str] = field(default_factory=list)

    def to_orchestrator_context(self) -> dict[str, Any]:
        return {
            "hop_count": self.hop_count,
            "max_hops": MAX_HOPS,
            "last_worker": self.last_worker,
            "last_status": self.last_status,
            "last_summary": self.last_summary,
            "last_payload": self.last_payload,
            "verified_dish_count": len(self.verified_dish_ids),
            "created_confirmation_this_turn": bool(self.created_conf_ids),
            "steps_so_far": self.history_trace,
        }


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _clean_prop(prop: dict) -> dict[str, Any]:
    if not isinstance(prop, dict):
        return {"type": "STRING"}
    if "anyOf" in prop:
        non_null = [b for b in prop["anyOf"] if isinstance(b, dict) and b.get("type") != "null"]
        base = dict(non_null[0]) if non_null else {"type": "string"}
        cleaned = _clean_prop(base)
        if len(non_null) < len(prop["anyOf"]):
            cleaned["nullable"] = True
        if "description" in prop:
            cleaned["description"] = prop["description"]
        return cleaned
    t = str(prop.get("type", "string")).upper()
    out: dict[str, Any] = {"type": t}
    if "description" in prop:
        out["description"] = prop["description"]
    if "enum" in prop:
        out["enum"] = prop["enum"]
    if t == "ARRAY" and isinstance(prop.get("items"), dict):
        out["items"] = _clean_prop(prop["items"])
    if t == "OBJECT" and isinstance(prop.get("properties"), dict):
        out["properties"] = {k: _clean_prop(v) for k, v in prop["properties"].items()}
    return out


def _mcp_to_gemini_decls(mcp_tools: list, allowed: set[str]) -> list[types.FunctionDeclaration]:
    decls = []
    for t in mcp_tools:
        if t.name not in allowed:
            continue
        schema = t.input_schema or {"type": "object", "properties": {}}
        raw_props = schema.get("properties") or {}
        clean_params = {
            "type": "OBJECT",
            "properties": {k: _clean_prop(v) for k, v in raw_props.items()},
            "required": schema.get("required") or [],
        }
        decls.append(
            types.FunctionDeclaration(
                name=t.name,
                description=t.description or "",
                parameters=clean_params,
            )
        )
    return decls


def _extract_visible_text(parts: list) -> str:
    texts = []
    for p in parts or []:
        if getattr(p, "thought", False):
            continue
        txt = getattr(p, "text", None)
        if txt:
            texts.append(txt)
    return "".join(texts)


def _parse_mcp_result(mcp_res: Any) -> Any:
    blocks = getattr(mcp_res, "content", None) or []
    if not blocks:
        return {}
    if len(blocks) > 1:
        items = []
        for b in blocks:
            raw = getattr(b, "text", "")
            try:
                items.append(json.loads(raw))
            except Exception:
                items.append(raw)
        return items
    raw_text = getattr(blocks[0], "text", "")
    try:
        return json.loads(raw_text)
    except Exception:
        return {"result": raw_text}


def _extract_dish_ids(tool_name: str, parsed: Any) -> set[str]:
    found: set[str] = set()
    if tool_name == "search_restaurants" and isinstance(parsed, list):
        for r in parsed:
            for d in r.get("matching_dishes") or []:
                if d.get("id") is not None:
                    found.add(str(d["id"]))
    elif tool_name == "get_menu" and isinstance(parsed, dict):
        for d in parsed.get("dishes") or []:
            if d.get("id") is not None:
                found.add(str(d["id"]))
    return found


def _compact_payload(tool_name: str, parsed: Any) -> Any:
    if isinstance(parsed, dict) and "error" in parsed:
        return {"error": parsed["error"]}
    if tool_name == "search_restaurants" and isinstance(parsed, list):
        return [
            {
                "restaurant_id": r.get("id"),
                "name": r.get("name"),
                "rating": r.get("rating"),
                "min_eta_minutes": r.get("min_eta_minutes"),
                "dishes": [
                    {
                        "dish_id": d.get("id"),
                        "name": d.get("name"),
                        "price": d.get("price"),
                        "spice_level": d.get("spice_level"),
                        "spice_label": d.get("spice_label"),
                        "eta_minutes": d.get("eta_minutes"),
                    }
                    for d in (r.get("matching_dishes") or [])[:4]
                ],
            }
            for r in parsed[:6]
        ]
    if tool_name == "get_menu" and isinstance(parsed, dict):
        rest = parsed.get("restaurant") or {}
        return {
            "restaurant_id": rest.get("id"),
            "name": rest.get("name"),
            "is_open": rest.get("is_open"),
            "dishes": [
                {
                    "dish_id": d.get("id"),
                    "name": d.get("name"),
                    "price": d.get("price"),
                    "spice_level": d.get("spice_level"),
                    "spice_label": d.get("spice_label"),
                    "eta_minutes": d.get("eta_minutes"),
                }
                for d in (parsed.get("dishes") or [])[:12]
            ],
        }
    return parsed


def _tool_summary(tool_name: str, parsed: Any) -> str:
    if isinstance(parsed, dict) and "error" in parsed:
        return f"Error: {parsed['error']}"
    if tool_name == "search_restaurants":
        count = len(parsed) if isinstance(parsed, list) else 0
        return f"Found {count} restaurant(s)"
    if tool_name == "get_menu" and isinstance(parsed, dict):
        return f"Loaded {len(parsed.get('dishes') or [])} safe dish(es)"
    if tool_name == "add_to_cart" and isinstance(parsed, dict):
        return f"Cart: {len(parsed.get('items') or [])} item(s), ₹{parsed.get('total', 0)}"
    if tool_name == "preview_order" and isinstance(parsed, dict):
        return f"Preview ready: ₹{parsed.get('total', 0)}"
    if tool_name == "place_order" and isinstance(parsed, dict):
        return f"Order placed: {parsed.get('order_id', '')}"
    return "OK"


async def stream_genie_turn(
    user: dict,
    user_query: str,
    mcp: FastMCP,
    catalog: Catalog,
) -> AsyncGenerator[str, None]:
    turn = TurnState()
    token_ctx = current_mcp_user.set(user)

    try:
        async with MCPClient(mcp) as mcp_client:
            all_mcp_tools = await mcp_client.list_tools()

            while turn.hop_count < MAX_HOPS:
                cart = db.view_cart(user["id"], catalog)
                decision = run_orchestrator(
                    user_query=user_query,
                    user=user,
                    cart=cart,
                    turn_context=turn.to_orchestrator_context(),
                )
                turn.hop_count += 1

                logger.info(
                    "hop=%d action=%s target=%s to_stream=%s instruction=%r",
                    turn.hop_count,
                    decision.action,
                    decision.target,
                    decision.to_stream,
                    decision.instruction,
                )

                # --- Direct orchestrator response ---
                if decision.action == "respond" or not decision.target:
                    msg = (decision.message or "").strip() or (
                        "Could you share a bit more detail on what you'd like to order?"
                    )
                    yield _sse({"type": "text", "delta": msg})
                    yield _sse({"type": "done", "full_text": msg})
                    return

                target = decision.target

                # --- GUARD 2: Pre-cart dispatch check ---
                if target == "cart" and not cart.get("items") and not turn.verified_dish_ids:
                    reason = (
                        "Dispatch blocked: cart is empty and no verified dish_id has been "
                        "returned by discovery yet. Route to 'discovery' first or ask the user what dish they want."
                    )
                    logger.warning("GUARD 2 triggered: %s", reason)
                    turn.last_worker = "cart"
                    turn.last_status = "rejected"
                    turn.last_summary = reason
                    turn.last_payload = None
                    turn.history_trace.append("cart:rejected(no_verified_dish_or_cart)")
                    continue

                # --- Run silent/gated worker ---
                effective_stream = bool(decision.to_stream)
                allowed = AGENT_TOOLS.get(target, set())
                decls = _mcp_to_gemini_decls(all_mcp_tools, allowed)
                sys_prompt = load_prompt(target, user=user, cart=cart)

                context_prefix = format_conversation_context(user["id"])
                if target == "cart":
                    active_conf = db.get_active_confirmation(user["id"])
                    if active_conf:
                        context_prefix += (
                            f"Active pending confirmation from previous turn (internal, do NOT show ID to user): "
                            f"{json.dumps(active_conf)}\n\n"
                        )
                if turn.last_payload is not None or turn.last_summary:
                    context_prefix += (
                        "Verified facts from previous step (internal):\n"
                        f"Status: {turn.last_status} | Note: {turn.last_summary}\n"
                        f"Data: {json.dumps(turn.last_payload, ensure_ascii=False)}\n\n"
                    )

                contents: list[types.Content] = [
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(
                                text=f"{context_prefix}Task: {decision.instruction}\nUser said: {user_query}"
                            )
                        ],
                    )
                ]

                ran_search_tool = False
                found_any_items = False
                stop_tools = False
                preview_ready = False
                order_completed = False
                worker_aborted = False
                last_worker_payloads: list[dict[str, Any]] = []
                good_search_payloads: list[dict[str, Any]] = []
                last_worker_text = ""

                for round_idx in range(MAX_TOOL_ROUNDS):
                    active_tools = (
                        None
                        if (stop_tools or not decls)
                        else [types.Tool(function_declarations=decls)]
                    )
                    config = types.GenerateContentConfig(
                        system_instruction=sys_prompt,
                        temperature=0.2,
                        tools=active_tools,
                        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                    )

                    # GUARD 3: Buffer text during a round until we confirm no function_calls
                    buffered_deltas: list[str] = []
                    fn_calls: list[Any] = []
                    model_parts: list[Any] = []

                    if effective_stream:
                        stream = client.models.generate_content_stream(
                            model=MODEL_NAME, contents=contents, config=config
                        )
                        for chunk in stream:
                            if chunk.function_calls:
                                fn_calls.extend(chunk.function_calls)
                            if chunk.candidates and chunk.candidates[0].content:
                                c_parts = chunk.candidates[0].content.parts or []
                                model_parts.extend(c_parts)
                                delta = _extract_visible_text(c_parts)
                                if delta:
                                    buffered_deltas.append(delta)
                    else:
                        res = client.models.generate_content(
                            model=MODEL_NAME, contents=contents, config=config
                        )
                        fn_calls = list(res.function_calls or [])
                        model_parts = (
                            list(res.candidates[0].content.parts or [])
                            if res.candidates and res.candidates[0].content
                            else []
                        )
                        txt = _extract_visible_text(model_parts)
                        if txt:
                            buffered_deltas.append(txt)

                    round_text = "".join(buffered_deltas)

                    # --- No tool calls in this round: worker is ready to finish ---
                    if not fn_calls:
                        # GUARD 1 (empty search override)
                        if target == "discovery" and ran_search_tool and not found_any_items:
                            logger.info("GUARD 1 triggered: discovery returned empty; overriding to_stream=False")
                            effective_stream = False
                            turn.last_worker = target
                            turn.last_status = "empty"
                            turn.last_summary = "No open restaurants or safe dishes matched those filters."
                            turn.last_payload = last_worker_payloads or []
                            turn.history_trace.append("discovery:empty")
                            break

                        last_worker_text = round_text
                        if effective_stream and round_text.strip():
                            for delta in buffered_deltas:
                                yield _sse({"type": "text", "delta": delta})
                            yield _sse({"type": "done", "full_text": round_text})
                            return

                        # Silent worker finished cleanly -> return facts to orchestrator
                        turn.last_worker = target
                        turn.last_status = "ok"
                        turn.last_summary = round_text[:400]
                        turn.last_payload = (
                            good_search_payloads
                            if (target == "discovery" and good_search_payloads)
                            else (last_worker_payloads or None)
                        )
                        turn.history_trace.append(f"{target}:ok")
                        break

                    # --- Function calls present: discard any filler text from this round (GUARD 3) ---
                    if buffered_deltas:
                        logger.info("GUARD 3 suppressed mid-tool text from %s: %r", target, round_text[:120])

                    contents.append(types.Content(role="model", parts=model_parts))
                    tool_response_parts: list[types.Part] = []
                    round_error_msg: str | None = None
                    round_error_status: Literal["blocked", "error"] = "error"

                    for fc in fn_calls:
                        args = dict(fc.args or {})
                        yield _sse({"type": "tool_call", "agent": target, "tool": fc.name, "args": args})

                        # Pre-place_order same-turn guard
                        if fc.name == "place_order":
                            cid = str(args.get("confirmation_id", ""))
                            if cid and cid in turn.created_conf_ids:
                                logger.info("Same-turn place_order blocked; forcing preview response with tools=None")
                                parsed: Any = {
                                    "status": "awaiting_user_confirmation",
                                    "note": (
                                        "Order preview is already ready. Do NOT call place_order in the same turn. "
                                        "Present the order preview clearly to the user and ask for explicit 'yes' confirmation."
                                    ),
                                }
                                stop_tools = True
                                preview_ready = True
                                yield _sse({"type": "tool_result", "tool": fc.name, "summary": "Awaiting user confirmation"})
                                fr_kwargs: dict[str, Any] = {"name": fc.name, "response": {"result": parsed}}
                                if getattr(fc, "id", None):
                                    fr_kwargs["id"] = fc.id
                                tool_response_parts.append(types.Part.from_function_response(**fr_kwargs))
                                continue

                        # Execute actual MCP tool
                        mcp_res = await mcp_client.call_tool(fc.name, args)
                        parsed = _parse_mcp_result(mcp_res)
                        summary = _tool_summary(fc.name, parsed)
                        yield _sse({"type": "tool_result", "tool": fc.name, "summary": summary})

                        is_err = isinstance(parsed, dict) and "error" in parsed
                        compact = _compact_payload(fc.name, parsed)
                        last_worker_payloads.append({"tool": fc.name, "result": compact})

                        # Track verified dish IDs from discovery (keep only non-empty hits)
                        if fc.name in ("search_restaurants", "get_menu"):
                            ran_search_tool = True
                            found_ids = _extract_dish_ids(fc.name, parsed)
                            if found_ids:
                                found_any_items = True
                                turn.verified_dish_ids |= found_ids
                                good_search_payloads.append({"tool": fc.name, "result": compact})

                        # Track confirmation IDs & stop cart tools once preview succeeds
                        if fc.name == "preview_order" and not is_err and isinstance(parsed, dict):
                            if parsed.get("confirmation_id"):
                                turn.created_conf_ids.add(str(parsed["confirmation_id"]))
                            preview_ready = True
                            stop_tools = True

                        # Stop cart tools once order is placed cleanly
                        if fc.name == "place_order" and not is_err and isinstance(parsed, dict):
                            order_completed = True
                            stop_tools = True

                        # Push live UI events for cart/order updates
                        if fc.name in ("add_to_cart", "place_order") and not is_err:
                            yield _sse({"type": "cart_update", "cart": db.view_cart(user["id"], catalog)})
                        if fc.name == "place_order" and isinstance(parsed, dict) and "order_id" in parsed:
                            yield _sse({"type": "order_placed", "order_id": parsed["order_id"]})

                        if is_err:
                            err = str(parsed["error"])
                            round_error_msg = err
                            round_error_status = (
                                "blocked"
                                if any(k in err.lower() for k in ("blocked", "allergen", "jain", "veg", "closed", "exceeds"))
                                else "error"
                            )

                        fr_kwargs = {"name": fc.name, "response": {"result": parsed}}
                        if getattr(fc, "id", None):
                            fr_kwargs["id"] = fc.id
                        tool_response_parts.append(types.Part.from_function_response(**fr_kwargs))

                    contents.append(types.Content(role="user", parts=tool_response_parts))

                    # GUARD 1 (error/block override)
                    if round_error_msg:
                        logger.info(
                            "GUARD 1 triggered: %s hit %s (%s); overriding to_stream=False",
                            target,
                            round_error_status,
                            round_error_msg,
                        )
                        worker_aborted = True
                        turn.last_worker = target
                        turn.last_status = round_error_status
                        turn.last_summary = round_error_msg
                        turn.last_payload = last_worker_payloads
                        turn.history_trace.append(f"{target}:{round_error_status}")
                        break

                    # --- STEP 2: Discovery stop / short-circuit once valid results are found ---
                    if target == "discovery" and found_any_items:
                        if not effective_stream:
                            logger.info(
                                "Discovery short-circuit: %d verified dish(es) found; handing off to orchestrator",
                                len(turn.verified_dish_ids),
                            )
                            turn.last_worker = target
                            turn.last_status = "ok"
                            turn.last_summary = f"Found {len(turn.verified_dish_ids)} verified dish(es)."
                            turn.last_payload = good_search_payloads
                            turn.history_trace.append("discovery:ok(short_circuit)")
                            break
                        else:
                            # Streaming browse/recommendation: disable tools on next round so it answers now
                            stop_tools = True

                    # --- STEP 2: Cart stop flag once preview or order placement succeeds ---
                    if target == "cart" and (preview_ready or order_completed):
                        stop_tools = True

                else:
                    # Exhausted MAX_TOOL_ROUNDS without producing final text
                    if not worker_aborted:
                        turn.last_worker = target
                        turn.last_status = "error"
                        turn.last_summary = f"{target} reached max tool rounds without completing."
                        turn.last_payload = last_worker_payloads
                        turn.history_trace.append(f"{target}:max_rounds")

            # --- MAX_HOPS reached: safe final fallback (never leak internal guard strings) ---
            fallback = (
                turn.last_summary
                if turn.last_summary
                and turn.last_status in ("empty", "blocked")
                and not turn.last_summary.startswith("Blocked: this confirmation_id")
                else "I hit a snag completing that request. Could you clarify which restaurant or dish you'd like?"
            )
            yield _sse({"type": "text", "delta": fallback})
            yield _sse({"type": "done", "full_text": fallback})
    finally:
        current_mcp_user.reset(token_ctx)