import os
import time
import urllib.request
import json
from datetime import datetime, timezone, timedelta
from google import genai
from google.genai import types

import database as db
from catalog import CITY_CENTERS

client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

_WEATHER_CACHE: dict[str, tuple[float, str]] = {}


def get_context_hints(city: str) -> str:
    # IST time of day
    ist_hour = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).hour
    if 6 <= ist_hour < 11:
        meal = "Breakfast"
    elif 11 <= ist_hour < 16:
        meal = "Lunch"
    elif 16 <= ist_hour < 19:
        meal = "Evening Snacks"
    elif 19 <= ist_hour < 23:
        meal = "Dinner"
    else:
        meal = "Late Night"

    # Cached Open-Meteo weather (30 min TTL, no API key needed)
    ckey = city.strip().lower()
    now = time.time()
    weather_str = "Unknown"
    if ckey in _WEATHER_CACHE and now - _WEATHER_CACHE[ckey][0] < 1800:
        weather_str = _WEATHER_CACHE[ckey][1]
    elif ckey in CITY_CENTERS:
        lat, lng = CITY_CENTERS[ckey]
        try:
            url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lng}&current=temperature_2m,weather_code"
            with urllib.request.urlopen(url, timeout=2) as resp:
                data = json.loads(resp.read().decode())["current"]
                temp = data["temperature_2m"]
                code = data["weather_code"]
                cond = "Rainy" if code >= 51 else ("Cloudy" if code >= 1 else "Clear")
                weather_str = f"{temp}°C, {cond}"
                _WEATHER_CACHE[ckey] = (now, weather_str)
        except Exception:
            pass

    return f"Time of Day: {meal} | Weather in {city}: {weather_str}"


def update_user_memory_bg(user_id: str, user_msg: str, bot_reply: str) -> None:
    """Runs in FastAPI BackgroundTasks after chat finishes (0ms latency impact)."""
    prev = db.get_user_memory(user_id)
    prompt = (
        "Update the user's concise food preference summary (max 3 short bullet points). "
        "Only keep durable preferences (spice tolerance, cuisine likes/dislikes, budget habits, frequent requests). "
        "Do not invent facts.\n\n"
        f"Previous summary:\n{prev or 'None'}\n\n"
        f"Latest turn:\nUSER: {user_msg}\nASSISTANT: {bot_reply}"
    )
    try:
        res = client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=150),
        )
        if res.text:
            db.save_user_memory(user_id, res.text.strip())
    except Exception:
        pass
MAX_EXACT_MESSAGES = 10  # 5 turns (5 user + 5 assistant)


def format_conversation_context(user_id: str) -> str:
    sess = db.get_chat_session(user_id)
    parts = []
    if sess["summary"]:
        parts.append(f"Earlier conversation summary:\n{sess['summary']}")
    if sess["recent"]:
        turns = [f"{m['role'].upper()}: {m['content']}" for m in sess["recent"]]
        parts.append("Recent conversation (exact):\n" + "\n".join(turns))
    return "\n\n".join(parts) + ("\n\n" if parts else "")


def append_turn_and_trim(user_id: str, user_msg: str, bot_reply: str) -> list[dict]:
    sess = db.get_chat_session(user_id)
    sess["recent"].append({"role": "user", "content": user_msg})
    sess["recent"].append({"role": "assistant", "content": bot_reply})

    overflow = []
    while len(sess["recent"]) > MAX_EXACT_MESSAGES:
        overflow.append(sess["recent"].pop(0))

    db.save_chat_session(user_id, sess["summary"], sess["recent"])
    return overflow


def roll_session_summary_bg(user_id: str, overflow_msgs: list[dict]) -> None:
    if not overflow_msgs:
        return
    sess = db.get_chat_session(user_id)
    overflow_text = "\n".join(f"{m['role'].upper()}: {m['content']}" for m in overflow_msgs)
    prompt = (
        "Update the running conversation summary concisely (max 4 bullet points). "
        "Keep exact details that matter for ordering: dishes discussed, rejections, "
        "restaurant names, quantities, confirmation IDs, or order IDs.\n\n"
        f"Existing summary:\n{sess['summary'] or 'None'}\n\n"
        f"Older messages to fold in:\n{overflow_text}"
    )
    try:
        res = client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=200),
        )
        if res.text:
            # Re-fetch recent so we don't overwrite a newer turn
            latest = db.get_chat_session(user_id)
            db.save_chat_session(user_id, res.text.strip(), latest["recent"])
    except Exception:
        pass