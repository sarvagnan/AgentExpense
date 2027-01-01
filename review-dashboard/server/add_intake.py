import os

"""Read-only Add interpretation. Recognition never books or starts an agent."""
from contextlib import contextmanager
from copy import deepcopy
from functools import cache
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile
from pypdf import PdfReader
from statements import write_unlocked_pdf
from statement_readers import Registry
from settings import APPLICATION


@cache
def statement_periods(locale):
    vocabulary = json.loads((APPLICATION / "schema/recurring-locales.json").read_text())
    language = (locale or "en").split("-")[0]
    return {
        *vocabulary["en"]["months"],
        *vocabulary.get(language, {}).get("months", []),
        "this month",
        "last month",
    }


def is_statement_period(text, locale):
    return bool(re.fullmatch(r"\d{4}-\d{2}", text)) or re.sub(
        r" \d{4}$", "", text
    ) in statement_periods(locale)


def word_statement(text, metadata, locale="en"):
    low = " ".join(text.casefold().split()).strip(" .!?")
    candidates = []
    names = {"bank", "card", "account", "bank card", "credit card"}
    matched_names = set()
    for account, meta in metadata.items():
        if meta.get("kind") not in ("bank", "card"):
            continue
        aliases = {
            n.casefold()
            for n in [
                meta.get("label") or account.split(":")[-1],
                *(meta.get("aliases") or []),
            ]
            if n and n.casefold() not in names
        }
        matched = {
            n for n in aliases if re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", low)
        }
        if matched:
            candidates.append(account)
            matched_names.update(matched)
    # An explicit request can name a period. A month or account mention
    # elsewhere is never enough to turn ordinary words into a statement.
    cue = re.search(r"\bstatements?\b", low)
    kind = "expense"
    if cue:
        before = low[: cue.start()].strip()
        after = low[cue.end() :].strip()
        subject = re.sub(
            r"^(?:(?:please )?(?:read|import|upload|reconcile)(?: |$))?"
            r"(?:(?:my|the|a)(?: |$))?",
            "",
            before,
        )
        explicit = not subject or subject in names or subject in matched_names
        if explicit and (
            not after or is_statement_period(after.removeprefix("for "), locale)
        ):
            kind = "statement"
        else:
            kind = "ambiguous"
    return dict(kind=kind, account=candidates[0] if len(candidates) == 1 else None)


def words_have_amount(text, metadata):
    """Whether words beside a statement file can be a payment of their own.

    Account names and numbers, years, dates and lengths of time are about the file.
    """
    low = text.casefold()
    for account, meta in metadata.items():
        if meta.get("kind") not in ("bank", "card"):
            continue
        for name in (
            meta.get("label"),
            account.split(":")[-1],
            (meta.get("statement") or {}).get("identifier"),
            *(meta.get("aliases") or []),
        ):
            if name:
                low = re.sub(
                    r"(?<!\w)" + re.escape(name.casefold()) + r"(?!\w)", " ", low
                )
    for about_time in (
        r"(?<!\w)\d{4}-\d{2}(?:-\d{2})?(?!\w)",
        r"(?<!\w)\d{1,2}([/.-])\d{1,2}\1(?:\d{2}|\d{4})(?!\w)",
        r"(?<!\w)\d{1,2}(?:st|nd|rd|th)(?!\w)",
        r"(?<!\w)\d{1,2} (?:days?|weeks?|months?|quarters?|years?)(?!\w)",
        r"(?<!\w)(?:q[1-4]|(?:fy ?)?(?:19|20)\d{2}(?:-\d{2})?)(?!\w)",
    ):
        low = re.sub(about_time, " ", low)
    return bool(re.search(r"\d", low))


def validate_payment_files(settings, drafts, draft, body=None):
    hashes = {}
    files = (
        interpret(settings, drafts, draft, payment_hashes=hashes)["files"]
        if draft["files"]
        else []
    )
    if any(f["locked"] for f in files):
        raise ValueError(
            "A locked PDF cannot use the usual payment shortcut. Choose Continue and enter its password."
        )
    if any(f["recognised_statement"] for f in files):
        raise ValueError(
            "Open the attachment in Add and check whether it is a statement before saving this payment"
        )
    # Legacy payments already have a settled choice. Recheck their files for
    # statements without using today's wording to choose a different route.
    if body is not None and (files or "file_kinds" in body):
        settled = {f["id"]: f["kind"] for f in files}
        if any(kind != "receipt" for kind in settled.values()):
            raise ValueError("Check the attachment choices before saving this payment")
        if body.get("file_kinds") != settled:
            raise ValueError(
                "The attachments changed. Check them before saving this payment"
            )
    return hashes


@contextmanager
def unlock_receipts(drafts, draft, passwords):
    if not isinstance(passwords, dict):
        raise ValueError("Enter the attachment passwords")
    unlocked = drafts.unlocked_folder(draft)
    created = []
    try:
        for file in drafts.locked_receipts(draft):
            password = passwords.get(file["id"], "")
            if not isinstance(password, str) or not password or len(password) > 1000:
                raise ValueError(
                    f"Enter the password again for {file['original_name']}."
                )
            reader = PdfReader(unlocked.parent / file["name"])
            if not reader.decrypt(password):
                raise ValueError("That password didn’t open the file. Try again.")
            unlocked.mkdir(mode=0o700, exist_ok=True)
            target = unlocked / file["name"]
            write_unlocked_pdf(reader, target)
            created.append(target)
        yield
    except BaseException:
        for target in created:
            target.unlink(missing_ok=True)
        raise


def interpret(
    settings,
    drafts,
    draft,
    choices=None,
    passwords=None,
    *,
    payment_hashes=None,
    words_context=None,
):
    choices = draft.get("file_choices", {}) if choices is None else choices
    passwords = passwords or {}
    if words_context is None:
        root = settings.ledger
        from read_cache import committed_inputs

        documents = committed_inputs(root, ["data/accounts.json", "ledger.json"])[1]
        manifest = documents[root / "ledger.json"]
        metadata = documents[root / "data/accounts.json"]["accounts"]
        locale = manifest.get("locale", "en")
    else:
        metadata, locale = words_context
    words = word_statement(draft["text"], metadata, locale)
    has_image = any(f["media_type"].startswith("image/") for f in draft["files"])
    registry = Registry(settings.ledger)
    results = []
    for file in draft["files"]:
        choice = choices.get(file["id"], {})
        if not isinstance(choice, dict):
            raise ValueError("Invalid file choice")
        path = drafts.folder(draft["id"]) / "files" / file["name"]
        if path.is_symlink() or not path.is_file():
            raise ValueError("Attachment is unavailable")
        suffix = path.suffix.lower()
        result = dict(
            id=file["id"],
            name=file["original_name"],
            kind="receipt",
            account=choice.get("account") or words["account"],
            locked=False,
            checks=[],
            can_choose_kind=suffix == ".pdf",
        )
        with tempfile.TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"),
            prefix="expense-add-recognise-",
        ) as temporary:
            source = path
            if payment_hashes is not None:
                # Reader recognition and the accepted hash must see the same bytes.
                contents = path.read_bytes()
                payment_hashes[file["id"]] = sha256(contents).hexdigest()
                if (
                    any(
                        suffix in reader.extensions
                        for reader in registry.readers.values()
                    )
                    or suffix == ".pdf"
                ):
                    source = Path(temporary) / path.name
                    source.write_bytes(contents)
            if suffix == ".pdf":
                reader = PdfReader(source)
                if reader.is_encrypted and not reader.decrypt(""):
                    result["password_required"] = True
                    result["locked"] = True
                    password = passwords.get(file["id"], "")
                    if password:
                        if not isinstance(password, str) or len(password) > 1000:
                            raise ValueError("Enter the file password")
                        if not reader.decrypt(password):
                            result.update(
                                error="That password didn’t open the file. Try again.",
                                password_error=True,
                            )
                        else:
                            result["locked"] = False
                            source = Path(temporary) / "unlocked.pdf"
                            write_unlocked_pdf(reader, source)
            hits = (
                [
                    (r, r.recognise(source))
                    for r in registry.readers.values()
                    if suffix in r.extensions
                ]
                if not result["locked"]
                else []
            )
            hits = sorted(
                [
                    (r, recognition)
                    for r, recognition in hits
                    if recognition["confidence"] > 0
                ],
                key=lambda x: x[1]["confidence"],
                reverse=True,
            )
            # Generic extension recognition is usable only with an account's
            # existing column mapping. A broken configured mapping still stops.
            hits = [
                (r, h)
                for r, h in hits
                if r.id not in ("generic-csv", "generic-sheet")
                or any(
                    (m.get("statement") or {}).get("reader") == r.id
                    and ((m.get("statement") or {}).get("options") or {}).get("columns")
                    for a, m in metadata.items()
                    if not result["account"] or a == result["account"]
                )
            ]
            hits = [
                (r, h)
                for r, h in hits
                if not r.personal
                or any(
                    (m.get("statement") or {}).get("reader") == r.id
                    for m in metadata.values()
                )
            ]
            recognised = hits[0][0] if hits else None
            result["recognised_statement"] = recognised is not None
            kind = choice.get("kind")
            if kind not in (None, "statement", "receipt"):
                raise ValueError("Choose Statement or Receipt")
            if kind == "statement" and suffix not in (".pdf", ".csv", ".xlsx", ".xls"):
                raise ValueError("Choose a PDF or table file for a statement")
            if kind == "receipt" and suffix in (".csv", ".xlsx", ".xls"):
                raise ValueError(
                    "CSV and spreadsheet files are statements. Choose their statement account."
                )
            result["kind"] = kind or (
                "statement"
                if recognised
                or suffix in (".csv", ".xlsx", ".xls")
                or (suffix == ".pdf" and not has_image and words["kind"] == "statement")
                else "ambiguous"
                if suffix == ".pdf" and words["kind"] != "expense"
                else "receipt"
            )
            if result["kind"] == "ambiguous":
                result["explicit_choice_required"] = (
                    has_image and words["kind"] == "statement"
                )
            if payment_hashes is not None or result["kind"] != "statement":
                results.append(result)
                continue
            if recognised:
                result.update(
                    reader=recognised.id,
                    reader_name=recognised.name,
                    builtin=not recognised.personal,
                )
                candidates = [
                    a
                    for a, m in metadata.items()
                    if m.get("kind") in recognised.kinds
                    and (m.get("statement") or {}).get("reader") == recognised.id
                ]
                account = result["account"]
                parsed = None
                # A single cheap recognition result can belong to several account
                # mappings. Printed identifiers/currency disambiguate a preview.
                parsed_candidates = []
                for candidate in candidates:
                    meta = deepcopy(metadata[candidate])
                    try:
                        statement = recognised.read(source, meta)
                        parsed_candidates.append((candidate, statement))
                    except (ValueError, KeyError, TypeError, OSError):
                        pass
                if len(parsed_candidates) > 1:
                    identified = [
                        pair
                        for pair in parsed_candidates
                        if pair[1].get("identifier", pair[1].get("card_last4"))
                        == (metadata[pair[0]].get("statement") or {}).get("identifier")
                        and pair[1].get("identifier", pair[1].get("card_last4"))
                    ]
                    if len(identified) == 1:
                        parsed_candidates = identified
                    elif account:
                        parsed_candidates = [
                            pair for pair in parsed_candidates if pair[0] == account
                        ]
                if len(parsed_candidates) == 1:
                    source_account, parsed = parsed_candidates[0]
                    result["source_account"] = source_account
                    account = account or source_account
                elif not account and len(candidates) == 1:
                    account = candidates[0]
                if account and account not in metadata:
                    raise ValueError("Choose a declared statement account")
                result["account"] = account
                if parsed:
                    result.update(
                        currency=parsed.get("currency")
                        or metadata[source_account]["currency"],
                        start=parsed["periodStart"],
                        end=parsed["periodEnd"],
                    )
                    result["checks"] = parsed.get("declaredChecks", [])
                else:
                    # PDF headers still expose period/currency when its account
                    # identifier or the row mapping prevents a complete preview.
                    if suffix == ".pdf" and recognised.id == "example-card-pdf":
                        from statement_pdf import (
                            extract_text,
                            printed_currency,
                            parse_text,
                            card_identifier,
                        )

                        text = extract_text(source)
                        result["currency"] = printed_currency(text)
                        try:
                            parsed = parse_text(text)
                            result.update(
                                start=parsed["periodStart"], end=parsed["periodEnd"]
                            )
                        except ValueError:
                            pass
                        if not account:
                            try:
                                identifier = card_identifier(text)
                            except ValueError:
                                identifier = None
                            matching = [
                                a
                                for a, m in metadata.items()
                                if identifier
                                and (m.get("statement") or {}).get("identifier")
                                == identifier
                            ]
                            if len(matching) == 1:
                                account = matching[0]
                                result["account"] = account
                    if account:
                        result["source_account"] = account
                    result["checks"] = ["printed_totals"]
                result["candidates"] = candidates
            else:
                result.update(builtin=False, checks=["source_values", "printed_totals"])
            account = result["account"]
            currency = result.get("currency")
            if account:
                if account not in metadata or metadata[account].get("kind") not in (
                    "bank",
                    "card",
                ):
                    raise ValueError("Choose a bank or card account")
                result["account_label"] = (
                    metadata[account].get("label") or account.split(":")[-1]
                )
                result["account_currency"] = metadata[account]["currency"]
            staged = choice.get("new_account")
            if staged:
                if (
                    not isinstance(staged, dict)
                    or staged.get("kind") not in ("bank", "card")
                    or not isinstance(staged.get("name"), str)
                    or not staged["name"].strip()
                    or ":" in staged["name"]
                    or len(staged["name"]) > 100
                    or not currency
                ):
                    raise ValueError("Enter a name and kind for the new account")
                result["new_account"] = dict(
                    kind=staged["kind"], name=staged["name"].strip(), currency=currency
                )
            result["mismatch"] = bool(
                currency
                and account
                and currency != metadata[account]["currency"]
                and not staged
            )
            results.append(result)
    account = words["account"]
    text = " ".join(draft["text"].casefold().split()).strip(" .!?")
    statement_context = False
    if account and any(f["kind"] == "statement" for f in results):
        # An account and period can describe a reader-confirmed file without
        # turning an unfamiliar PDF into a statement or creating an expense.
        meta = metadata[account]
        statement_context = any(
            text.startswith(name.casefold() + " ")
            and is_statement_period(text[len(name.casefold()) + 1 :], locale)
            for name in [
                meta.get("label") or account.split(":")[-1],
                *(meta.get("aliases") or []),
            ]
        )
    # With only statements attached, words without an amount are about them.
    statements_only = bool(results) and all(f["kind"] == "statement" for f in results)
    return dict(
        words=words,
        files=results,
        expense_words=bool(text)
        and words["kind"] == "expense"
        and not statement_context
        and (not statements_only or words_have_amount(draft["text"], metadata)),
    )
