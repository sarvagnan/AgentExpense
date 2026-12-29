"""Read the review and history rows of a ledger's SQLite store."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from format3_store import connect

SOURCE = 25 * 1024 * 1024


def revision_info(root, audit_id):
    return connect(root).review_revision(audit_id)


def native_revision(root, pinned, line):
    """Resolve one granted hand change, including the pre-restore parent token."""
    number = line.get("change_number")
    if (
        line["kind"] != "change"
        or not isinstance(number, int)
        or not 1 < number <= int(pinned.rsplit("-", 1)[1])
    ):
        return None
    store = connect(root)
    change = store.change(number)
    if not change or change["incarnation"] != line.get("incarnation"):
        return None
    # Several objects can share a transaction, including unrelated rows moved
    # by insertion. Limit disclosure to this audit event's named subjects.
    if not any(
        item["kind"] == "audit" and item["id"] == line["id"] and item["after"] == line
        for item in change["items"]
    ):
        return None
    subjects = {("entry", x["id"]) for x in line["entries"]} | {
        ("rule", x["id"]) for x in line["rules"]
    }
    files = {p["path"] for p in line["paths"]}
    parts = [
        item
        for item in change["items"]
        if (item["kind"], item["id"]) in subjects
        or (
            item["path"] in files
            and (
                (item["kind"] == "evidence" and item["path"].startswith("Bills/"))
                or (
                    item["kind"] == "document"
                    and item["path"]
                    in {
                        "ledger.json",
                        "data/accounts.json",
                        "data/recurring-settings.json",
                    }
                )
            )
        )
    ]
    if not parts or subjects - {(part["kind"], part["id"]) for part in parts}:
        return None
    parent = store.change(number - 1)
    if not parent:
        return None

    def token(row):
        return f"{row['incarnation']}-{row['number']:020}"

    return dict(
        commit=token(change),
        parents=[token(parent)],
        message=change["message"],
        native_changes=parts,
    )


def parent_diff(root, audit_id, position):
    return connect(root).review_diff(audit_id, position)


def source(root, revision, path):
    return connect(root).review_source(revision, path)


def revisions(root):
    return connect(root).legacy_revisions()


def unattributed(root):
    """Legacy commits with no actor that nobody has attributed since: (commit, change ID, message)."""
    return connect(root).unattributed()


def main(argv=None):
    import argparse
    import json

    from project_paths import ledger_root

    parser = argparse.ArgumentParser(description="Read format 3 history.")
    parser.add_argument(
        "--root", type=lambda value: Path(value).resolve(), default=ledger_root()
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "history", help="One native change and its items."
    ).add_argument("--change", type=int, required=True)
    args = parser.parse_args(argv)
    change = connect(args.root).change(args.change)
    if change is None:
        parser.exit(1, f"No change {args.change}.\n")
    print(json.dumps(change, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
