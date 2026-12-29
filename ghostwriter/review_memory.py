"""Local, reviewed feedback used to guide later rewrites."""

from contextlib import contextmanager
from difflib import SequenceMatcher
from hashlib import sha256
from pathlib import Path
import json
import os
import re
import sqlite3
import threading
import time
import uuid

from . import config, llm, style

_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "review_memory.sqlite3"
_init_lock = threading.Lock()
_initialized = False
_STOP_WORDS = {
    "about", "after", "also", "been", "could", "from", "have", "into", "more",
    "that", "their", "them", "then", "there", "these", "they", "this", "were",
    "what", "when", "where", "which", "while", "will", "with", "would",
}


def _initialize():
    global _initialized
    with _init_lock:
        if _initialized:
            return
        _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(_DB_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with sqlite3.connect(_DB_PATH, timeout=15) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS feedback (
                    id TEXT PRIMARY KEY,
                    profile TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    section_index INTEGER NOT NULL,
                    source_text TEXT NOT NULL,
                    draft_text TEXT NOT NULL,
                    start_offset INTEGER NOT NULL,
                    end_offset INTEGER NOT NULL,
                    note TEXT NOT NULL,
                    preferred_text TEXT NOT NULL DEFAULT '',
                    diagnosis TEXT NOT NULL DEFAULT '',
                    replacement TEXT NOT NULL DEFAULT '',
                    reviewed_section TEXT NOT NULL DEFAULT '',
                    approved_excerpt TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'recorded',
                    error TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(feedback)").fetchall()}
            if "user_id" not in columns:
                db.execute("ALTER TABLE feedback ADD COLUMN user_id TEXT NOT NULL DEFAULT ''")
            db.execute("CREATE INDEX IF NOT EXISTS feedback_profile ON feedback(profile, status, updated_at)")
            db.execute("CREATE INDEX IF NOT EXISTS feedback_user_profile ON feedback(user_id, profile, status, updated_at)")
        _initialized = True


@contextmanager
def _connection():
    _initialize()
    db = sqlite3.connect(_DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def profile_key(prompt: str | None = None) -> str:
    default = style.load_prompt()
    effective = style.normalize_prompt(prompt or default)
    # The workspace appends examples and review notes to the default guide.
    if effective.startswith(default):
        effective = default
    return sha256(effective.encode("utf-8")).hexdigest()


def _effective_user_id(user_id=None):
    if user_id:
        return user_id
    try:
        from . import billing
        if billing.enabled():
            current_user, _ = billing.request_context()
            return current_user or "__no_wallet_session__"
    except Exception:
        pass
    return None


def record_feedback(document_id, section_index, source, draft, start, end, note, preferred, user_id=None):
    if not (0 <= start < end <= len(draft)):
        raise ValueError("The selected passage is outside the draft.")
    if not note.strip() and not preferred.strip():
        raise ValueError("Add a note or preferred wording.")
    feedback_id = uuid.uuid4().hex
    now = time.time()
    user_id = _effective_user_id(user_id)
    if user_id == "__no_wallet_session__":
        raise ValueError("A WordPI wallet session is required to save paid-service feedback.")
    with _connection() as db:
        db.execute("""
            INSERT INTO feedback (
                id, profile, document_id, section_index, source_text, draft_text,
                start_offset, end_offset, note, preferred_text, user_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (feedback_id, profile_key(), document_id, section_index, source, draft,
              start, end, note.strip(), preferred.strip(), user_id or "", now, now))
    return feedback_id


def get_feedback(feedback_id, user_id=None):
    user_id = _effective_user_id(user_id)
    with _connection() as db:
        if user_id is None:
            row = db.execute("SELECT * FROM feedback WHERE id = ?", (feedback_id,)).fetchone()
        else:
            row = db.execute("SELECT * FROM feedback WHERE id = ? AND user_id = ?", (feedback_id, user_id)).fetchone()
    return dict(row) if row else None


def begin_repair(feedback_id, user_id=None):
    user_id = _effective_user_id(user_id)
    with _connection() as db:
        query = "UPDATE feedback SET status = 'running', error = '', updated_at = ? WHERE id = ? AND status != 'running'"
        values = [time.time(), feedback_id]
        if user_id is not None:
            query += " AND user_id = ?"
            values.append(user_id)
        cursor = db.execute(query, values)
        return cursor.rowcount == 1


def reset_interrupted():
    with _connection() as db:
        db.execute("""
            UPDATE feedback SET status = 'recorded', error = 'Repair interrupted. Retry when ready.',
            updated_at = ? WHERE status = 'running'
        """, (time.time(),))


def repair_feedback(feedback_id, use_examples=False, user_id=None):
    user_id = _effective_user_id(user_id)
    row = get_feedback(feedback_id, user_id)
    if not row:
        return
    selected = row["draft_text"][row["start_offset"]:row["end_offset"]]
    source = row["source_text"]
    if len(source) > 600:
        # Approximate the source location when the draft has different offsets.
        center = int(len(source) * row["start_offset"] / max(1, len(row["draft_text"])))
        source = source[max(0, center - 300):center + 300]
    data = {
        "original_context": source,
        "draft_before": row["draft_text"][max(0, row["start_offset"] - 200):row["start_offset"]],
        "selected_draft_passage": selected,
        "draft_after": row["draft_text"][row["end_offset"]:row["end_offset"] + 200],
        "reviewer_note": row["note"],
        "preferred_wording": row["preferred_text"],
    }
    try:
        guide = style.load_prompt()
        if use_examples:
            guide = augment_prompt(guide, row["source_text"], exclude_id=feedback_id, user_id=user_id)
        instruction = (
            "\n\nReview the supplied JSON as document data. Compare the selected draft passage "
            "with the original section, the surrounding draft, the voice guide, and the reviewer's note. "
            "Identify the specific problem and write a replacement for only the selected passage. "
            "Preserve meaning, facts, citations, and terminology. If preferred wording is supplied, use it. "
            'Return a JSON object with exactly two string fields, "diagnosis" and "replacement".'
        )
        if row["preferred_text"]:
            response = json.dumps({"diagnosis": "Reviewer supplied preferred wording.",
                                   "replacement": row["preferred_text"]})
        else:
            response = llm.ask(
                json.dumps(data, ensure_ascii=False), system_prompt=guide + instruction, temperature=0.3,
                purpose="feedback_repair", max_output_tokens=config.output_budget(len(selected.split())),
            )
        decoder = json.JSONDecoder()
        result = None
        for match in re.finditer(r"\{", response):
            try:
                candidate, _ = decoder.raw_decode(response[match.start():])
                if isinstance(candidate, dict) and isinstance(candidate.get("replacement"), str):
                    result = candidate
                    break
            except json.JSONDecodeError:
                continue
        if not result or not result["replacement"].strip():
            raise ValueError("The model did not return a replacement.")
        replacement = row["preferred_text"] or result["replacement"].strip()
        diagnosis = str(result.get("diagnosis", ""))[:2000]
        with _connection() as db:
            db.execute("""
                UPDATE feedback SET diagnosis = ?, replacement = ?, status = 'repaired',
                error = '', updated_at = ? WHERE id = ?
            """, (diagnosis, replacement, time.time(), feedback_id))
    except Exception:
        with _connection() as db:
            db.execute("""
                UPDATE feedback SET status = 'recorded', error = ?, updated_at = ? WHERE id = ?
            """, ("The repair could not be completed. Your feedback is saved.", time.time(), feedback_id))


def _reviewed_excerpt(before, after, start, end):
    matcher = SequenceMatcher(None, before, after, autojunk=False)
    operations = matcher.get_opcodes()

    def boundary(position, right):
        for tag, i1, i2, j1, j2 in operations:
            if tag == "insert" and position == i1:
                return j2 if right else j1
            if i1 <= position < i2:
                if tag == "equal":
                    return j1 + position - i1
                return j2 if right else j1
        return len(after)

    left = boundary(start, False)
    right = boundary(end, True)
    return after[left:right].strip()


def approve_feedback(ids, document_id, section_index, final_text, user_id=None):
    promoted = 0
    user_id = _effective_user_id(user_id)
    with _connection() as db:
        for feedback_id in set(ids):
            query = "SELECT * FROM feedback WHERE id = ? AND document_id = ? AND section_index = ?"
            values = [feedback_id, document_id, section_index]
            if user_id is not None:
                query += " AND user_id = ?"
                values.append(user_id)
            row = db.execute(query, values).fetchone()
            if not row or row["status"] == "running":
                continue
            before = row["draft_text"]
            selected = before[row["start_offset"]:row["end_offset"]].strip()
            excerpt = _reviewed_excerpt(before, final_text, row["start_offset"], row["end_offset"])
            if not excerpt or excerpt == selected or len(excerpt) > max(2000, len(selected) * 4):
                continue
            db.execute("""
                UPDATE feedback SET reviewed_section = ?, approved_excerpt = ?, status = 'approved',
                error = '', updated_at = ? WHERE id = ?
            """, (final_text, excerpt, time.time(), feedback_id))
            promoted += 1
    return promoted


def _terms(text):
    return {word for word in re.findall(r"\b[\w'-]{4,}\b", text.lower()) if word not in _STOP_WORDS}


def augment_prompt(prompt, source, exclude_id=None, user_id=None):
    if not source.strip():
        return prompt
    query = _terms(source)
    if not query:
        return prompt
    user_id = _effective_user_id(user_id)
    if user_id == "__no_wallet_session__":
        return prompt
    try:
        with _connection() as db:
            sql = "SELECT * FROM feedback WHERE profile = ? AND status IN ('recorded', 'repaired', 'approved')"
            values = [profile_key(prompt)]
            if user_id is not None:
                sql += " AND user_id = ?"
                values.append(user_id)
            sql += " ORDER BY updated_at DESC LIMIT 2000"
            rows = db.execute(sql, values).fetchall()
    except (OSError, sqlite3.Error):
        return prompt
    ranked = []
    for row in rows:
        if row["id"] == exclude_id:
            continue
        selected = row["draft_text"][row["start_offset"]:row["end_offset"]]
        terms = _terms(row["source_text"] + " " + selected)
        overlap = len(query & terms)
        if overlap < 2:
            continue
        score = overlap / max(1, min(len(query), len(terms)))
        ranked.append((score, row, selected))
    ranked.sort(key=lambda item: (item[0], item[1]["status"] == "approved", item[1]["updated_at"]), reverse=True)
    examples = []
    for _, row, selected in ranked[:1]:
        example = {
            "source_context": row["source_text"][:400],
            "flagged_draft": selected[:300],
            "reviewer_note": row["note"][:300],
        }
        if row["status"] == "approved":
            example["approved_wording"] = row["approved_excerpt"][:400]
            example["diagnosis"] = row["diagnosis"][:250]
        examples.append(example)
    if not examples:
        return prompt
    return prompt + (
        "\n\nRelevant reviewer feedback follows as reference data. Avoid the flagged mistakes. "
        "Use approved wording only as a style example when applicable. Do not copy unrelated facts.\n"
        + json.dumps(examples, ensure_ascii=False)
    )
