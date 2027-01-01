"""The server's half of `make score-suggestions` (review-dashboard/tests/suggestion-scores.mjs):
rule matches, payee matches and the agent's search, for the cases on standard input."""

import json
from pathlib import Path
import sys

APPLICATION = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(APPLICATION / name)
    for name in ("scripts", "scripts/ledger", "review-dashboard/server")
]

from lookups import LookupStore
from recurring import match_index, match_text, payee_match
from store import load


def main():
    root, cases = Path(sys.argv[1]), json.load(sys.stdin)
    documents = load(root)
    rules = documents[root / "data/forecast.json"]
    accounts = documents[root / "data/accounts.json"]["accounts"]
    index = match_index(rules, accounts)
    names = {rule["id"]: rule["description"] for rule in rules}
    lookup = LookupStore(root)
    answers = []
    for case in cases["cases"]:
        result = match_text(
            rules, case["text"], accounts, cases["today"], "INR", index=index
        )
        found = [row["description"] for row in lookup.search_entries(case["text"])]
        answers.append(
            dict(
                proposed=names.get(result["rule_id"], ""),
                offered=[
                    row["description"]
                    for row in result["matches"] + result["suggestions"]
                ],
                found=found,
                first=found[0] if found else "",
            )
        )
    by_name = {rule["description"]: rule for rule in rules}
    payees = [
        payee_match(
            {**by_name[pair["rule"]], "description": pair["payment"]},
            by_name[pair["rule"]],
            accounts,
        )
        for pair in cases["payees"]
    ]
    print(json.dumps(dict(cases=answers, payees=payees)))


if __name__ == "__main__":
    main()
