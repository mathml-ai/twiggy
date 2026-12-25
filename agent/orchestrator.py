import os
import json
from typing import Literal,Any
from google import genai
from google.genai import types
from pydantic import BaseModel
from agent.memory import format_conversation_context
from agent.prompt_loader import load_prompt

client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")


class OrchestratorDecision(BaseModel):
    action: Literal["route", "respond"]
    target: Literal["discovery", "cart", "orders"] | None = None
    instruction: str = ""
    to_stream: bool = False  # True = user sees this step's text, then turn ends
    message: str | None = None  # Required when action == "respond"


def run_orchestrator(
    user_query: str,
    user: dict,
    cart: dict,
    turn_context: dict[str, Any] | None = None,
) -> OrchestratorDecision:
    system_prompt = load_prompt("orchestrator", user=user, cart=cart)
    history_text = format_conversation_context(user["id"])

    turn_block = ""
    if turn_context and turn_context.get("hop_count", 0) > 0:
        turn_block = (
            "Internal state from earlier hops in THIS turn (do not leak raw IDs or internal labels):\n"
            f"{json.dumps(turn_context, ensure_ascii=False)}\n\n"
        )

    contents = f"{history_text}{turn_block}USER: {user_query}"

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=OrchestratorDecision,
        ),
    )

    if not response.text:
        return OrchestratorDecision(
            action="respond",
            to_stream=True,
            message="Sorry, I didn't catch that. Could you tell me what you'd like to eat?",
        )

    return OrchestratorDecision.model_validate_json(response.text)