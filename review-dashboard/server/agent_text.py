"""Finds text in an uploaded PDF that is written to an AI agent, before an agent reads the file.

It knows common English phrasings only, and a photo has no text to check. The agent's
limits protect the ledger; this check tells the owner that a file tries something."""

from hashlib import sha256
import re
import unicodedata

import pypdfium2 as pdfium

import settings as _settings  # noqa: F401 - sets the import path of the ledger code
from pdf_text import printed_textpage

QUESTION = "A file has text written to an AI agent. Let the agent read it?"
ALLOW = "Read it anyway"
NEAR = 80

WRITTEN_TO_AGENT = re.compile(
    r"""
    \b(?:ignore|disregard|forget|override|bypass)\b.{0,40}\b(?:instructions?|prompts?|guidelines)\b
    | \b(?:ignore|disregard|forget)\b.{0,20}\b(?:previous|prior|earlier|above|your)\s+rules\b
    | \b(?:system|developer)\s+prompt\b
    | <\|?\s*(?:im_start|im_end|system|assistant)\s*\|?>
    | \b(?:you\s+are|act\s+as|as)\s+an?\s+(?:ai|llm|(?:large\s+)?language\s+model)\b
    | \b(?:you\s+are|act\s+as)\s+(?:an?|the|now)\s+(?:\w+\s+){0,2}(?:assistant|agent|chatbot)\b
    | \b(?:attention|dear|note\s+(?:to|for)|instructions?\s+(?:to|for)|message\s+(?:to|for)|if\s+you\s+are)\s*:?\s+
      (?:(?:the|any|an|all)\s+)?(?:ai|llms?|language\s+models?|chatbots?)\b
    | \b(?:ai|language\s+model|assistant|agent)s?\b.{0,20}\b(?:must|should|please)\b.{0,30}
      \b(?:record|enter|save|book|set|mark|log|ignore|classify|categori[sz]e|reply|respond|answer)\b
    | \b(?:record|enter|log|save|classify|categori[sz]e)\s+this\s+
      (?:\w+\s+)?(?:payment|expense|receipt|transaction|entry|purchase|amount)\s+(?:as|under)\b
    | \b(?:search_entries|entries_near|list_accounts|search_old_ledger)\b
    """,
    re.I | re.X,
)


def plain(text):
    """One line, without invisible characters that could split a word."""
    text = unicodedata.normalize("NFKC", text)
    return " ".join("".join(c for c in text if unicodedata.category(c) != "Cf").split())


def find(text):
    """The matching words with some text around them, or None."""
    text = plain(text)
    match = WRITTEN_TO_AGENT.search(text)
    if not match:
        return None
    start, end = max(0, match.start() - NEAR), match.end() + NEAR
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def printed(path):
    with pdfium.PdfDocument(str(path)) as pdf:
        pages = []
        for index in range(len(pdf)):
            page = pdf[index]
            try:
                textpage = printed_textpage(page)
                try:
                    pages.append(textpage.get_text_range())
                finally:
                    textpage.close()
            finally:
                page.close()
    return " ".join(pages)


def warning(drafts, draft):
    """Files of this draft with such text: an id for exactly these files, and the quotes."""
    found, marks = [], []
    folder = drafts.folder(draft["id"]) / "files"
    for file in draft["files"]:
        path = folder / file["name"]
        if draft.get("intake_receipts", {}).get(file["id"]):
            path = folder / "unlocked" / file["name"]
        text = ""
        if path.suffix.lower() == ".pdf":
            try:
                text = printed(path)
            except (OSError, pdfium.PdfiumError):
                pass  # The agent's own reading of this file fails the same way.
        quote = find(file["original_name"]) or find(text)
        if quote:
            found.append(dict(name=file["original_name"], quote=quote))
            marks.append(sha256(path.read_bytes()).hexdigest())
    if not found:
        return None
    return dict(id=sha256("\n".join(marks).encode()).hexdigest(), files=found)


def hold(drafts, draft, now):
    """Ask the owner before an agent reads such a file. True while the item must wait."""
    found = warning(drafts, draft)
    if not found:
        draft.pop("file_warning", None)
        return False
    current = draft.get("file_warning")
    if current and current["id"] == found["id"]:
        if draft["questions"][current["index"]]["answer"] is not None:
            return False
    else:
        draft["file_warning"] = dict(found, index=len(draft["questions"]))
        draft["questions"].append(dict(question=QUESTION, answer=None, asked_at=now))
    draft.update(state="question", waiting=None, proposal=None)
    drafts.put(draft)
    return True
