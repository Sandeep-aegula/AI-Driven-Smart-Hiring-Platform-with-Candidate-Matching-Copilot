import os
from pathlib import Path
from dotenv import load_dotenv

# Load environment variables from the root .env file
load_dotenv(Path(__file__).resolve().parents[1] / '.env')

BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
