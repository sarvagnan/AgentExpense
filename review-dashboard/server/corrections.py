"""Human entry corrections: one idempotent, locked replacement transaction."""

from copy import deepcopy
import json
import logging
import re

from transactions import (
    Transaction,
    LedgerBusy,
    ProposalError,
    refresh,
    evidence_paths,
    payment,
)
from add_edit_commands import copy_facts, evidence_for, plan_save, relative_documents
from replacements import (
    entry_hash,
    require_version,
    replace_entry,
    statement_locked,
    correction_locks,
    check_documents,
    move_evidence,
    safe_evidence,
    correction_rules,
)
from currency_settings import SettingsRecords
from rules_service import policy, digest, rule_changes
from ledger_lock import ledger_lock
from ledger_writer import LedgerWriter
from store import load, entries
from audit import event, records

REPLAY_REFUSAL = "An earlier correction may already be saved. Open the saved entry and compare it before saving newer edits."


def projection(entry, accounts):
    return dict(
        description=entry["description"],
        sources=entry["evidence"],
        **payment(entry, accounts),
    )


def correction_message(
    before, after, operation, *, reason="", rule="none", evidence=(), trailer=None
):
    def one(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    changed = sorted(
        key for key in before.keys() | after.keys() if before.get(key) != after.get(key)
    )
    return "\n".join(
        [
            f"Edit {after['description']} via dashboard",
            "",
            f"Entry: {after['id']}",
            "Changed: "
            + "; ".join(
                f"{key}: {one(before.get(key))} → {one(after.get(key))}"
                for key in changed
            ),
            "Reason: " + one(reason),
            "Rule: " + rule,
            "Evidence: " + (", ".join(evidence) or "none"),
            f"Draft: {operation}",
            trailer or "Added-by: user (correction)",
        ]
    )


class CorrectionRecords(SettingsRecords):
    def __init__(self, root):
        super().__init__(root)
        self.root = root / "drafts/corrections"
        if self.root.is_symlink():
            raise ValueError("Correction records must stay inside drafts")
        self.root.mkdir(parents=True, exist_ok=True)


def recover_pending(settings, drafts):
    """Settle accepted saves independently; an unsafe journal keeps its item blocked."""
    if not any(d.get("correction_save") for d in drafts.all(include_discarded=True)):
        return
    log = logging.getLogger(__name__)

    def unresolved(identity, error):
        log.warning(
            "Could not recover correction save %s: %s. Preserve its journal and reconcile it manually; Cancel and Discard remain unavailable for that item.",
            identity,
            error,
        )

    with ledger_lock(settings.ledger):
        try:
            store = CorrectionRecords(settings.ledger)
            folders = list(store.root.iterdir())
        except Exception as exc:
            unresolved("pending items", exc)
            return
        unsettled = set()
        for folder in folders:
            if (folder / "transaction.json").exists():
                try:
                    record = json.loads((folder / "record.json").read_text())
                    Transaction(settings, store, record).recover()
                except Exception as exc:
                    unsettled.add(folder.name)
                    unresolved(folder.name, exc)
        try:
            committed = {
                r["operation_id"]: r
                for r in records(settings.ledger)
                if r["kind"] == "correction" and "result" in r
            }
        except Exception as exc:
            unresolved("pending items", exc)
            return
        with drafts.mutex:
            for original in drafts.all(include_discarded=True):
                operation = original.get("correction_save")
                if not operation:
                    continue
                try:
                    # An unrelated commit may contain the interrupted audit line.
                    # A refused journal must be settled before that line is trusted.
                    if operation in unsettled:
                        continue
                    draft = deepcopy(original)
                    draft.pop("correction_save")
                    if line := committed.get(operation):
                        path = store.folder(operation) / "record.json"
                        saved = (
                            json.loads(path.read_text()).get("committed_result")
                            if path.exists()
                            else None
                        )
                        for key in ("trashed_at", "discarded_until", "trash_reason"):
                            draft.pop(key, None)
                        drafts.release_claim(draft)
                        drafts.completed(
                            draft,
                            {
                                **(saved or line["result"]),
                                "outcome": "ready",
                                "audit_id": line["id"],
                            },
                        )
                    else:
                        drafts.put(draft)
                except Exception as exc:
                    unresolved(original["id"], exc)


def wire_entry(settings, entry):
    """The hand form (Edit entry) for a stored entry: the form model's fields, every extension included."""
    from answers import form_extensions
    from decimal import Decimal

    a = {
        key: deepcopy(entry[key])
        for key in (
            "date",
            "status",
            "description",
            "references",
            "classification",
            "original-amount",
        )
    }
    extensions = form_extensions(settings.ledger, entry["extensions"])
    if extensions is not None:
        a["extensions"] = extensions
    a["notes"] = deepcopy(entry["notes"])
    a["postings"] = []
    for p in entry["postings"]:
        cost = p["cost"]
        if cost:
            cost = dict(
                amount=format(
                    abs(
                        Decimal(cost["amount"])
                        * (Decimal(p["amount"]) if cost["per"] == "unit" else 1)
                    ),
                    "f",
                ),
                commodity=cost["commodity"],
            )
        a["postings"].append(
            dict(
                account=p["account"],
                amount=p["amount"],
                commodity=p["commodity"],
                cost=cost,
            )
        )
    return {
        "status": "ready",
        "question": None,
        "entry": a,
        "new-accounts": [],
        "doubts": [],
        "attachment-names": [],
        "explanation": None,
    }


def open_form(settings, drafts, entry_id, *, review=None):
    with LedgerWriter(settings.ledger).session() as session:
        if review:
            from dataclasses import replace
            from review_decisions import open_suggestion

            # Format 3 reads the suggestion and checks it on the session's export.
            suggestion = open_suggestion(
                replace(settings, ledger=session.export()),
                review,
                kind="entry",
                target=entry_id,
                export=session.format3,
                choice_root=settings.ledger,
            )
        documents = (
            session.absolute_documents() if session.format3 else load(settings.ledger)
        )
        entry = next((e for e in entries(documents) if e["id"] == entry_id), None)
        if not entry:
            raise ValueError("Unknown entry")
        locks = correction_locks(documents, settings.ledger, entry)
        card_member = bool(
            (entry["statement"] or {}).get("end")
            or any(
                documents[settings.ledger / "data/accounts.json"]["accounts"]
                .get(s["account"], {})
                .get("kind")
                == "card"
                and (
                    s.get("assertion-id") == entry_id
                    or any(m.get("entry-id") == entry_id for m in s.get("members", []))
                )
                for s in documents[settings.ledger / "data/card-statements.json"]
            )
        )
        draft = drafts.create("")
        draft.update(
            state="question",
            correction=dict(
                entry_id=entry_id,
                version=entry_hash(entry),
                before=deepcopy(entry),
                sources=entry["evidence"],
                locked=card_member,
                balance_locks=locks,
            ),
            hand_form=wire_entry(settings, entry),
            hand_reason="correction",
        )
        draft["correction"]["original_form"] = deepcopy(draft["hand_form"])
        if review:
            draft["hand_form"] = suggestion["form"]
            draft["correction"].update(review)
        drafts.put(draft)
        return draft


def prepare_replacement(
    settings, draft, editable, declarations, *, documents, check_source=safe_evidence
):
    root = settings.ledger
    documents = dict(documents)
    info = draft["correction"]
    before = next((e for e in entries(documents) if e["id"] == info["entry_id"]), None)
    require_version(before, info["version"])
    # Preserve fields not offered by the form, including membership and assertions.
    after = deepcopy(before)
    for key in (
        "date",
        "status",
        "description",
        "references",
        "classification",
        "original-amount",
        "extensions",
        "notes",
        "postings",
    ):
        after[key] = deepcopy(editable[key])
    original_wire = wire_entry(settings, before)["entry"]["postings"]
    for index, p in enumerate(after["postings"]):
        if index < len(before["postings"]):
            old = before["postings"][index]
            if (
                p["cost"]
                and draft["hand_form"]["entry"]["postings"][index].get("cost")
                == original_wire[index].get("cost")
                and p["amount"] == old["amount"]
            ):
                p["cost"] = deepcopy(old["cost"])
            p["assert"] = deepcopy(old["assert"])
            p["notes"] = deepcopy(old["notes"])
    sources = info.get("sources", before["evidence"])
    if (
        not isinstance(sources, list)
        or any(s not in before["evidence"] for s in sources)
        or len(set(sources)) != len(sources)
    ):
        raise ValueError(
            "Choose sources already attached to this entry, or upload more attachments"
        )
    for source in sources:
        if source.startswith("Bills/"):
            check_source(root, source)
    required_sources = {
        s["source"]
        for s in documents[root / "data/card-statements.json"]
        if (
            (before["statement"] or {}).get("end") == s["end"]
            and any(p["account"] == s["account"] for p in before["postings"])
        )
        or any(m.get("entry-id") == before["id"] for m in s.get("members", []))
    }
    if missing := required_sources - set(sources):
        raise ProposalError(
            "Keep the filed statement source attached to this entry",
            field="sources." + min(missing),
        )
    after["evidence"] = list(sources)
    documents[root / "data/accounts.json"] = declarations
    documents[root / "data/forecast.json"] = deepcopy(
        documents[root / "data/forecast.json"]
    )
    after = replace_entry(documents, root, before, after, expected=info["version"])
    rule_result = correction_rules(documents, root, before, after)
    check_documents(
        documents, root, candidate=after, manifest=documents.get(root / "ledger.json")
    )
    return documents, before, after, rule_result


def apply(
    settings,
    entry_id,
    op_id,
    body,
    *,
    drafts=None,
    actor="user",
    trailer=None,
    prepare_receipt=None,
    defer=None,
):
    if not re.fullmatch("[0-9a-f]{32}", op_id) or not re.fullmatch(
        "[0-9a-f]{16}", entry_id
    ):
        raise ValueError("Invalid correction identity")
    allowed = {
        "version",
        "proposal",
        "sources",
        "reason",
        "approved_accounts",
        "draft_id",
        "receipt",
        "review_issue_id",
        "review_suggestion_id",
        "review_direct",
    }
    if not isinstance(body, dict) or set(body) - allowed:
        raise ValueError("Unknown correction field")
    if (
        not isinstance(body.get("reason", ""), str)
        or len(body.get("reason", "")) > 10000
    ):
        raise ValueError("Enter a short correction reason")
    from audit import TEXT, reject_invisible

    reject_invisible(body.get("reason", ""), "reason", allow=TEXT, strict_lines=True)
    root = settings.ledger
    from format3_server import after_commit, settle_correction

    def settle(result, _revision):
        if drafts:
            settle_correction(drafts, body.get("draft_id"), result, fields)
        return result

    writer = LedgerWriter(root, post_commit=(settle, after_commit(settings)))
    draft = dict(id=op_id, files=[])
    with writer.session() as session:
        fd = session.fd
        policy(settings)
        accounts_path = root / "data/accounts.json"
        ready, lines = True, []
        if session.format3:
            choice = body["receipt"]["choice"] if prepare_receipt else None
            key = (
                digest([entry_id, choice])
                if choice
                else digest(dict(entry_id=entry_id, body=body))
            )

            def imported_match(row):
                audit = row["audit"] or {}
                return (
                    row["kind"] == "correction"
                    and audit.get("entry_id") == entry_id
                    and (audit.get("receipt") or {}).get("choice") == choice
                )

            prior = session.prior(
                op_id,
                key,
                mismatch=REPLAY_REFUSAL,
                imported_match=imported_match if prepare_receipt else None,
            )
            if prior is not None:
                documents = session.absolute_documents()
                current = next(
                    (e for e in entries(documents) if e["id"] == entry_id), None
                )
                fields = (
                    projection(current, documents[accounts_path]["accounts"])
                    if current
                    else {}
                )
                return session.committed({**prior, "replayed": True})
            tx = Transaction(
                settings,
                drafts,
                draft,
                journal=root / "drafts" / op_id / "transaction.json",
            )
        else:
            store = CorrectionRecords(root)
            tx = Transaction(settings, store, draft)
            for folder in store.root.iterdir():
                if (folder / "transaction.json").exists():
                    record = json.loads((folder / "record.json").read_text())
                    Transaction(settings, store, record).recover()
            ready = tx.clean()
            lines = records(root)
        prior = next(
            (
                r
                for r in lines
                if r["kind"] == "correction" and r["operation_id"] == op_id
            ),
            None,
        )
        if prior:
            if prepare_receipt:
                matches = (
                    prior["entry_id"] == entry_id
                    and (prior.get("receipt") or {}).get("choice")
                    == body["receipt"]["choice"]
                )
            else:
                matches = prior.get("request_hash") == digest(
                    dict(entry_id=entry_id, body=body)
                )
            if not matches or "result" not in prior:
                raise ValueError(REPLAY_REFUSAL)
            return {**prior["result"], "audit_id": prior["id"], "replayed": True}
        if not ready:
            raise LedgerBusy("Waiting for a clean ledger before correcting this entry")
        if session.format3:
            documents = session.absolute_documents()
        else:
            from store import load_readonly

            documents = load_readonly(root)
        before = next((e for e in entries(documents) if e["id"] == entry_id), None)
        if prepare_receipt and before is not None:
            # Compare and build the receipt correction under the same lock as the write.
            body = prepare_receipt(documents, before)
            if body is None:
                return None
        request_hash = digest(dict(entry_id=entry_id, body=body))
        from review_decisions import STALE, save_link

        link_rows = lines
        linked = {"review_issue_id", "review_suggestion_id"} & body.keys()
        if session.format3 and linked:
            from read_cache import committed_inputs

            link_rows = committed_inputs(root, [], audit=True)[2]
        link = save_link(
            link_rows,
            body,
            "entry",
            entry_id,
            entry_hash(before) if before else None,
            body.get("proposal"),
            baseline=wire_entry(settings, before) if linked and before else None,
            root=root,
            extras=bool(
                before and body.get("sources", before["evidence"]) != before["evidence"]
            ),
        )
        require_version(before, body.get("version"))
        draft.update(
            hand_form=body.get("proposal"),
            correction=dict(
                entry_id=entry_id,
                version=body["version"],
                sources=body.get("sources", before["evidence"]),
            ),
        )
        if body.get("draft_id"):
            if drafts is None:
                raise ValueError("Attachments require the draft service")
            uploaded = drafts.get(body["draft_id"])
            editable_states = (
                ("question", "failed") if uploaded.get("ledger_fix") else ("question",)
            )
            if (
                uploaded.get("correction", {}).get("entry_id") != entry_id
                or uploaded["state"] not in editable_states
            ):
                raise ValueError("This correction draft cannot be used")
            if any(
                k in uploaded["correction"] and uploaded["correction"][k] != link.get(k)
                for k in ("review_issue_id", "review_suggestion_id")
            ):
                raise ValueError(STALE)
            draft["files"] = deepcopy(uploaded["files"])
            tx.pin_uploads(
                [
                    drafts.folder(body["draft_id"]) / "files" / file["name"]
                    for file in draft["files"]
                ]
            )
        draft["finished_by"] = dict(actor="user", reason="correction")
        prepared = tx.prepare(body["proposal"], person=True, documents=documents)
        new_accounts = prepared["new_accounts"]
        approved_accounts = body.get("approved_accounts", [])
        receipt = body.get("receipt") or None
        command = {
            "apply_receipt" if receipt else "edit": dict(
                entry_id=entry_id,
                request_hash=request_hash,
                proposal_hash=prepared["proposal_hash"],
                new_accounts=new_accounts,
                approved_accounts=approved_accounts,
                reason=body.get("reason", ""),
                actor=actor,
                trailer=trailer,
                receipt=receipt,
                review=link,
            )
        }
        if set(approved_accounts) != set(new_accounts):
            if session.format3:
                raise ValueError("Tick every new account before correcting")
            from write_format2 import WriteRefusal

            try:
                plan_save(
                    tx,
                    command,
                    lambda: dict(
                        time="", audit_id="", operation_id=op_id, actor="user"
                    ),
                )
            except WriteRefusal as refusal:
                raise ValueError(str(refusal)) from None
            raise ValueError("Tick every new account before correcting")
        docs, before, after, rule_result = prepared["replacement"]
        targets = evidence_paths(body["proposal"], draft, root)
        after["evidence"].extend(str(t.relative_to(root)) for t in targets)
        moves = move_evidence(docs, root, before, after)
        copies = [
            (drafts.folder(body["draft_id"]) / "files" / file["name"], target)
            for file, target in zip(draft["files"], targets)
        ]
        if body.get("review_direct"):
            from answers import person_amounts, to_form
            from review_decisions import entry_card_limit

            form = body["proposal"]
            if limit := entry_card_limit(
                before, form, wire_entry(settings, before), new_accounts
            ):
                raise ValueError(limit + " Open Edit first to review the changes.")
            if before.get("rule") and (
                before["rule"] != after.get("rule")
                or documents[root / "data/forecast.json"]
                != docs[root / "data/forecast.json"]
                or any(
                    before.get(k) != after.get(k)
                    for k in before.keys() | after.keys()
                    if k not in {"notes", "references", "original-amount"}
                )
            ):
                raise ValueError(
                    "The payment or its renewal would change. Open Edit first to review the changes."
                )
            shown = to_form(person_amounts(form), root)["entry"]
            shown["notes"] = [
                line for note in shown["notes"] for line in note.split("\n")
            ]
            if (
                copies
                or moves
                or body.get("draft_id")
                or receipt
                or wire_entry(settings, after)["entry"] != shown
            ):
                raise ValueError(
                    "The checked save would make additional changes. Open Edit first to review them."
                )
        before_rules = documents[root / "data/forecast.json"]
        audit = None

        def context():
            nonlocal audit
            # An untouched form needs no audit identity. A no-change receipt can still be saved.
            if before != after or (receipt and not link):
                audit = event("correction")
            return dict(
                time=audit["time"] if audit else "",
                audit_id=audit["id"] if audit else "",
                operation_id=op_id,
                actor="user" if actor == "user" else "agent",
            )

        def state():
            return {
                "correction": dict(
                    before=before,
                    after=after,
                    proposal=body["proposal"],
                    copies=copy_facts(root, copies),
                    moves=[
                        dict(
                            source=str(source.relative_to(root)),
                            target=str(target.relative_to(root)),
                        )
                        for source, target in moves
                    ],
                    original_documents=relative_documents(
                        root,
                        {
                            path: documents[path]
                            for path in affected
                            if path in documents
                        },
                    ),
                    rule_result=rule_result,
                    rule_changes=rule_changes(
                        before_rules, docs[root / "data/forecast.json"]
                    ),
                )
            }

        affected = {
            root / "data/accounts.json",
            root / "data/forecast.json",
            *(
                root / "data/expenses" / f"{entry['date'][:4]}.json"
                for entry in (before, after)
            ),
        }

        def changes():
            return {
                path: value if path.parent.name != "expenses" else None
                for path, value in docs.items()
                if path in affected
            }

        if session.format3:
            if prepare_receipt and receipt:
                key = digest([entry_id, receipt["choice"]])
            fields = projection(after, docs[accounts_path]["accounts"])
            with session.stage(
                op_id, copies, tx.file_upload, tx.check_inputs
            ) as staged:
                copies = staged
                return session.plan(
                    "add_edit",
                    command,
                    lambda: dict(
                        versions=session.versions("ledger"),
                        documents=relative_documents(root, changes()),
                        add_edit=state(),
                    ),
                    context,
                    key=key,
                    checks=(lambda _: tx.check_inputs(),),
                )()

        planned = plan_save(
            tx,
            command,
            context,
            state=state,
            documents=changes,
        )
        if planned:

            def publish(plan):
                planned_copies, planned_moves = evidence_for(root, plan)
                store.put(draft)
                return tx.publish(
                    docs,
                    plan["audit"][0],
                    plan["receipt"]["result"],
                    fd,
                    plan["message"],
                    copies=planned_copies,
                    moves=planned_moves,
                    audit_lines=lines,
                    checked_changes={
                        root / path: value for path, value in plan["documents"].items()
                    },
                )

            result = planned(publish)
        else:
            changed = [
                key
                for key in sorted(before.keys() | after.keys())
                if before.get(key) != after.get(key)
            ]
            # Receipt answers may audit a no-change choice; ordinary untouched forms stay neutral.
            if not changed and (link or not receipt):
                raise ValueError("No changes yet")
            result = dict(
                entry_id=entry_id,
                description=after["description"],
                sources=after["evidence"],
                rule=rule_result,
                changed=changed,
            )
            record = audit if audit is not None else event("correction")
            record.update(
                entry_id=entry_id,
                operation_id=op_id,
                request_hash=request_hash,
                before=before,
                after=after,
                changed_fields=changed,
                reason=body.get("reason", ""),
                actor=actor,
                result=deepcopy(result),
                rule_changes=rule_changes(
                    before_rules, docs[root / "data/forecast.json"]
                ),
                **({"receipt": receipt} if receipt else {}),
                **link,
            )
            if new_accounts:
                record["proposal"] = deepcopy(body["proposal"])
                record["account_consent"] = dict(
                    proposal_hash=prepared["proposal_hash"],
                    accounts=new_accounts,
                    method="hand-ticks",
                )
            result["audit_id"] = record["id"]

            rule_text = (
                "none"
                if rule_result["status"] == "none"
                else f"{rule_result['status']}: {rule_result['description']}; next due {rule_result['next_due']}"
            )
            evidence = [str(t.relative_to(root)) for t in targets] + [
                str(b.relative_to(root)) for a, b in moves
            ]
            message = correction_message(
                before,
                after,
                op_id,
                reason=body.get("reason", ""),
                rule=rule_text,
                evidence=evidence,
                trailer=trailer,
            )
            writes = {
                path: value
                for path, value in docs.items()
                if value != documents.get(path)
            }
            result = tx.publish(
                docs,
                record,
                result,
                fd,
                message,
                copies=copies,
                moves=moves,
                checked_changes=writes,
                audit_lines=lines,
                before_write=lambda: store.put(draft),
            )
        if body.get("draft_id") and drafts:
            uploaded = drafts.get(body["draft_id"])
            drafts.completed(uploaded, dict(outcome="ready", **result))
    if drafts:

        def project():
            updated = projection(after, docs[accounts_path]["accounts"])
            with drafts.mutex:
                for saved in drafts.all():
                    if (saved.get("result") or {}).get("entry_id") == entry_id:
                        saved["result"].update(updated)
                        drafts.put(saved)

        if defer is None:
            project()
        else:
            defer(project)
    return refresh(settings, result)
