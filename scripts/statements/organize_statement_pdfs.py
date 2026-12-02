from __future__ import annotations

import json
import os
from pathlib import Path


# Direct script execution puts this directory on sys.path; share the application helper.
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from project_paths import ledger_root
from statement_batch import file_version, plan_batch
from ledger_lock import ledger_lock
from store import write_text
from write_format2 import WriteRefusal

ROOT = ledger_root()


def organize_python(root, output, data):
    destinations: dict[str, str] = {}
    moved: list[dict[str, str]] = []

    for statement in data["statements"]:
        basename = Path(statement["sourceFile"]).name
        statement_day = str(statement["periodEnd"])[:10]
        relative_destination = Path("Bills") / statement_day / basename
        destination = root / relative_destination
        current_reference = root / statement["sourceFile"]
        source = current_reference if current_reference.exists() else root / basename

        if (
            basename in destinations
            and destinations[basename] != relative_destination.as_posix()
        ):
            raise ValueError(
                f"Duplicate statement filename maps to multiple dates: {basename}"
            )
        destinations[basename] = relative_destination.as_posix()

        if source.resolve() != destination.resolve():
            if not source.exists():
                raise FileNotFoundError(f"Statement PDF not found: {source}")
            if destination.exists():
                raise FileExistsError(
                    f"Refusing to overwrite existing statement PDF: {destination}"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
            source.rename(destination)
            moved.append(
                {"from": str(source.relative_to(root)), "to": str(relative_destination)}
            )

        statement["sourceFile"] = relative_destination.as_posix()

    for row in data["transactions"]:
        basename = Path(row["sourceFile"]).name
        if basename not in destinations:
            raise ValueError(
                f"Transaction references an unknown statement PDF: {row['sourceFile']}"
            )
        row["sourceFile"] = destinations[basename]

    output.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return {"moved": moved, "statement_count": len(destinations)}


def organize(root):
    output = root / "data/statements/extracted.json"
    with ledger_lock(root):
        expected = {str(output): file_version(output)}
        data = json.loads(output.read_text(encoding="utf-8"))
        return organize_checked(root, output, data, expected)


def organize_checked(root, output, data, expected):
    if os.environ.get("EXPENSES_CORE") == "0":
        return organize_python(root, output, data)

    destination = output.resolve()
    if not destination.is_relative_to(root.resolve()):
        raise ValueError("Extracted statement data path escapes the ledger")
    files = []
    for statement in data["statements"]:
        basename = Path(statement["sourceFile"]).name
        target = root / "Bills" / str(statement["periodEnd"])[:10] / basename
        reference = root / statement["sourceFile"]
        fallback = root / basename
        for path in (target, reference, fallback):
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("Statement PDF path escapes the ledger")
            expected[str(path)] = file_version(path)
        files.append(
            dict(
                basename=basename,
                source=str(reference.relative_to(root)),
                fallback=str(fallback.relative_to(root)),
                target=str(target.relative_to(root)),
                same_file=reference.resolve() == target.resolve(),
                fallback_same=fallback.resolve() == target.resolve(),
                source_exists=reference.exists(),
                fallback_exists=fallback.exists(),
                target_exists=target.exists(),
            )
        )

    def current(names):
        return {name: file_version(Path(name)) for name in names}

    def stage(plan):
        moved, created = [], []
        try:
            for action in plan["evidence"]:
                source, target = root / action["source"], root / action["target"]
                missing = []
                parent = target.parent
                while not parent.exists():
                    missing.append(parent)
                    parent = parent.parent
                created.extend(reversed(missing))
                target.parent.mkdir(parents=True, exist_ok=True)
                source.rename(target)
                moved.append((source, target))
            write_text(
                destination,
                json.dumps(plan["documents"][str(output)], indent=2, ensure_ascii=False)
                + "\n",
            )
        except BaseException:
            for source, target in reversed(moved):
                target.rename(source)
            for path in reversed(created):
                if path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            raise
        return plan["receipt"]["result"]

    try:
        planned = plan_batch(
            {"organize": dict(output=str(output), data=data, files=files)},
            expected,
            current,
        )
    except WriteRefusal as error:
        if error.code == "statement_batch_missing":
            raise FileNotFoundError(
                f"Statement PDF not found: {root / str(error)}"
            ) from None
        if error.code == "statement_batch_exists":
            raise FileExistsError(
                f"Refusing to overwrite existing statement PDF: {root / str(error)}"
            ) from None
        raise
    if planned:
        return planned(stage)
    return organize_python(root, output, data)


def main() -> None:
    print(json.dumps(organize(ROOT), indent=2))


if __name__ == "__main__":
    main()
