from dataclasses import dataclass, field
import json
import logging
import os
import time
import uuid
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

# High emergency ceiling only — real stopping is driven by progress detection & tool budgets
SAFETY_MAX_HOPS = int(os.getenv("TWIGGY_SAFETY_MAX_HOPS", "12"))
MAX_STALL_HOPS = 2
MAX_TOOL_ROUNDS = 5
LOG_MAX_LEN = int(os.getenv("TWIGGY_LOG_MAX_LEN", "1500"))

AGENT_TOOLS: dict[str, set[str]] = {
    "discovery": {"search_restaurants", "get_menu"},
    "cart": {"add_to_cart", "view_cart", "preview_order", "place_order"},
    "orders": {"track_order", "cancel_order"},
}

# Per-turn call budgets for noisy tools
TOOL_BUDGETS: dict[str, int] = {
    "search_restaurants": 2,
    "get_menu": 2,
    "view_cart": 1,
}


@dataclass
class TurnState:
    verified_dish_ids: set[str] = field(default_factory=set)
    created_conf_ids: set[str] = field(default_factory=set)
    seen_calls: set[tuple[str, str]] = field(default_factory=set)
    tool_call_counts: dict[str, int] = field(default_factory=dict)
    previewed_cart_hashes: set[str] = field(default_factory=set)
    hop_count: int = 0
    stalled_hops: int = 0
    last_fingerprint: tuple | None = None
    last_worker: str | None = None
    last_status: Literal["ok", "empty", "blocked", "error", "rejected"] | None = None
    last_summary: str = ""
    last_payload: Any = None
    history_trace: list[str] = field(default_factory=list)

    def to_orchestrator_context(self) -> dict[str, Any]:
        return {
            "hop_count": self.hop_count,
            "stalled_hops": self.stalled_hops,
            "last_worker": self.last_worker,
            "last_status": self.last_status,
            "last_summary": self.last_summary,
            "last_payload": self.last_payload,
            "verified_dish_count": len(self.verified_dish_ids),
            "created_confirmation_this_turn": bool(self.created_conf_ids),
            "tool_call_counts": dict(self.tool_call_counts),
            "steps_so_far": self.history_trace,
        }


def _fmt_log(value: Any, max_len: int = LOG_MAX_LEN) -> str:
    try:
        rendered = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        rendered = repr(value)
    if len(rendered) > max_len:
        return f"{rendered[:max_len]}... [truncated {len(rendered) - max_len} chars]"
    return rendered


def _cart_hash(cart: dict) -> str:
    items = sorted(
        (str(i.get("dish_id")), int(i.get("quantity", 0)))
        for i in (cart.get("items") or [])
    )
    return json.dumps({"r": cart.get("restaurant_id"), "items": items}, sort_keys=True)


def _state_fingerprint(cart: dict, turn: TurnState) -> tuple:
    return (
        _cart_hash(cart),
        len(turn.verified_dish_ids),
        len(turn.created_conf_ids),
    )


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
                    for d in (r.get("matching_dishes") or [])[:6]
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
                for d in (parsed.get("dishes") or [])[:15]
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


def _annotate_tool_result(tool_name: str, parsed: Any, is_err: bool) -> dict[str, Any]:
    """Wrap raw MCP results with explicit status/next_action hints to prevent redundant re-calls."""
    if is_err:
        return {"status": "ERROR", "result": parsed}
    if tool_name == "add_to_cart":
        return {
            "status": "SUCCESS",
            "result": parsed,
            "next_action": (
                "Item added. Do NOT re-add this dish or call view_cart (cart is already returned above). "
                "Add any remaining requested items, or call preview_order once if all items are in the cart."
            ),
        }
    if tool_name == "preview_order":
        return {
            "status": "AWAITING_USER_CONFIRMATION",
            "result": parsed,
            "next_action": (
                "STOP calling tools. Present the order summary (restaurant, items, quantities, total) "
                "to the user and ask for explicit 'yes' confirmation."
            ),
        }
    if tool_name == "place_order":
        return {
            "status": "ORDER_PLACED",
            "result": parsed,
            "next_action": "STOP calling tools. Confirm the order placement and share the order_id with the user.",
        }
    return {"status": "OK", "result": parsed}


async def stream_genie_turn(
    user: dict,
    user_query: str,
    mcp: FastMCP,
    catalog: Catalog,
) -> AsyncGenerator[str, None]:
    turn_id = uuid.uuid4().hex[:8]
    turn_start = time.perf_counter()
    turn = TurnState()
    token_ctx = current_mcp_user.set(user)

    logger.info(
        "[%s] TURN START | user_id=%s | query=%r",
        turn_id,
        user.get("id"),
        user_query,
    )

    try:
        async with MCPClient(mcp) as mcp_client:
            all_mcp_tools = await mcp_client.list_tools()
            logger.debug(
                "[%s] MCP tools loaded (%d): %s",
                turn_id,
                len(all_mcp_tools),
                [t.name for t in all_mcp_tools],
            )

            while turn.hop_count < SAFETY_MAX_HOPS:
                cart = db.view_cart(user["id"], catalog)
                orch_ctx = turn.to_orchestrator_context()
                logger.info(
                    "[%s] [hop=%d] ORCHESTRATOR INPUT | cart=%s | turn_ctx=%s",
                    turn_id,
                    turn.hop_count + 1,
                    _fmt_log(cart),
                    _fmt_log(orch_ctx),
                )

                t_orch = time.perf_counter()
                decision = run_orchestrator(
                    user_query=user_query,
                    user=user,
                    cart=cart,
                    turn_context=orch_ctx,
                )
                orch_ms = (time.perf_counter() - t_orch) * 1000
                turn.hop_count += 1

                logger.info(
                    "[%s] [hop=%d] ORCHESTRATOR OUTPUT (%.0fms) | action=%s | target=%s | to_stream=%s | instruction=%r | message=%r",
                    turn_id,
                    turn.hop_count,
                    orch_ms,
                    decision.action,
                    decision.target,
                    decision.to_stream,
                    decision.instruction,
                    decision.message,
                )

                # --- Direct orchestrator response ---
                if decision.action == "respond" or not decision.target:
                    msg = (decision.message or "").strip() or (
                        "Could you share a bit more detail on what you'd like to order?"
                    )
                    logger.info(
                        "[%s] [hop=%d] TURN END (orchestrator_respond, %.0fms) | trace=%s | response=%r",
                        turn_id,
                        turn.hop_count,
                        (time.perf_counter() - turn_start) * 1000,
                        turn.history_trace,
                        msg,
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
                    logger.warning(
                        "[%s] [hop=%d] GUARD 2 TRIGGERED | target=cart | cart_items=0 | verified_dish_ids=%s | reason=%s",
                        turn_id,
                        turn.hop_count,
                        sorted(turn.verified_dish_ids),
                        reason,
                    )
                    turn.last_worker = "cart"
                    turn.last_status = "rejected"
                    turn.last_summary = reason
                    turn.last_payload = None
                    turn.history_trace.append("cart:rejected(no_verified_dish_or_cart)")
                    continue

                # --- Run worker (force stream on emergency final hop) ---
                effective_stream = bool(decision.to_stream) or (turn.hop_count >= SAFETY_MAX_HOPS)
                # Dynamically filter out tools whose per-turn budget is already exhausted
                allowed = {
                    t_name
                    for t_name in AGENT_TOOLS.get(target, set())
                    if turn.tool_call_counts.get(t_name, 0) < TOOL_BUDGETS.get(t_name, 999)
                }
                sys_prompt = load_prompt(target, user=user, cart=cart)

                context_prefix = format_conversation_context(user["id"])
                active_conf = None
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

                logger.info(
                    "[%s] [hop=%d] WORKER DISPATCH | target=%s | stream=%s | tools=%s | verified_dishes=%s | active_conf=%s | prev_status=%s | prev_payload=%s",
                    turn_id,
                    turn.hop_count,
                    target,
                    effective_stream,
                    sorted(allowed),
                    sorted(turn.verified_dish_ids),
                    _fmt_log(active_conf),
                    turn.last_status,
                    _fmt_log(turn.last_payload),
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

                for round_idx in range(MAX_TOOL_ROUNDS):
                    # Recompute active declarations each round for dynamic tool masking
                    round_allowed = {
                        t_name
                        for t_name in allowed
                        if turn.tool_call_counts.get(t_name, 0) < TOOL_BUDGETS.get(t_name, 999)
                    }
                    decls = _mcp_to_gemini_decls(all_mcp_tools, round_allowed)
                    active_tools = (
                        None
                        if (stop_tools or not decls)
                        else [types.Tool(function_declarations=decls)]
                    )
                    logger.info(
                        "[%s] [hop=%d] [round=%d] MODEL CALL | target=%s | stream=%s | tools_enabled=%s | stop_tools=%s",
                        turn_id,
                        turn.hop_count,
                        round_idx + 1,
                        target,
                        effective_stream,
                        [d.name for d in decls] if active_tools else [],
                        stop_tools,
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
                    t_llm = time.perf_counter()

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

                    llm_ms = (time.perf_counter() - t_llm) * 1000
                    round_text = "".join(buffered_deltas)

                    logger.info(
                        "[%s] [hop=%d] [round=%d] MODEL OUTPUT (%.0fms) | target=%s | fn_calls=%s | text_len=%d | text=%r",
                        turn_id,
                        turn.hop_count,
                        round_idx + 1,
                        llm_ms,
                        target,
                        [{"name": fc.name, "args": dict(fc.args or {})} for fc in fn_calls],
                        len(round_text),
                        round_text[:300],
                    )

                    # --- No tool calls in this round: worker is ready to finish ---
                    if not fn_calls:
                        # GUARD 1 (empty search override — preserve worker's explanation!)
                        if target == "discovery" and ran_search_tool and not found_any_items:
                            empty_note = (
                                round_text.strip()[:400]
                                or "No open restaurants or safe dishes matched those filters."
                            )
                            logger.warning(
                                "[%s] [hop=%d] [round=%d] GUARD 1 TRIGGERED (empty discovery) | overriding to_stream=False | summary=%r | payloads=%s",
                                turn_id,
                                turn.hop_count,
                                round_idx + 1,
                                empty_note,
                                _fmt_log(last_worker_payloads),
                            )
                            effective_stream = False
                            turn.last_worker = target
                            turn.last_status = "empty"
                            turn.last_summary = empty_note
                            turn.last_payload = last_worker_payloads or []
                            turn.history_trace.append("discovery:empty")
                            break

                        # Terminal-state exit: stream directly if requested OR if cart reached preview/order
                        if (effective_stream or preview_ready or order_completed) and round_text.strip():
                            exit_kind = "worker_stream" if effective_stream else "terminal_state_exit"
                            logger.info(
                                "[%s] [hop=%d] [round=%d] TURN END (%s, %.0fms) | target=%s | trace=%s | full_text=%r",
                                turn_id,
                                turn.hop_count,
                                round_idx + 1,
                                exit_kind,
                                (time.perf_counter() - turn_start) * 1000,
                                target,
                                turn.history_trace,
                                round_text,
                            )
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
                        logger.info(
                            "[%s] [hop=%d] [round=%d] WORKER HANDOFF -> ORCHESTRATOR | target=%s | status=ok | summary=%r | payload=%s",
                            turn_id,
                            turn.hop_count,
                            round_idx + 1,
                            target,
                            turn.last_summary,
                            _fmt_log(turn.last_payload),
                        )
                        break

                    # --- Function calls present: discard any filler text from this round (GUARD 3) ---
                    if buffered_deltas:
                        logger.info(
                            "[%s] [hop=%d] [round=%d] GUARD 3 suppressed mid-tool text from %s: %r",
                            turn_id,
                            turn.hop_count,
                            round_idx + 1,
                            target,
                            round_text[:150],
                        )

                    contents.append(types.Content(role="model", parts=model_parts))
                    tool_response_parts: list[types.Part] = []
                    round_error_msg: str | None = None
                    round_error_status: Literal["blocked", "error"] = "error"

                    for fc in fn_calls:
                        args = dict(fc.args or {})
                        call_key = (fc.name, json.dumps(args, sort_keys=True, default=str))

                        # --- DUPLICATE CALL DEBOUNCER ---
                        if call_key in turn.seen_calls and fc.name != "add_to_cart":
                            logger.warning(
                                "[%s] [hop=%d] [round=%d] DUPLICATE CALL BLOCKED | tool=%s | args=%s",
                                turn_id,
                                turn.hop_count,
                                round_idx + 1,
                                fc.name,
                                _fmt_log(args),
                            )
                            dup_resp = {
                                "status": "DUPLICATE_BLOCKED",
                                "message": (
                                    "You already ran this exact tool call with identical arguments in this turn. "
                                    "Use the earlier result and respond now instead of re-calling."
                                ),
                            }
                            fr_kwargs: dict[str, Any] = {"name": fc.name, "response": dup_resp}
                            if getattr(fc, "id", None):
                                fr_kwargs["id"] = fc.id
                            tool_response_parts.append(types.Part.from_function_response(**fr_kwargs))
                            stop_tools = True
                            continue

                        # --- PER-CART-STATE PREVIEW DEDUP ---
                        if fc.name == "preview_order":
                            curr_cart_hash = _cart_hash(db.view_cart(user["id"], catalog))
                            if curr_cart_hash in turn.previewed_cart_hashes:
                                logger.warning(
                                    "[%s] [hop=%d] [round=%d] DUPLICATE preview_order BLOCKED (cart unchanged)",
                                    turn_id,
                                    turn.hop_count,
                                    round_idx + 1,
                                )
                                dup_preview = {
                                    "status": "AWAITING_USER_CONFIRMATION",
                                    "message": (
                                        "Order preview was already generated for this exact cart. "
                                        "STOP calling tools and present the preview to the user."
                                    ),
                                }
                                stop_tools = True
                                preview_ready = True
                                fr_kwargs = {"name": fc.name, "response": dup_preview}
                                if getattr(fc, "id", None):
                                    fr_kwargs["id"] = fc.id
                                tool_response_parts.append(types.Part.from_function_response(**fr_kwargs))
                                continue

                        # --- PER-TOOL BUDGET CHECK ---
                        budget = TOOL_BUDGETS.get(fc.name)
                        if budget is not None and turn.tool_call_counts.get(fc.name, 0) >= budget:
                            logger.warning(
                                "[%s] [hop=%d] [round=%d] TOOL BUDGET EXHAUSTED | tool=%s | count=%d | budget=%d",
                                turn_id,
                                turn.hop_count,
                                round_idx + 1,
                                fc.name,
                                turn.tool_call_counts.get(fc.name, 0),
                                budget,
                            )
                            budget_resp = {
                                "status": "BUDGET_REACHED",
                                "message": (
                                    f"Maximum {fc.name} calls ({budget}) reached for this turn. "
                                    "Use the information gathered so far and respond clearly."
                                ),
                            }
                            fr_kwargs = {"name": fc.name, "response": budget_resp}
                            if getattr(fc, "id", None):
                                fr_kwargs["id"] = fc.id
                            tool_response_parts.append(types.Part.from_function_response(**fr_kwargs))
                            continue

                        logger.info(
                            "[%s] [hop=%d] [round=%d] TOOL CALL -> MCP | agent=%s | tool=%s | args=%s",
                            turn_id,
                            turn.hop_count,
                            round_idx + 1,
                            target,
                            fc.name,
                            _fmt_log(args),
                        )
                        yield _sse({"type": "tool_call", "agent": target, "tool": fc.name, "args": args})

                        # Pre-place_order same-turn guard
                        if fc.name == "place_order":
                            cid = str(args.get("confirmation_id", ""))
                            if cid and cid in turn.created_conf_ids:
                                logger.warning(
                                    "[%s] [hop=%d] [round=%d] SAME-TURN place_order BLOCKED | cid=%s | created_conf_ids=%s | forcing tools=None",
                                    turn_id,
                                    turn.hop_count,
                                    round_idx + 1,
                                    cid,
                                    sorted(turn.created_conf_ids),
                                )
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
                                fr_kwargs = {"name": fc.name, "response": {"result": parsed}}
                                if getattr(fc, "id", None):
                                    fr_kwargs["id"] = fc.id
                                tool_response_parts.append(types.Part.from_function_response(**fr_kwargs))
                                continue
                        # Pre-add_to_cart dish_id verification guard
                        if fc.name == "add_to_cart":
                            dish_id = str(args.get("dish_id", ""))
                            qty = int(args.get("quantity", 1))
                            curr_cart = db.view_cart(user["id"], catalog)
                            cart_dish_ids = {str(i["dish_id"]) for i in (curr_cart.get("items") or [])}

                            guard_err: str | None = None
                            if qty > 0 and dish_id not in turn.verified_dish_ids and dish_id not in cart_dish_ids:
                                guard_err = (
                                    f"Unverified dish_id '{dish_id}'. Only add dish_ids returned by "
                                    "search_restaurants or get_menu in this turn (or already in the cart). "
                                    "Route to 'discovery' first."
                                )
                            elif qty <= 0 and dish_id not in cart_dish_ids:
                                guard_err = (
                                    f"Cannot remove '{dish_id}': it is not in the current cart. "
                                    "To switch restaurants, simply add the new restaurant's dish directly."
                                )

                            if guard_err:
                                logger.warning(
                                    "[%s] [hop=%d] [round=%d] ADD_TO_CART GUARD BLOCKED | args=%s | reason=%s",
                                    turn_id, turn.hop_count, round_idx + 1, _fmt_log(args), guard_err,
                                )
                                parsed = {"error": guard_err}
                                last_worker_payloads.append({"tool": fc.name, "result": parsed})
                                round_error_msg = guard_err
                                round_error_status = "error"
                                yield _sse({"type": "tool_result", "tool": fc.name, "summary": f"Error: {guard_err}"})
                                fr_kwargs = {"name": fc.name, "response": _annotate_tool_result(fc.name, parsed, True)}
                                if getattr(fc, "id", None):
                                    fr_kwargs["id"] = fc.id
                                tool_response_parts.append(types.Part.from_function_response(**fr_kwargs))
                                continue

                        # Execute actual MCP tool
                        turn.seen_calls.add(call_key)
                        turn.tool_call_counts[fc.name] = turn.tool_call_counts.get(fc.name, 0) + 1

                        t_tool = time.perf_counter()
                        mcp_res = await mcp_client.call_tool(fc.name, args)
                        tool_ms = (time.perf_counter() - t_tool) * 1000
                        parsed = _parse_mcp_result(mcp_res)
                        summary = _tool_summary(fc.name, parsed)
                        is_err = isinstance(parsed, dict) and "error" in parsed

                        if is_err:
                            logger.error(
                                "[%s] [hop=%d] [round=%d] TOOL RESULT <- MCP (ERROR, %.0fms) | tool=%s | args=%s | result=%s",
                                turn_id,
                                turn.hop_count,
                                round_idx + 1,
                                tool_ms,
                                fc.name,
                                _fmt_log(args),
                                _fmt_log(parsed),
                            )
                        else:
                            logger.info(
                                "[%s] [hop=%d] [round=%d] TOOL RESULT <- MCP (%.0fms) | tool=%s | summary=%r | result=%s",
                                turn_id,
                                turn.hop_count,
                                round_idx + 1,
                                tool_ms,
                                fc.name,
                                summary,
                                _fmt_log(parsed),
                            )

                        yield _sse({"type": "tool_result", "tool": fc.name, "summary": summary})

                        compact = _compact_payload(fc.name, parsed)
                        last_worker_payloads.append({"tool": fc.name, "result": compact})

                        # Track verified dish IDs from discovery
                        if fc.name in ("search_restaurants", "get_menu"):
                            ran_search_tool = True
                            found_ids = _extract_dish_ids(fc.name, parsed)
                            if found_ids:
                                found_any_items = True
                                turn.verified_dish_ids |= found_ids
                                good_search_payloads.append({"tool": fc.name, "result": compact})
                                logger.info(
                                    "[%s] [hop=%d] [round=%d] STATE UPDATE | verified_dish_ids += %s (total=%d)",
                                    turn_id,
                                    turn.hop_count,
                                    round_idx + 1,
                                    sorted(found_ids),
                                    len(turn.verified_dish_ids),
                                )

                        
                        
                        # Dynamic tool masking after add_to_cart: view_cart is redundant
                        if fc.name == "add_to_cart" and not is_err:
                            allowed.discard("view_cart")
                            turn.seen_calls = {k for k in turn.seen_calls if k[0] != "preview_order"}

                        # Track confirmation IDs & stop cart tools once preview succeeds
                        if fc.name == "preview_order" and not is_err and isinstance(parsed, dict):
                            if parsed.get("confirmation_id"):
                                turn.created_conf_ids.add(str(parsed["confirmation_id"]))
                            turn.previewed_cart_hashes.add(_cart_hash(db.view_cart(user["id"], catalog)))
                            preview_ready = True
                            stop_tools = True
                            logger.info(
                                "[%s] [hop=%d] [round=%d] STATE UPDATE | preview_ready=True | stop_tools=True | created_conf_ids=%s",
                                turn_id,
                                turn.hop_count,
                                round_idx + 1,
                                sorted(turn.created_conf_ids),
                            )

                        # Stop cart tools once order is placed cleanly
                        if fc.name == "place_order" and not is_err and isinstance(parsed, dict):
                            order_completed = True
                            stop_tools = True
                            logger.info(
                                "[%s] [hop=%d] [round=%d] STATE UPDATE | order_completed=True | stop_tools=True | order_id=%s",
                                turn_id,
                                turn.hop_count,
                                round_idx + 1,
                                parsed.get("order_id"),
                            )

                        # Push live UI events for cart/order updates
                        if fc.name in ("add_to_cart", "place_order") and not is_err:
                            updated_cart = db.view_cart(user["id"], catalog)
                            logger.info(
                                "[%s] [hop=%d] [round=%d] SSE cart_update | cart=%s",
                                turn_id,
                                turn.hop_count,
                                round_idx + 1,
                                _fmt_log(updated_cart),
                            )
                            yield _sse({"type": "cart_update", "cart": updated_cart})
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

                        annotated = _annotate_tool_result(fc.name, parsed, is_err)
                        fr_kwargs = {"name": fc.name, "response": annotated}
                        if getattr(fc, "id", None):
                            fr_kwargs["id"] = fc.id
                        tool_response_parts.append(types.Part.from_function_response(**fr_kwargs))

                    contents.append(types.Content(role="user", parts=tool_response_parts))

                    # GUARD 1 (error/block override)
                    if round_error_msg:
                        logger.warning(
                            "[%s] [hop=%d] [round=%d] GUARD 1 TRIGGERED (tool %s) | target=%s | error=%r | payloads=%s",
                            turn_id,
                            turn.hop_count,
                            round_idx + 1,
                            round_error_status,
                            target,
                            round_error_msg,
                            _fmt_log(last_worker_payloads),
                        )
                        worker_aborted = True
                        turn.last_worker = target
                        turn.last_status = round_error_status
                        turn.last_summary = round_error_msg
                        turn.last_payload = last_worker_payloads
                        turn.history_trace.append(f"{target}:{round_error_status}")
                        break

                    # Discovery streaming: once results are found and search budget is used (or single browse), answer now
                    if target == "discovery" and found_any_items and effective_stream:
                        logger.info(
                            "[%s] [hop=%d] [round=%d] DISCOVERY STREAMING STOP_TOOLS=True | verified_dishes=%d",
                            turn_id,
                            turn.hop_count,
                            round_idx + 1,
                            len(turn.verified_dish_ids),
                        )
                        stop_tools = True

                    # Cart stop flag once preview or order placement succeeds
                    if target == "cart" and (preview_ready or order_completed):
                        stop_tools = True

                else:
                    # Exhausted MAX_TOOL_ROUNDS without producing final text
                    if not worker_aborted:
                        logger.warning(
                            "[%s] [hop=%d] MAX_TOOL_ROUNDS (%d) REACHED | target=%s | payloads=%s",
                            turn_id,
                            turn.hop_count,
                            MAX_TOOL_ROUNDS,
                            target,
                            _fmt_log(last_worker_payloads),
                        )
                        turn.last_worker = target
                        turn.last_status = "error"
                        turn.last_summary = f"{target} reached max tool rounds without completing."
                        turn.last_payload = last_worker_payloads
                        turn.history_trace.append(f"{target}:max_rounds")

                # --- ZERO-PROGRESS / STALL DETECTOR ---
                post_cart = db.view_cart(user["id"], catalog)
                fp = _state_fingerprint(post_cart, turn)
                if fp == turn.last_fingerprint:
                    turn.stalled_hops += 1
                    logger.warning(
                        "[%s] [hop=%d] STALL DETECTED | stalled_hops=%d/%d | fingerprint=%s",
                        turn_id,
                        turn.hop_count,
                        turn.stalled_hops,
                        MAX_STALL_HOPS,
                        fp,
                    )
                else:
                    turn.stalled_hops = 0
                    turn.last_fingerprint = fp

                if turn.stalled_hops >= MAX_STALL_HOPS:
                    logger.warning(
                        "[%s] [hop=%d] BREAKING LOOP (zero progress for %d hops)",
                        turn_id,
                        turn.hop_count,
                        turn.stalled_hops,
                    )
                    break

            # --- Loop exit fallback (never discard valid ok/empty/blocked summaries) ---
            fallback = (
                turn.last_summary
                if turn.last_summary
                and turn.last_status in ("ok", "empty", "blocked")
                and not turn.last_summary.startswith("Blocked: this confirmation_id")
                else "I hit a snag completing that request. Could you clarify which restaurant or dish you'd like?"
            )
            logger.warning(
                "[%s] TURN END (loop_exit_fallback, %.0fms) | hops=%d | stalled=%d | last_worker=%s | last_status=%s | last_summary=%r | trace=%s | fallback=%r",
                turn_id,
                (time.perf_counter() - turn_start) * 1000,
                turn.hop_count,
                turn.stalled_hops,
                turn.last_worker,
                turn.last_status,
                turn.last_summary,
                turn.history_trace,
                fallback,
            )
            yield _sse({"type": "text", "delta": fallback})
            yield _sse({"type": "done", "full_text": fallback})
    except Exception:
        logger.exception(
            "[%s] TURN CRASHED (%.0fms) | hops=%d | trace=%s",
            turn_id,
            (time.perf_counter() - turn_start) * 1000,
            turn.hop_count,
            turn.history_trace,
        )
        raise
    finally:
        current_mcp_user.reset(token_ctx)