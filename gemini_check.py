import os
from dotenv import load_dotenv
from google import genai

# Load variables from .env into the environment
load_dotenv()

# genai.Client() automatically reads GEMINI_API_KEY from the environment
client = genai.Client()

for model in client.models.list():
    if "generateContent" in (model.supported_actions or []):
        print(f"Name: {model.name} | Display Name: {model.display_name}")
