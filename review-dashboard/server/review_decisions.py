"""Checked weekly-review suggestions and owner decisions."""

from collections import OrderedDict
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import TypeVar, cast
import json
import re
import secrets
from urllib.parse import quote, urlencode

from audit_changes import HistoryUnavailable, identity, unrecorded
from corrections import wire_entry
from jsonschema import Draft202012Validator
from ledger_lock import ledger_lock
from ledger_writer import revision as committed_revision
from read_cache import main_commit
from replacements import entry_hash, safe_evidence
from rules_service import EDIT_FIELDS, digest, ignored_entries, prepare_edit
from store import entries, load
from transactions import LedgerBusy, Transaction, reject_invisible

import answers
import audit


QUESTION = {"kind": "question-only"}
REFRESH_EDIT = "Prepare a checked edit from the existing evidence and my previous answers. Ask only if a fact is missing."
STALE = "Suggestion is out of date"
REFUSALS = (ValueError, TypeError, KeyError, OSError, ArithmeticError, StopIteration)
CHOICE_LENGTH = 60
ID_PROSE = r"\b(?:[a-f0-9]{16,64}|[k-z]{32}|(?=[a-f0-9]*[0-9])(?=[a-f0-9]*[a-f])[a-f0-9]{7,15})\b"
FIELD_PATH = r"\b[a-z][\w-]*(?:\.[a-z][\w-]*)+\b"
LEDGER_PATH = r"\b(?:Bills|data)/|\b[\w-]+\.jsonl?\b"
INTERNAL_PROSE = (
    (LEDGER_PATH, "ledger file names or paths"),
    (FIELD_PATH, "field paths"),
    (
        r"""["'][\w-]+["']\s*:|\b(?:[a-z]+(?:_[a-z]+)+|order-id|original-amount|anchor-day|new-accounts)\b""",
        "JSON keys",
    ),
    (ID_PROSE, "record or change IDs"),
)


class OwnerProseError(ValueError):
    """A finding or reply needs to be rewritten in the owner's language."""


def check_owner_prose(field, text, *, references=()):
    if field == "decide" and text.count("?") != 1:
        raise OwnerProseError("decide must ask one question")
    if field == "text" and text.count("?") > 1:
        raise OwnerProseError("text can ask at most one question")
    if field == "choices" and len(text) > CHOICE_LENGTH:
        raise OwnerProseError(
            f"choices must be at most {CHOICE_LENGTH} characters each"
        )
    for pattern, constraint in INTERNAL_PROSE:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            message = f"{field} must use owner language without {constraint}"
            if pattern == ID_PROSE and match[0].casefold() in references:
                continue
            raise OwnerProseError(f"{message} (character {match.start() + 1})")


def repair_review_text(field, text, references, feedback, limit):
    """After a refused rewrite, omit blocked tokens only from non-actionable prose."""
    if not feedback.startswith(
        (
            f"{field} must use owner language without field paths",
            f"{field} must use owner language without record or change IDs",
        )
    ) or re.search(LEDGER_PATH, text, re.I):
        return text
    labels = {
        "references.order-id": "the order number",
        "references.reference": "the payment reference",
        "original-amount.amount": "the original amount",
        "original-amount.currency": "the original currency",
    }
    cleaned = re.sub(
        FIELD_PATH,
        lambda m: labels.get(m[0].casefold(), "[name omitted]"),
        text,
        flags=re.I,
    )
    cleaned = re.sub(
        ID_PROSE,
        lambda m: m[0] if m[0].casefold() in references else "[ID omitted]",
        cleaned,
        flags=re.I,
    )
    # A bare request to check an omitted name conveys no decision. Leave it
    # to the ordinary refusal path rather than publishing an empty instruction.
    if cleaned != text:
        remaining = re.sub(r"\[(?:ID|name) omitted\]", "", cleaned)
        if len(re.findall(r"\w+", remaining)) < 3:
            return text
    return cleaned if len(cleaned) <= limit else text


def check_review_note(field, text, *, references=()):
    """Internal notes keep technical terms, but cannot expose IDs or ledger paths."""
    for pattern, constraint in (
        (r"\b(?:Bills|data)/", "ledger file paths"),
        (ID_PROSE, "record or change IDs"),
    ):
        for match in re.finditer(pattern, text, re.IGNORECASE):
            if pattern == ID_PROSE and match[0].casefold() in references:
                continue
            raise OwnerProseError(
                f"{field} must not contain {constraint} (character {match.start() + 1})"
            )


def review_feedback(error):
    """A rewording hint belongs only in the next reviewer prompt."""
    if "without field paths" in error:
        return error + (
            " Avoid dotted names, including filenames and web addresses. "
            "Describe documents by type and date. Say order number or payment "
            "reference instead of quoting a field name."
        )
    return error + (
        " Please describe the expense by date, payee and amount."
        if "record or change IDs" in error
        else ""
    )


_Diagnostic = TypeVar("_Diagnostic")


def safe_review_diagnostics(value: _Diagnostic) -> _Diagnostic:
    """Remove legacy quoted rejects and retry-only hints on both reads and saves."""
    if isinstance(value, dict):
        return cast(
            _Diagnostic,
            {
                key: (
                    re.sub(
                        r"^(\w+ must (?:use owner language without|not contain) "
                        r"(?:record or change IDs|ledger file paths|ledger file names or paths|"
                        r"field paths|JSON keys|internal ledger terms)) \(\".*$",
                        r"\1",
                        child,
                    )
                    if key in ("error", "validation_error") and isinstance(child, str)
                    else safe_review_diagnostics(child)
                )
                for key, child in value.items()
            },
        )
    if isinstance(value, list):
        return cast(_Diagnostic, [safe_review_diagnostics(child) for child in value])
    return value


_published_cache = OrderedDict()
_published_lock = Lock()


def _remember_published(root, revision, rows):
    key = (Path(root).resolve(), revision)
    with _published_lock:
        _published_cache[key] = rows
        _published_cache.move_to_end(key)
        while len(_published_cache) > 8:
            _published_cache.popitem(last=False)
    return rows


def published(root, revision):
    from review_lookup import committed_snapshot

    key = (Path(root).resolve(), revision)
    with _published_lock:
        cached = _published_cache.get(key)
        if cached is not None:
            _published_cache.move_to_end(key)
            return cached
    with TemporaryDirectory() as work:
        rows = audit.records(
            committed_snapshot(root, Path(work), revision, audit_only=True)
        )
    return _remember_published(root, revision, rows)


def latest_published(root):
    """The current revision and its audit rows, also while another thread saves."""
    from format3_store import at_latest

    def read():
        revision = committed_revision(root)
        return revision, published(root, revision)

    return at_latest(read)


def owner_answer(row):
    """A request to explain or retry does not replace a decision."""
    if row.get("actor") != "user":
        return None
    text = row.get("text", "")
    if text in (REFRESH_EDIT, "Please explain this finding.") or (
        row.get("request_hash")
        == digest([row["review_issue_id"], "explain", text, None])
    ):
        return None
    return text


def explicit_answer(row):
    """Only a saved Answer request may authorize a no-change resolution."""
    return bool(owner_answer(row)) and row.get("request_hash") == digest(
        [row["review_issue_id"], "answer", row["text"], row.get("draft_id")]
    )


def recent_exchange(rows):
    """Keep the last answer and its evidence available across retries and carry-overs."""
    if len(rows) <= 6:
        return rows
    protected = set()
    for select in (
        lambda r: r.get("actor") == "user",
        owner_answer,
        lambda r: r.get("actor") == "user" and r.get("message_evidence"),
    ):
        for index in reversed(range(len(rows))):
            if select(rows[index]):
                protected.add(index)
                break
    for index in reversed(range(len(rows))):
        if len(protected) == 6:
            break
        protected.add(index)
    return [rows[index] for index in sorted(protected)]


def reply_proposal(row):
    """Treat old and new promises of a missing edit as a recoverable refusal."""
    suggestion = row.get("suggestion") or QUESTION
    if (
        suggestion == QUESTION
        and row.get("actor") != "user"
        and re.search(
            r"\b(?:(?:edit|correction|change|suggestion) is ready|"
            r"i(?:['’]ve| have)? (?:prepared|staged) (?:a|an|the|this) (?:edit|correction|change|suggestion)|"
            r"(?:click|press|select|tap|choose) [“\"‘']?(?:apply|approve))\b",
            row.get("text", ""),
            re.I,
        )
    ):
        return dict(QUESTION, reason="The reply did not include an edit.")
    return suggestion


def review_resolutions(rows):
    """Map findings and proposals to the audit row that settled each one."""
    closed = {
        identity: row["id"]
        for row in rows
        if row["kind"] in ("review-resolution", "correction", "rule")
        for identity in (row.get("review_issue_id"), row.get("review_proposal_id"))
        if identity
    }
    # A verified reviewer reply is itself the audit record. It is never a
    # user Keep operation. Legacy messages, explanations and detached replies
    # cannot close a finding.
    latest = {}
    for row in rows:
        if row["kind"] != "review-message":
            continue
        issue = row["review_issue_id"]
        previous = latest.get(issue)
        if (
            row.get("actor") == "reviewer"
            and row.get("suggestion")
            == {"kind": "question-only", "outcome": "confirmed"}
            and previous
            and row.get("reply_to") == previous["id"]
            and explicit_answer(previous)
        ):
            closed[issue] = row["id"]
        latest[issue] = row
    return closed


def open_issues(rows):
    closed = review_resolutions(rows)
    # A new conversation turn supersedes the previous proposal, even when
    # the latest reviewer reply has no edit. Never save an older answer.
    updated = {
        row["review_issue_id"]: reply_proposal(row)
        for row in rows
        if row["kind"] == "review-message"
    }
    return {
        row["id"]: {**row, "suggestion": updated[row["id"]]}
        if row["id"] in updated
        else row
        for row in rows
        if row["kind"] == "review"
        and row["verdict"] == "issue"
        and row["id"] not in closed
    }


def display_evidence(files, base):
    return [
        dict(file, href=base + "bills/" + quote(file["path"][len("Bills/") :]))
        if file["path"].startswith("Bills/")
        else file
        for file in files
    ]


def source_title(row):
    return (
        row.get("description")
        or (row.get("result") or {}).get("description")
        or (row.get("after") or {}).get("description")
        or row.get("text")
    )


def display_event(row, base):
    if row["kind"] == "review-message":
        return dict(
            row,
            message_evidence=display_evidence(row.get("message_evidence", []), base),
        )
    if row["kind"] in ("review-resolution", "correction", "rule"):
        return dict(
            row,
            title=source_title(row),
            source_href=base + "api/review/sources/" + row["id"],
        )
    return row


def issue_history(rows, issues, offset=0, limit=20, *, base=None):
    history = [
        r for r in rows if r["kind"] != "review" and r.get("review_issue_id") in issues
    ]
    end = offset + limit
    page = history[offset:end]
    return dict(
        items=[display_event(row, base) for row in page] if base else page,
        next_offset=end if end < len(history) else None,
    )


def entry_issues(rows):
    issues, by_id = {}, {r["id"]: r for r in rows}
    for r in rows:
        if r["kind"] == "review" and r["verdict"] == "issue":
            related = (
                {r["entry_id"]}
                if r.get("entry_id")
                else context_entries(by_id.get(r["line_id"], {}))
            )
            for entry in related:
                issues.setdefault(entry, set()).add(r["id"])
    return issues


# Only an explicit status decision can offer a status-only reversal. This does
# not try to infer a date, merchant, or accounting intention from ordinary prose.
PENDING_REQUEST = re.compile(
    r"\breopen\b|\b(?:mark|make|set|put|return|move|keep|leave|change)"
    r"(?:\s+(?:this|the|it|payment|entry|expense|charge|item|back|as|to|into)){0,5}"
    r"\s+pending\b|\b(?:marked|made|set|be|remain|stay)\s+(?:as\s+)?pending\b",
    re.IGNORECASE,
)
CONFLICT = "The proposed change does not match the question and choices."


def suggestion_question(rows, issue):
    """A replacement in a follow-up belongs to that reply, not the old question."""
    for row in reversed(rows):
        if (
            row.get("review_issue_id") == issue.get("id")
            and row["kind"] == "review-message"
            and "suggestion" in row
        ):
            return dict(text=row.get("text", ""))
    return issue


def conflicting_suggestion(question, suggestion, baseline=None):
    """A confirmed-to-pending reversal alone must be an explicit owner decision.

    Compare checked forms, not an approximation reconstructed from prose. Other
    financial/description changes and already-pending entries keep their normal
    validation. Legacy saved suggestions are checked against the current baseline
    at display, open and save time, without rewriting their audit records.
    """
    if suggestion.get("kind") != "entry" or baseline is None:
        return False
    proposed = suggestion.get("form", {}).get("entry", {})
    original = baseline["entry"]
    if (original["status"], proposed.get("status")) != ("confirmed", "pending"):
        return False
    if {k: v for k, v in proposed.items() if k != "status"} != {
        k: v for k, v in original.items() if k != "status"
    }:
        return False
    if suggestion["form"].get("new-accounts", []) != baseline.get("new-accounts", []):
        return False
    prompt = question.get("decide", question.get("text", ""))
    if not PENDING_REQUEST.search(prompt):
        return True
    choices = question.get("choices") or []
    return bool(
        choices
        and not any(PENDING_REQUEST.search(choice) for choice in choices)
        and {choice.lower().strip() for choice in choices} != {"yes", "no"}
    )


def choice_id(first, second):
    # The second ID includes a random nonce. Bind both checked forms to the
    # single suggestion ID retained by the existing audit format.
    return digest([{k: v for k, v in first.items() if k != "id"}, second])[:32]


def store_choices(root, first, second):
    from weekly_review_batch import save

    key = choice_id(first, second)
    folder = root / "drafts/weekly-review/choices"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    save(folder / (key + ".json"), second)
    return dict(first, id=key)


def prune_choices(root, rows):
    """Drop published alternatives once closed or superseded. Keep in-flight work."""
    folder = root / "drafts/weekly-review/choices"
    if not folder.is_dir():
        return
    published_ids = {
        (row.get("suggestion") or {}).get("id")
        for row in rows
        if row["kind"] in ("review", "review-message")
    }
    live = {
        (row.get("suggestion") or {}).get("id") for row in open_issues(rows).values()
    }
    obsolete = published_ids - live
    for path in folder.glob("*.json"):
        if path.stem in obsolete:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue


def second_choice(root, first):
    """A missing or changed draft can never authorize an alternative."""
    if root is None or first["kind"] == "question-only":
        return None
    key = first["id"]
    if not re.fullmatch("[0-9a-f]{32}", key):
        return None
    path = root / "drafts/weekly-review/choices" / (key + ".json")
    try:
        second = json.loads(path.read_text())
        if (
            isinstance(second, dict)
            and choice_id(first, second) == key
            and all(second[k] == first[k] for k in ("kind", "version", "target"))
        ):
            return second
    except (OSError, ValueError, KeyError, RecursionError):
        pass
    return None


def changed_evidence(rows, issues):
    """Index the audit once for the whole Queue. A reply replaces the proposal."""
    from review_followup import evidence_state

    positions = {row["id"]: i for i, row in enumerate(rows)}
    return {
        key
        for key, (reply, sources) in evidence_state(rows, issues).items()
        if any(
            source and positions[source] > positions[reply or key] for source in sources
        )
    }


def current_suggestion(rows, link, *, kind=None, target=None, baseline=None, root=None):
    issue = open_issues(rows).get(link.get("review_issue_id"), {})
    suggestion = issue.get("suggestion", QUESTION)
    if issue and changed_evidence(rows, {issue["id"]: issue}):
        raise ValueError(STALE)
    if suggestion.get("id") != link.get("review_suggestion_id"):
        suggestion = second_choice(root, suggestion) or QUESTION
    if conflicting_suggestion(suggestion_question(rows, issue), suggestion, baseline):
        raise ValueError(STALE)
    if (
        suggestion["kind"] == "question-only"
        or suggestion["id"] != link.get("review_suggestion_id")
        or kind is not None
        and (suggestion["kind"], suggestion["target"]) != (kind, target)
    ):
        raise ValueError(STALE)
    return suggestion


def open_suggestion(
    settings, link, *, kind=None, target=None, export=False, choice_root=None
):
    """`export`: settings name a format 3 committed export, read as it is."""
    root = settings.ledger
    rows = audit.records(root) if export else published(root, main_commit(root))
    suggestion = current_suggestion(
        rows,
        link,
        kind=kind,
        target=target,
        root=choice_root or root,
    )
    try:
        version, baseline = preview(
            settings, suggestion["kind"], suggestion["target"], suggestion["form"]
        )
    except REFUSALS:
        raise ValueError(STALE) from None
    if version != suggestion["version"]:
        raise ValueError(STALE)
    issue = open_issues(rows).get(link.get("review_issue_id"), {})
    if conflicting_suggestion(suggestion_question(rows, issue), suggestion, baseline):
        raise ValueError(STALE)
    return {**suggestion, "baseline": baseline}


def save_link(
    rows, body, kind, target, version, form, *, extras=False, baseline=None, root=None
):
    link = {
        key: body[key]
        for key in ("review_issue_id", "review_suggestion_id")
        if key in body
    }
    if link:
        suggestion = current_suggestion(
            rows, link, kind=kind, target=target, baseline=baseline, root=root
        )
        if version != suggestion["version"] or body.get("version") != version:
            raise ValueError(STALE)
        link["review_suggestion_edited"] = extras or form != suggestion["form"]
    if "review_direct" in body and (
        body["review_direct"] is not True
        or not link
        or link["review_suggestion_edited"]
    ):
        raise ValueError(
            "Direct Apply requires the exact displayed suggestion. Use Edit first to make changes."
        )
    return link


def entry_card_limit(entry, form, baseline, new_accounts):
    proposed = form["entry"]
    if entry["date"] != proposed["date"] and any(
        Path(path).parent == Path("Bills", entry["date"]) for path in entry["evidence"]
    ):
        return "Changing the date can move filed evidence."
    if entry["date"] != proposed["date"]:
        return "Check the payment date and statement period in the editor."
    if [p["account"] for p in proposed["postings"]] != [
        p["account"] for p in baseline["entry"]["postings"]
    ]:
        return "Review the accounts and payment split in the editor."
    if entry["rule"] and (
        new_accounts
        or any(
            proposed.get(k) != baseline["entry"].get(k)
            for k in proposed.keys() | baseline["entry"].keys()
            if k not in {"notes", "references", "original-amount"}
        )
    ):
        return "Check how this change affects the next payment in the editor."
    if proposed["postings"] != baseline["entry"]["postings"] and any(
        p["assert"] or p["notes"] or (p["cost"] or {}).get("per") == "unit"
        for p in entry["postings"]
    ):
        return (
            "Changing these postings can affect their prices, notes, or balance checks."
        )
    if form.get("account-metadata") or any(
        account.startswith(("Assets:", "Liabilities:")) for account in new_accounts
    ):
        return "New account settings need review."
    return None


def rule_card_limit(rule, form):
    if set(form) != EDIT_FIELDS or not isinstance(form["schedule"], dict):
        return "Some rule details need review in the editor."
    if "varies" in (rule["amount"], form["amount"]):
        return "Saving can recalculate the rule’s variable amount."
    if form["date"] != form["schedule"].get("from"):
        return "The schedule can change the rule’s date."
    return None


def targets(source):
    """Target IDs come from typed audit relationships on the issue's source."""
    entry_ids = {
        source.get("entry_id"),
        *source.get("entry_ids", []),
        *(change["id"] for change in source.get("entries", [])),
    }
    if source.get("retention_action") in ("deleted", "restored", "removed-for-good"):
        entry_ids.update(source.get("selected", []))
    rule_ids = {
        source.get("rule_id"),
        *(change["id"] for change in source.get("rule_changes", [])),
        *(change["id"] for change in source.get("rules", [])),
    }
    return entry_ids - {None}, rule_ids - {None}


def manual_edit_only(source):
    """Nested confirmations give context, never permission to propose a change."""
    return source.get("kind") == "review-action" and not any(targets(source))


def context_entries(source):
    """A single confirmation belongs on its expense card, without granting edits."""
    entry_ids, _ = targets(source)
    if source.get("kind") == "review-action" and not entry_ids:
        nested = {change["entry_id"] for change in source.get("changes", [])}
        if len(nested) == 1:
            return nested
    return entry_ids


def issue_target(source, suggestion):
    entry_ids, rule_ids = targets(source)
    if not entry_ids:
        entry_ids = context_entries(source)
    for kind, identities in [("entry", entry_ids), ("rule", rule_ids)]:
        if (
            suggestion["kind"].removesuffix("-choices") == kind
            and suggestion["target"] in identities
        ):
            return kind, suggestion["target"]
        if len(identities) == 1:
            return kind, next(iter(identities))
        if identities:
            return None
    return None


def preview(settings, kind, target, form, *, check_source=safe_evidence):
    root = settings.ledger
    documents = load(root)
    if kind == "entry":
        entry = next(e for e in entries(documents) if e["id"] == target)
        version = entry_hash(entry)
        draft = dict(
            id=target,
            files=[],
            hand_form=form,
            correction=dict(entry_id=target, version=version),
        )
        Transaction(settings, None, draft, journal=root / "unused").prepare(
            form, person=True, check_source=check_source
        )
        return version, wire_entry(settings, entry)
    rule = next(
        r
        for r in documents[root / "data/forecast.json"]
        if r["id"] == target and r["lifecycle"] != "removed"
    )
    baseline = {k: deepcopy(rule[k]) for k in EDIT_FIELDS}
    version = digest(rule)
    ignored = ignored_entries(audit.records(root))
    prepare_edit(
        documents,
        root,
        rule,
        form,
        [e for e in entries(documents) if e["id"] not in ignored],
        documents[root / "data/accounts.json"]["accounts"],
    )
    if (
        rule["amount"] == "varies"
        and "postings" in form
        and any(
            Decimal(offered["amount"]) != Decimal(saved["amount"])
            for offered, saved in zip(form["postings"], rule["postings"], strict=True)
        )
    ):
        raise ValueError(VARIABLE_ESTIMATE)
    return version, baseline


VARIABLE_ESTIMATE = "Saving recalculates this estimate from payment history. Use the calculated amount or ask about the payment history."


def frozen_preview(settings, review, suggestion, form):
    from format3_review import activated
    from review_lookup import evidence_path, git

    def committed_source(root, path):
        if activated(review.root):  # Format 3: the grant's export, no git trees.
            try:
                review.source(path, None)
            except (OSError, ValueError):
                raise ValueError("A saved evidence file is unavailable") from None
            return
        row = git(
            review.root,
            "ls-tree",
            "-z",
            review.grant.revision,
            "--",
            str(evidence_path(path)),
        )
        if not row.startswith((b"100644 blob ", b"100755 blob ")):
            raise ValueError("A saved evidence file is unavailable")

    return preview(
        replace(settings, ledger=review.ledger),
        suggestion["kind"],
        suggestion["target"],
        form,
        check_source=committed_source,
    )


def rule_form_schema(*, keep_limits=False):
    from store_models import Rule, wire_schema

    schema = wire_schema(Rule, keep_limits=keep_limits)
    fields = {key: schema["properties"][key] for key in sorted(EDIT_FIELDS)}
    return dict(
        type="object",
        properties=fields,
        required=list(fields),
        additionalProperties=False,
        **{
            "$defs": {
                key: schema["$defs"][key]
                for key in ("Cost", "Assertion", "Posting", "Schedule")
            }
        },
    )


def invoice_move(baseline, proposal):
    """Label the action only when the displayed move is the entire edit."""
    original = baseline["entry"].get("references") or {}
    value = original.get("reference")
    if not value or value in original["order-id"]:
        return False
    expected = deepcopy(baseline)
    expected["entry"]["references"] = {
        "reference": None,
        "order-id": [*original["order-id"], value],
    }
    return expected == proposal


def confirmation(field, target, purchase, actual, accounts, rows, statements):
    """Build a fact from saved values only. The reviewer cannot supply a label or an edit."""
    from review_checks import available, possible_duplicates, fact_version

    paired = possible_duplicates(actual.values(), statements)
    entry = actual.get(target)
    if not entry or entry["status"] != "confirmed" or target in paired:
        return None
    if field == "repayment":
        if not any(
            e["id"] == purchase
            for e in available(entry, actual, accounts, rows, paired)[:10]
        ):
            return None
        other = actual[purchase]
        note = f"This payment repaid {other['description']} ({other['date']})."
    elif purchase is not None:
        return None
    elif field == "date":
        note = f"The saved payment date is correct ({entry['date']})."
    elif field == "reference" and (
        value := (entry.get("references") or {}).get("reference")
    ):
        note = f"{value} is the payment reference."
    else:
        return None
    if len(note) > 600:
        return None
    return dict(
        field=field,
        target=target,
        purchase=purchase,
        note=note,
        version=fact_version(field, target, purchase, actual),
    )


def check_suggestion(settings, review, item, *, incomplete=None):
    proposal = item["suggestion"]
    kind = proposal["kind"]
    if kind == "confirmation":
        target = proposal["target"]
        if any(handle in review.omitted for handle in item.get("evidence", ())):
            return dict(QUESTION)
        if targets(review.lines[item["line"]])[0] != {target}:
            return dict(QUESTION)
        fact = confirmation(
            proposal["field"],
            target,
            proposal["purchase"],
            review.entries_by_id,
            review.documents[review.ledger / "data/accounts.json"]["accounts"],
            review.audit_rows,
            review.documents[review.ledger / "data/card-statements.json"],
        )
        return dict(QUESTION, confirmation=fact) if fact else dict(QUESTION)
    if kind == "question-only":
        return proposal
    if kind in ("entry-choices", "rule-choices"):
        kind = kind.removesuffix("-choices")
        field = "answer" if kind == "entry" else "form"
        checked = []
        for key in ("first", "second"):
            single = {"kind": kind, "target": proposal["target"], field: proposal[key]}
            choice = check_suggestion(settings, review, dict(item, suggestion=single))
            checked.append(choice)
        refused = [c for c in checked if c["kind"] == "question-only"]
        if refused:
            if incomplete is not None:
                incomplete.append(refused[0].get("reason", "Check both alternatives."))
            return next((c for c in checked if c["kind"] == kind), refused[0])
        first, second = checked
        if first["form"] == second["form"]:
            return first
        try:
            return store_choices(settings.ledger, first, second)
        except OSError:
            return dict(QUESTION, reason="The proposed choices could not be prepared.")
    try:
        entry_ids, rule_ids = targets(review.lines[item["line"]])
        if kind == "entry":
            allowed = entry_ids
            answers.check(proposal["answer"], review.ledger, form=False)
            form = answers.to_form(proposal["answer"], review.ledger)
        else:
            related = (
                e["rule"]["id"]
                for e in entries(review.documents)
                if e["id"] in entry_ids and e["rule"]
            )
            allowed = rule_ids.union(related)
            form = proposal["form"]
            if not Draft202012Validator(rule_form_schema()).is_valid(form):
                raise ValueError("Invalid rule form")
        if proposal["target"] not in allowed:
            return dict(
                QUESTION,
                reason="The proposed edit is outside the source of this question.",
            )
        version, baseline = frozen_preview(settings, review, proposal, form)
        if conflicting_suggestion(item, dict(proposal, form=form), baseline):
            return dict(QUESTION, reason=CONFLICT)
        return dict(
            kind=kind,
            target=proposal["target"],
            form=form,
            version=version,
            id=secrets.token_hex(16),
        )
    except REFUSALS as exc:
        reason = "The proposed entry did not pass the correction checks."
        if kind == "rule":
            reason = (
                VARIABLE_ESTIMATE
                if str(exc) == VARIABLE_ESTIMATE
                else "The proposed rule did not pass the forecast checks."
            )
        elif str(exc) == "attachment-names must have one name per attachment":
            reason = "Keep existing evidence on the entry. Do not include new attachment names."
        elif str(exc) == "A complete ready entry is required":
            reason = "Propose a complete entry ready to save."
        elif str(exc).startswith("This entry belongs to a filed statement."):
            reason = "The filed statement locks the proposed financial changes."
        elif isinstance(path := getattr(exc, "field", None), str):
            # Only server-defined labels may reach a retry or the saved audit record.
            labels = {
                "entry.postings": "amounts, accounts and currencies",
                "entry.date": "date",
                "entry.status": "status",
                "entry.notes": "notes",
                "entry.references": "payment and order numbers",
                "entry.extensions": "extra details",
                "entry.description": "description",
            }
            if label := labels.get(".".join(path.split(".")[:2])):
                reason = f"Check the proposed {label} against the saved entry."
        return dict(QUESTION, reason=reason)


def suggestions_current(settings, review, answer):
    for row in answer["lines"]:
        suggestion = row.get("suggestion", QUESTION)
        if suggestion["kind"] == "question-only":
            continue
        try:
            for choice in (suggestion, second_choice(settings.ledger, suggestion)):
                if choice is None:
                    continue
                version, baseline = frozen_preview(
                    settings, review, choice, choice["form"]
                )
                if (
                    conflicting_suggestion(row, choice, baseline)
                    or version != choice["version"]
                ):
                    return False
        except REFUSALS:
            return False
    return True


@lru_cache(maxsize=4)
def queue(settings, revision):
    from review_lookup import committed_snapshot
    from rules_service import review_proposals

    root = settings.ledger
    with TemporaryDirectory() as work:
        snapshot = committed_snapshot(root, Path(work), revision, audit_only=True)
        rows = audit.records(snapshot)
        _remember_published(root, revision, rows)
        try:
            history = unrecorded(root, rows, snapshot=snapshot, revision=revision)
        except HistoryUnavailable as exc:
            history = [dict(commit="history", reason=str(exc))]
        needs_store = bool(open_issues(rows)) or any(
            row["rule_verdict"] == "propose-removal"
            for row in review_proposals(rows)[0].values()
        )
        if needs_store:
            with TemporaryDirectory() as full_work:
                full_snapshot = committed_snapshot(root, Path(full_work), revision)
                documents = load(full_snapshot)
                return queue_projection(
                    settings, revision, full_snapshot, documents, rows, history
                )
        return queue_projection(settings, revision, snapshot, None, rows, history)


def legacy_receipt_references(rows):
    """Find old untyped readings that actually supplied the payment reference."""

    def reference(entry):
        fields = entry.get("references")
        return fields.get("reference") if isinstance(fields, dict) else None

    untyped = {}
    for row in rows:
        if row["kind"] != "correction":
            continue
        before = reference(row["before"])
        after = reference(row["after"])
        if before == after:
            continue
        untyped.pop(row["entry_id"], None)
        # Older audit rows have a free-form receipt object. Only a list of
        # exact identifiers can establish where a reference came from.
        answer = (row.get("receipt") or {}).get("answer")
        values = answer.get("references") if isinstance(answer, dict) else None
        if (
            not before
            and isinstance(after, str)
            and after
            and isinstance(values, list)
            and after in values
        ):
            untyped[row["entry_id"]] = after
    return untyped


def queue_projection(settings, revision, snapshot, documents, rows, history):
    from review_lookup import entry_statements, evidence_paths, statement_matches
    from rules_service import review_proposals
    from transactions import payment_details

    base = settings.base_path
    by_id = {row["id"]: row for row in rows}
    questions, carried, covered = {}, set(), {}
    answers, replies = {}, {}
    for row in rows:
        if row["kind"] == "review-carry-over":
            questions[row["review_issue_id"]] = row["decide"]
            carried.add(row["review_issue_id"])
        elif row["kind"] == "review-message":
            issue_id = row["review_issue_id"]
            questions.pop(issue_id, None)
            if row["actor"] == "user":
                replies.pop(issue_id, None)
                if answer := owner_answer(row):
                    answers[issue_id] = answer
                elif row.get("message_evidence"):
                    answers.setdefault(issue_id, "Supporting file attached")
            else:
                replies[issue_id] = row["text"]
        elif row.get("verdict") == "covered":
            covered.setdefault(row["review_issue_id"], []).append(row["line_id"])
    if documents is not None:
        rules = {
            r["id"]: r
            for r in documents[snapshot / "data/forecast.json"]
            if r["lifecycle"] != "removed"
        }
        actual = {e["id"]: e for e in entries(documents)}
        accounts = documents[snapshot / "data/accounts.json"]["accounts"]
        statements = documents[snapshot / "data/card-statements.json"]
    else:
        rules, actual, accounts, statements = {}, {}, {}, []

    def describe(suggestion, row, stale_evidence):
        suggested_target = suggestion.get("target")
        if suggestion["kind"] == "entry" and suggested_target in actual:
            entry = actual[suggested_target]
            baseline = wire_entry(settings, entry)
            if conflicting_suggestion(
                suggestion_question(rows, row), suggestion, baseline
            ):
                return dict(QUESTION, reason=CONFLICT)
            else:
                form = suggestion["form"]
                new_accounts = sorted(set(form["new-accounts"]) - accounts.keys())
                return dict(
                    suggestion,
                    baseline=baseline,
                    outdated=stale_evidence
                    or entry_hash(entry) != suggestion["version"],
                    new_accounts=new_accounts,
                    direct_limit=entry_card_limit(entry, form, baseline, new_accounts),
                )
        elif suggestion["kind"] == "rule" and suggested_target in rules:
            rule = rules[suggested_target]
            return dict(
                suggestion,
                baseline={key: rule[key] for key in EDIT_FIELDS},
                outdated=stale_evidence or digest(rule) != suggestion["version"],
                direct_limit=rule_card_limit(rule, suggestion["form"]),
            )
        if suggestion["kind"] != "question-only":
            return dict(suggestion, outdated=True)
        return suggestion

    items = []
    untyped = legacy_receipt_references(rows)
    issues = open_issues(rows)
    stale_sources = changed_evidence(rows, issues)
    for row in issues.values():
        source_id = row["line_id"]
        source = by_id.get(source_id, {"kind": "unknown"})
        _, rule_ids = targets(source)
        entry_ids = context_entries(source)
        links = [
            dict(
                href=base
                + "explorer/?"
                + urlencode(dict(month=actual[i]["date"][:7], entry=i)),
                kind="entry",
                id=i,
                label=actual[i]["description"],
                balance_check=any(p["assert"] for p in actual[i]["postings"]),
            )
            for i in sorted(entry_ids & actual.keys())
        ]
        links.extend(
            dict(
                href=base + "forecast/?section=rules#rule-" + i,
                kind="rule",
                id=i,
                label=rules[i]["description"],
            )
            for i in sorted(rule_ids & rules.keys())
        )
        filed = {
            (s["id"], None): (s, {}) for s in statements if statement_matches(source, s)
        }
        for entry_id in sorted(entry_ids & actual.keys()):
            for summary, members in entry_statements(actual[entry_id], statements):
                for member in members or [{}]:
                    filed[summary["id"], member.get("serial")] = (summary, member)
        for (statement_id, serial), (summary, member) in filed.items():
            citation = member.get("citation") or {}
            label = (
                accounts[summary["account"]].get("label")
                or summary["account"].split(":")[-1]
            )
            place = (
                f"row {citation['row']}"
                if "row" in citation
                else f"page {citation['page']}, line {citation['line']}"
                if "line" in citation
                else f"row {serial}"
                if serial
                else None
            )
            query = dict(filed=summary["end"], account=summary["account"])
            if serial:
                query["statement_row"] = serial
            links.append(
                dict(
                    href=base + "queue/?" + urlencode(query),
                    kind="statement",
                    id=statement_id,
                    label=f"{label} statement · {place}"
                    if place
                    else f"{label} statement",
                )
            )
        if source.get("commit"):
            links.append(
                dict(
                    kind="change",
                    id=source["commit"],
                    href=base + "api/review/sources/" + source_id,
                )
            )
        evidence = row.get(
            "evidence_refs", [dict(path=p) for p in sorted(evidence_paths(source))]
        )
        target = (
            ("entry", row["entry_id"])
            if row.get("entry_id")
            else issue_target(source, by_id[row["id"]].get("suggestion", QUESTION))
        )
        primary = next(
            (link for link in links if (link["kind"], link["id"]) == target), None
        )
        details = {}
        if manual_edit_only(source):
            details["manual_edit_only"] = True
        if primary:
            details["heading"] = primary
            if primary["kind"] == "entry":
                entry = actual[primary["id"]]
                from payment_matches import repayment

                if repayment(entry, accounts):
                    details["can_match_repayment"] = True
                if (
                    entry["id"] in untyped
                    and untyped[entry["id"]]
                    == (entry["references"] or {}).get("reference")
                    and entry["evidence"]
                ):
                    details["legacy_receipt_reference"] = True
                totals, used = payment_details(entry, accounts)
                details["entry"] = dict(
                    date=entry["date"],
                    totals={code: str(value) for code, value in totals.items()},
                    accounts=used,
                )
        suggestion = row.get("suggestion", QUESTION)
        if (
            (fact := suggestion.get("confirmation"))
            and row["id"] not in questions
            and row["id"] not in stale_sources
        ):
            checked = confirmation(
                fact["field"],
                fact["target"],
                fact["purchase"],
                actual,
                accounts,
                rows,
                statements,
            )
            if checked == fact:
                details["confirmation"] = dict(fact, token=digest([row["id"], fact]))
            else:
                details["confirmation_changed"] = True
        other = second_choice(settings.ledger, suggestion)
        stale_evidence = row["id"] in stale_sources
        suggestion = describe(suggestion, row, stale_evidence)
        if (
            not other
            and row["id"] not in questions
            and suggestion["kind"] == "entry"
            and not suggestion.get("outdated")
            and invoice_move(suggestion["baseline"], suggestion["form"])
        ):
            details["invoice_move"] = digest(
                [row["id"], suggestion["id"], suggestion["version"]]
            )
        if other:
            alternative = describe(other, row, stale_evidence)
            if alternative["kind"] == suggestion["kind"] != "question-only":
                details["alternative"] = alternative
        followup_question = (
            suggestion.get("outcome") == "question" and row["id"] not in questions
        )
        items.append(
            dict(
                id=row["id"],
                kind="review-issue",
                time=row["time"],
                note=row["note"],
                title=(primary and primary["label"]) or source_title(source),
                finding_title=row.get("title"),
                points=row.get("points"),
                target=":".join(target) if target else None,
                first_raised=row["time"] if row["id"] in carried else None,
                decide=replies[row["id"]]
                if followup_question
                else questions.get(
                    row["id"], row.get("decide", "Review the cited record.")
                ),
                choices=None
                if row["id"] in questions or row["id"] in answers
                else row.get("choices"),
                remaining_question=followup_question
                or bool(
                    questions.get(row["id"], "").endswith("?")
                    and questions[row["id"]] != row.get("decide")
                ),
                owner_answer=answers.get(row["id"]),
                latest_reply=replies.get(row["id"]),
                suggestion=suggestion,
                evidence=display_evidence(evidence, base),
                links=links,
                source_href=base + "api/review/sources/" + source_id,
                related_sources=[
                    dict(id=i, href=base + "api/review/sources/" + i)
                    for i in covered.get(row["id"], [])
                ],
                **details,
            )
        )
    reviews, _ = review_proposals(rows)
    items.extend(
        dict(
            id=row["id"],
            kind="rule-removal",
            time=row["time"],
            rule_id=rule,
            note=row["reason"],
            title=rules[rule]["description"],
            href=base + "forecast/?section=rules#rule-" + rule,
            source_href=base + "api/review/sources/" + row["id"],
        )
        for rule, row in reviews.items()
        if rule in rules and row["rule_verdict"] == "propose-removal"
    )
    for row in history:
        if row.get("reason"):
            items.append(
                dict(id=row["commit"], kind="history-diagnostic", note=row["reason"])
            )
        else:
            items.append(
                dict(
                    id=row["commit"],
                    kind="missing-actor",
                    decide="Who made this change?",
                    note=row["message"].rstrip(),
                    actors=["user", "agent"],
                )
            )
    # Similar wording is not evidence of the same fix. Offer a joint
    # decision only for identical edits to the same version and sources.
    matches = {}
    for item in items:
        proposal = item.get("suggestion")
        if (
            isinstance(proposal, dict)
            and not item.get("alternative")
            and proposal.get("kind") == "entry"
            and not proposal.get("outdated")
            and not proposal.get("direct_limit")
            and item.get("evidence")
        ):
            matches.setdefault(match_key(proposal, item["evidence"]), []).append(item)
    for group in matches.values():
        if len(group) == 2:
            a, b = group
            a["same_edit"] = b["id"]
            b["same_edit"] = a["id"]
    return dict(
        revision=revision,
        items=items,
        needs_you=len({i.get("target") or i["id"] for i in items}),
    )


def owner_transaction(settings):
    path = settings.ledger / "drafts/weekly-review/owner-transaction.json"
    return Transaction(settings, None, {"id": "review-owner"}, journal=path)


def recover_owner(tx):
    if not tx.journal.exists():
        return
    root = tx.root
    revision = identity(root, "main")["commit"]
    journal = json.loads(tx.journal.read_text())
    pending = {
        json.loads(line)["id"]
        for suffix in journal.get("audit_suffix", {}).values()
        for line in suffix.splitlines()
    }
    if pending and pending <= {row["id"] for row in published(root, revision)}:
        tx.finish_commit()
    else:
        tx.recover_audit(revision)


def owner_records(tx):
    root = tx.root
    recover_owner(tx)
    if not tx.clean(on_main=True):
        raise LedgerBusy("Waiting for a clean ledger before saving the decision")
    tx.journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return audit.records(root)


def match_key(proposal, evidence):
    return digest(
        [
            proposal["target"],
            proposal["version"],
            proposal["form"],
            sorted((file["path"], file.get("revision") or "") for file in evidence),
        ]
    )


def check_covered_edit(rows, issue_id, audit_id):
    """Verify the other half of an owner-selected joint approval under lock."""
    if not audit_id:
        return
    by_id = {row["id"]: row for row in rows}
    saved = by_id.get(audit_id, {})
    original = saved.get("review_issue_id")
    if (
        saved.get("kind") != "correction"
        or not original
        or original == issue_id
        or saved.get("review_suggestion_edited") is not False
    ):
        raise ValueError(STALE)
    first = open_issues(rows[: rows.index(saved)]).get(original, {})
    second = open_issues(rows).get(issue_id, {})
    a, b = first.get("suggestion") or {}, second.get("suggestion") or {}

    def sources(issue):
        from review_lookup import evidence_paths

        return issue.get(
            "evidence_refs",
            [dict(path=p) for p in evidence_paths(by_id[issue["line_id"]])],
        )

    if (
        a.get("kind") != "entry"
        or b.get("kind") != "entry"
        or a["id"] != saved.get("review_suggestion_id")
        or a["target"] != saved.get("entry_id")
        or not sources(first)
        or match_key(a, sources(first)) != match_key(b, sources(second))
        or any(
            saved["entry_id"] in context_entries(r)
            for r in rows[rows.index(saved) + 1 :]
            if r["kind"] in ("change", "correction", "retention", "statement")
        )
    ):
        raise ValueError(STALE)


def check_manual_edit(rows, issue_id, corrected_by):
    if corrected_by is None:
        return
    saved = next((r for r in reversed(rows) if r["id"] == corrected_by), None)
    if not saved or saved["kind"] != "correction" or saved.get("review_issue_id"):
        raise ValueError(STALE)
    index = rows.index(saved)
    entry = saved["entry_id"]
    earlier = rows[:index]
    if issue_id not in entry_issues(earlier).get(
        entry, set()
    ) or issue_id not in open_issues(earlier):
        raise ValueError(STALE)
    for r in rows[index + 1 :]:
        if r.get("review_issue_id") == issue_id or entry in context_entries(r):
            raise ValueError(STALE)


def confirm_note(settings, root, rows, issue, operation, token):
    from store import load_readonly

    saved = next(
        (
            r
            for r in rows
            if r["kind"] == "review-resolution" and r["operation_id"] == operation
        ),
        None,
    )
    before = rows[: rows.index(saved)] if saved else rows
    opened = open_issues(before)
    suggestion = opened.get(issue, {}).get("suggestion", {})
    fact = suggestion.get("confirmation")
    invoice = (
        suggestion.get("kind") == "entry"
        and digest([issue, suggestion["id"], suggestion["version"]]) == token
    )
    latest = next(
        (
            r
            for r in reversed(before)
            if r.get("review_issue_id") == issue
            and r["kind"] in ("review-message", "review-carry-over")
        ),
        None,
    )
    if (
        (not invoice and (not fact or digest([issue, fact]) != token))
        or issue in changed_evidence(before, opened)
        or (latest and latest["kind"] == "review-carry-over")
    ):
        raise ValueError(STALE)
    if invoice:
        if saved:
            return saved["note"]
        from corrections import wire_entry

        documents = load_readonly(root)
        entry = next(
            (e for e in entries(documents) if e["id"] == suggestion["target"]), None
        )
        if (
            not entry
            or entry_hash(entry) != suggestion["version"]
            or not invoice_move(wire_entry(settings, entry), suggestion["form"])
        ):
            raise ValueError(STALE)
        return entry["references"]["reference"] + " is the payment reference."
    if not saved:
        documents = load_readonly(root)
        checked = confirmation(
            fact["field"],
            fact["target"],
            fact["purchase"],
            {e["id"]: e for e in entries(documents)},
            documents[root / "data/accounts.json"]["accounts"],
            rows,
            documents[root / "data/card-statements.json"],
        )
        if checked != fact:
            raise ValueError(STALE)
    return fact["note"]


def keep(
    settings,
    issue_id,
    operation_id,
    note,
    *,
    covered_by=None,
    corrected_by=None,
    confirm=None,
):
    if confirm is not None and (
        note
        or covered_by is not None
        or corrected_by is not None
        or not isinstance(confirm, str)
    ):
        raise ValueError(STALE)
    if not re.fullmatch("[0-9a-f]{32}", operation_id) or len(note) > 2000:
        raise ValueError("Supply an operation ID and a note of up to 2,000 characters")
    reject_invisible(note, allow="\n")
    note = note.strip()
    if corrected_by is not None:
        if (
            note
            or covered_by is not None
            or not isinstance(corrected_by, str)
            or not re.fullmatch("[0-9a-f]{32}", corrected_by)
        ):
            raise ValueError(STALE)
        note = "I checked the corrected entry and this resolves the finding."
    if covered_by is not None:
        if (
            not isinstance(covered_by, str)
            or not re.fullmatch("[0-9a-f]{32}", covered_by)
            or note
        ):
            raise ValueError("Supply the saved correction for this decision")
        note = "The same correction was approved for both findings."
    from review_write import audit_key, plan_review, save_format3

    def checked_note(root, rows):
        if confirm is not None:
            return confirm_note(settings, root, rows, issue_id, operation_id, confirm)
        if note:
            fact = (
                open_issues(rows)
                .get(issue_id, {})
                .get("suggestion", {})
                .get("confirmation")
            )
            if fact and note == fact["note"]:
                raise ValueError(STALE)
        return note

    writer = review_writer(settings)
    if writer.format3:
        with writer.session() as session:
            rows = session.audit_lines()
            # Only a confirmation note reads the ledger's documents.
            note = checked_note(
                session.export() if confirm is not None else settings.ledger, rows
            )
            if not any(
                r["kind"] == "review-resolution"
                and r.get("operation_id") == operation_id
                for r in rows
            ):
                check_covered_edit(rows, issue_id, covered_by)
                check_manual_edit(rows, issue_id, corrected_by)
            return save_format3(
                session,
                dict(action="keep", issue=issue_id, note=note),
                key=digest([issue_id, note]),
                operation=operation_id,
                row=audit.event("review-resolution"),
                actor="user",
                state=lambda: dict(open=issue_id in open_issues(rows)),
                imported=lambda row: (
                    (
                        (row["audit"] or {}).get("review_issue_id"),
                        (row["audit"] or {}).get("note", ""),
                    )
                    == (issue_id, note)
                ),
            )
    tx = owner_transaction(settings)

    with ledger_lock(settings.ledger) as fd:
        rows = owner_records(tx)
        note = checked_note(settings.ledger, rows)
        for row in rows:
            if (
                row["kind"] == "review-resolution"
                and row["operation_id"] == operation_id
            ):
                if (row["review_issue_id"], row.get("note", "")) != (issue_id, note):
                    raise ValueError(
                        "This operation id was used for a different payload"
                    )
                return dict(audit_id=row["id"], replayed=True)
        check_covered_edit(rows, issue_id, covered_by)
        check_manual_edit(rows, issue_id, corrected_by)
        opened = issue_id in open_issues(rows)
        row = audit.event(
            "review-resolution",
            operation_id=operation_id,
            review_issue_id=issue_id,
            actor="user",
            **({"note": note} if note else {}),
        )
        command = dict(action="keep", issue=issue_id, note=note)
        if planned := plan_review(
            command,
            inputs=tx.inputs,
            key=audit_key(row),
            state=lambda: dict(open=opened),
            operation=operation_id,
            actor="user",
        ):

            def publish(plan):
                tx.publish_audit(plan["audit"], plan["message"], fd, lines=rows)
                return plan["receipt"]["result"]

            return planned(publish)
        if not opened:
            raise ValueError("This review issue is already closed or unavailable")
        tx.publish_audit([row], "Keep as is after weekly review", fd, lines=rows)
        return dict(audit_id=row["id"])


def attribute(settings, commit, actor):
    stale = "This commit is no longer waiting for attribution"
    if not re.fullmatch("[0-9a-f]{40}", commit) or actor not in ("user", "agent"):
        raise ValueError(stale)
    writer = review_writer(settings)
    if writer.format3:
        return attribute_format3(writer, commit, actor, stale)
    tx = owner_transaction(settings)
    with ledger_lock(tx.root) as fd:
        rows = owner_records(tx)
        if prior := next(
            (r for r in rows if r["kind"] == "change" and r["commit"] == commit), None
        ):
            return dict(audit_id=prior["id"], actor=prior["actor"], replayed=True)
        if not any(
            r["commit"] == commit and not r.get("reason")
            for r in unrecorded(tx.root, rows)
        ):
            raise ValueError(stale)
        _, (audit_id,) = audit.record(
            tx.root,
            [dict(commit=commit, actor=actor)],
            lock_fd=fd,
            publish=tx.publish_audit,
            inputs=tx.inputs,
        )
        return dict(audit_id=audit_id, actor=actor)


def review_writer(settings):
    from format3_server import after_commit
    from ledger_writer import LedgerWriter

    return LedgerWriter(settings.ledger, post_commit=(after_commit(settings),))


NO_RECOVERY_COPY = (
    "Recorded without its diff: this ledger has no format 2 recovery copy "
    "(it was restored from the sync snapshot)."
)


def attribute_format3(writer, commit, actor, stale):
    """Legacy facts come from the recovery checkpoint; the store links the row to its commit."""
    from audit_changes import change_fields, identity
    from format3_review import capture
    from ledger_manifest import ACTIVATION
    from review_write import audit_key, save_format3

    key = digest(["attribute", commit])[:32]
    with writer.session() as session:
        for row in session.store.receipts(key):
            if row["request_hash"] == key:
                done = dict(audit_id=row["audit"]["id"], actor=row["audit"]["actor"])
                return dict(session.committed(done), replayed=True)
        waiting = {row[0]: row for row in session.store.unattributed()}
        if commit not in waiting:
            raise ValueError(stale)
        recovery = writer.root / ACTIVATION / "recovery"
        if recovery.is_dir():
            fields = change_fields(recovery, commit, actor, recorded=True)
            # The weekly review reads this change's diff and evidence from the store.
            (parent,) = identity(recovery, commit)["parents"]
            fields["review_capture"] = capture(
                recovery, writer.root, parent, commit, fields
            )
        else:  # Restored from the sync snapshot: the store has the commit, not its diff.
            _, change_id, message = waiting[commit]
            fields = dict(
                actor=actor,
                message=message.rstrip("\n"),
                change_id=change_id or "",
                commit=commit,
                entries=[],
                rules=[],
                paths=[],
                note=NO_RECOVERY_COPY,
            )
        row = audit.event("change")
        result = save_format3(
            session,
            dict(
                action="record",
                changes=[dict(key=audit_key(row), position=0, **fields)],
            ),
            key=key,
            operation=key,
            row=row,
            actor=actor,
        )
        return dict(audit_id=result["audit_ids"][0], actor=actor)
