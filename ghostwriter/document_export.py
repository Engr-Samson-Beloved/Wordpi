"""Export completed document sections while retaining the uploaded file layout."""

from collections import defaultdict
from difflib import SequenceMatcher
import io
import re

from docx import Document
from docx.oxml.ns import qn


def _paragraphs(text):
    return [item.strip() for item in re.split(r"\n\s*\n", text or "") if item.strip()]


def _word_tokens(text):
    return re.findall(r"\s+|\S+", text or "")


def _replace_text_preserving_runs(paragraph, replacement):
    text_nodes = list(paragraph.iter(qn("w:t")))
    if not text_nodes:
        return False
    owners = []
    original_tokens = []
    for index, node in enumerate(text_nodes):
        tokens = _word_tokens(node.text or "")
        original_tokens.extend(tokens)
        owners.extend([index] * len(tokens))
    new_tokens = _word_tokens(replacement.replace("\n", " ").strip())
    assigned = [None] * len(new_tokens)
    matcher = SequenceMatcher(a=original_tokens, b=new_tokens, autojunk=False)
    for operation, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if operation == "equal":
            for offset in range(new_end - new_start):
                assigned[new_start + offset] = owners[old_start + offset]
        elif operation in ("replace", "insert"):
            if old_start < old_end:
                nearby = owners[old_start:old_end]
                for offset in range(new_end - new_start):
                    assigned[new_start + offset] = nearby[
                        min(len(nearby) - 1, offset * len(nearby) // max(1, new_end - new_start))
                    ]
            else:
                owner_index = owners[min(old_start, len(owners) - 1)] if owners else 0
                for offset in range(new_start, new_end):
                    assigned[offset] = owner_index
    values = [""] * len(text_nodes)
    for token, owner in zip(new_tokens, assigned):
        if owner is None:
            owner = min(len(values) - 1, max(0, len(values) - 1))
        values[owner] += token
    for index, node in enumerate(text_nodes):
        node.text = values[index]
        if values[index] and (values[index][0].isspace() or values[index][-1].isspace()):
            node.set(qn("xml:space"), "preserve")
        elif qn("xml:space") in node.attrib:
            del node.attrib[qn("xml:space")]
    return True


def export_document(job, *, partial=False):
    completed = [part for part in job["sections"] if part["status"] == "completed"]
    if not partial and len(completed) != len(job["sections"]):
        raise ValueError("The full document is not complete yet.")
    if not partial and job["status"] != "completed":
        raise ValueError("The full document is not complete yet.")
    if partial and not completed:
        if job["file_format"] == "docx":
            return (
                job["source_bytes"],
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                ".docx",
            )
        if job["file_format"] == "txt":
            return job["source_bytes"], "text/plain; charset=utf-8", ".txt"

    if job["file_format"] == "txt":
        paragraphs = []
        for part in job["sections"]:
            title_is_heading = bool(part.get("heading"))
            content = part["rewritten_text"] if part["status"] == "completed" else part["source_text"]
            if title_is_heading:
                paragraphs.append(part["title"])
            paragraphs.extend(_paragraphs(content))
        return ("\n\n".join(paragraphs)).encode("utf-8"), "text/plain; charset=utf-8", ".txt"

    if job["file_format"] != "docx":
        raise ValueError("Layout-preserving export is currently supported for Word and text files.")

    document = Document(io.BytesIO(job["source_bytes"]))
    body_paragraphs = list(document.element.body.iter(qn("w:p")))
    fragments = defaultdict(list)
    completed_paragraphs = set()
    unsafe_paragraphs = set()
    for part in job["sections"]:
        blocks = part.get("blocks", [])
        if part["status"] == "completed":
            rewritten = _paragraphs(part["rewritten_text"])
            if len(rewritten) != len(blocks):
                raise ValueError(
                    f"Part {part['part_index'] + 1} returned a different paragraph count. "
                    "It was kept out of the exported file so the Word layout stays aligned."
                )
            text_values = rewritten
        else:
            text_values = [str(block.get("source_text") or "") for block in blocks]
        for block, text in zip(blocks, text_values):
            paragraph_index = block.get("docx_index")
            if not isinstance(paragraph_index, int) or not 0 <= paragraph_index < len(body_paragraphs):
                continue
            if part["status"] == "completed":
                completed_paragraphs.add(paragraph_index)
            elif not text:
                unsafe_paragraphs.add(paragraph_index)
            fragments[paragraph_index].append(text)

    for paragraph_index in completed_paragraphs - unsafe_paragraphs:
        pieces = fragments[paragraph_index]
        _replace_text_preserving_runs(body_paragraphs[paragraph_index], " ".join(pieces))

    output = io.BytesIO()
    document.save(output)
    return (
        output.getvalue(),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    )
