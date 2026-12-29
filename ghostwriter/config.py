import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

LLM_PROVIDER = os.environ.get("GHOSTWRITER_PROVIDER", "gemini")
GROQ_API_KEY = "GROQ_API_KEY"
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_REASONING_EFFORT = os.environ.get("GROQ_REASONING_EFFORT", "medium")
GROQ_MAX_COMPLETION_TOKENS = max(256, int(os.environ.get("GROQ_MAX_COMPLETION_TOKENS", "2048")))
GROQ_TEMPERATURE = float(os.environ.get("GROQ_TEMPERATURE", "1"))
GEMINI_API_KEY = "GEMINI_API_KEY"
GEMINI_API_SECRET = "GEMINI_API_SECRET"
FREEMODEL_API_KEY = "FREEMODEL_API_KEY"
FREEMODEL_BASE_URL = os.environ.get("FREEMODEL_BASE_URL", "https://freemodel.in/v1").rstrip("/")
FREEMODEL_MODEL = os.environ.get("FREEMODEL_MODEL", "gemini-3.8-flash")
LLM_MODEL = "llama-3.3-70b-versatile"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.7-flash")
KEEP_RATIO = float(os.environ.get("GHOSTWRITER_KEEP_RATIO", "0"))
REWRITE_CHUNK_SIZE = int(os.environ.get("GHOSTWRITER_CHUNK_SIZE", "8"))
REWRITE_MAX_WORKERS = int(os.environ.get("GHOSTWRITER_MAX_WORKERS", "4"))
REWRITE_TEMPERATURE = float(os.environ.get("GHOSTWRITER_TEMPERATURE", "0.8"))
FREEMODEL_OUTPUT_LIMIT = max(2048, int(os.environ.get("FREEMODEL_OUTPUT_LIMIT", "4096")))
FREEMODEL_INPUT_CHAR_LIMIT = max(2000, int(os.environ.get("FREEMODEL_INPUT_CHAR_LIMIT", "16000")))
FREEMODEL_REASONING_EFFORT = os.environ.get("FREEMODEL_REASONING_EFFORT", "minimal")


def output_budget(words: int) -> int:
    # FreeModel recommends at least 2048 completion tokens for reasoning models.
    # Smaller caps have been ending short rewrites before the model can finish.
    return min(FREEMODEL_OUTPUT_LIMIT, max(2048, 512 + 12 * max(0, int(words))))


EMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
STYLE_PROMPT_FILE = Path("data/style_prompt.txt")
INPUT_FILE = Path("data/input/report.txt")
OUTPUT_FILE = Path("data/rewritten/report_rewritten.txt")
VECTOR_DB_DIR = Path("data/vector_db")
COLLECTION_NAME = "ghostwriter"
