"""Canonical proposal identity shared by the writer and append-only audit checker."""

import hashlib
import json


def proposal_hash(proposal):
    return hashlib.sha256(
        json.dumps(
            proposal,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()


def validate_consent(record):
    consent = record.get("account_consent")
    if consent:
        # The save adds the reviewer's checks to the audit copy, after the person approved.
        approved = {
            key: value
            for key, value in (record.get("proposal") or {}).items()
            if key != "review-checks"
        }
        if consent["proposal_hash"] != proposal_hash(approved):
            raise ValueError("Account consent does not match the exact proposal")
        # Older audit lines carry the format 1 answer (new_accounts); newer ones the kebab-case answer.
        accounts = set(
            record["proposal"].get(
                "new-accounts", record["proposal"].get("new_accounts", [])
            )
        )
        if set(consent["accounts"]) - accounts:
            raise ValueError("Account consent names accounts outside the proposal")

        if consent["method"] == "hand-ticks" and set(consent["accounts"]) != accounts:
            raise ValueError("Hand-finished consent must include every new account")
