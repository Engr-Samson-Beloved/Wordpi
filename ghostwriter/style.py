from pathlib import Path

from . import config


def normalize_prompt(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def load_prompt() -> str:
    path = Path(config.STYLE_PROMPT_FILE)
    with open(path, "r", encoding="utf8") as f:
        return f.read().strip()
