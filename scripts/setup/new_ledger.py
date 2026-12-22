"""Create a personal ledger in SQLite, with the text files of templates/ledger/.

Usage (from the application root):
    make new-ledger DIR=/path/to/ledger NAME="Your name" CURRENCY=USD [LOCALE=en-US]

The new folder must not exist yet (or be empty), and must lie outside the
application tree, except for the application's ignored ledger/ folder. The ledger
is checked with make verify-data; a folder that fails is removed again.
"""

import argparse
from datetime import date
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

sys.path[:0] = [
    str(Path(__file__).resolve().parents[1]),
    str(Path(__file__).resolve().parents[1] / "ledger"),
]
from project_paths import APPLICATION_ROOT
from ledger_manifest import (
    ACTIVATION,
    CURRENT_FORMAT,
    SQLITE_DATABASE,
    app_version,
    manifest_schema,
    ordered_manifest,
    validate_manifest,
)

TEMPLATE = APPLICATION_ROOT / "templates/ledger"
# The template's documents go into the database; the rest are the ledger's own files.
STORED = ("ledger.json", "data")
# Make passes its own variables through these; nested make runs must not inherit them.
MAKE_VARIABLES = ("MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "MAKELEVEL", "ARGS")


class SetupError(ValueError):
    pass


def check_target(target: Path, application: Path = APPLICATION_ROOT) -> Path:
    target = target.expanduser().resolve()
    application = application.resolve()
    if target.is_relative_to(application) and target != application / "ledger":
        raise SetupError(
            f"{target} is inside the application. Choose a folder outside it "
            f"(or {application / 'ledger'}, which the application ignores)."
        )
    if application.is_relative_to(target):
        raise SetupError(
            f"{target} contains the application. Choose a new, separate folder."
        )
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise SetupError(
            f"{target} already exists and is not empty. Choose a new folder."
        )
    if not target.parent.is_dir():
        raise SetupError(
            f"{target.parent} does not exist. Create it first, or choose another folder."
        )
    return target


def checked_manifest(value: dict) -> dict:
    value = ordered_manifest(value)
    for field, label in (
        ("name", "NAME"),
        ("defaultCurrency", "CURRENCY"),
        ("locale", "LOCALE"),
    ):
        if field in value:
            try:
                validate_manifest(
                    value[field], manifest_schema()["properties"][field], field
                )
            except ValueError:
                raise SetupError(f"{label} is not valid: {value[field]!r}.") from None
    validate_manifest(value, manifest_schema())
    return value


def new_documents(
    name: str, currency: str, locale: str | None, today: date
) -> tuple[dict, str]:
    """The checked documents of an empty ledger, by path, and the message of its first change."""
    try:
        from agentexpense_core import plan_write
    except ImportError:
        raise SetupError(
            "A new ledger needs the native store. Run make install, or make core in a "
            "development checkout."
        ) from None
    if currency not in json.loads(
        (APPLICATION_ROOT / "schema/currencies.json").read_text()
    ):
        raise SetupError(
            f"CURRENCY must be an ISO 4217 code such as USD, EUR or INR; {currency!r} is not one."
        )
    templates = {
        path.relative_to(TEMPLATE).as_posix(): json.loads(path.read_text())
        for path in (
            TEMPLATE / "ledger.json",
            *sorted((TEMPLATE / "data").glob("*.json")),
        )
    }
    planned, refusal = plan_write(
        dict(
            family="setup",
            command=dict(
                action="new_ledger",
                name=name.strip(),
                currency=currency,
                locale=locale or None,
                format=CURRENT_FORMAT,
                id=str(uuid.uuid4()),
                year=today.year,
                version=app_version(),
            ),
        ),
        dict(versions={}, documents=templates),
        dict(time="", actor="user", operation_id="", audit_id=""),
    )
    if refusal:
        raise SetupError(refusal["message"])
    plan = planned.inspect()
    documents = {**templates, **plan["documents"]}
    documents["ledger.json"] = checked_manifest(documents["ledger.json"])
    return documents, plan["message"]


def write_ledger(target: Path, documents: dict, message: str):
    from agentexpense_core import format3_create
    from audit import stamp
    from format3_activation import atomic_write

    target.mkdir(exist_ok=True)
    for source in TEMPLATE.iterdir():
        if source.name not in STORED:
            copy = shutil.copytree if source.is_dir() else shutil.copyfile
            copy(source, target / source.name)
    (target / ACTIVATION).mkdir(mode=0o700)
    format3_create(
        target / SQLITE_DATABASE, documents, str(uuid.uuid4()), stamp(), message
    )
    # The marker comes last: until then no reader takes the folder for a ledger.
    marker = dict(format=3, id=documents["ledger.json"]["id"])
    atomic_write(target / "ledger.json", (json.dumps(marker) + "\n").encode())


def environment(target: Path) -> dict:
    env = {key: value for key, value in os.environ.items() if key not in MAKE_VARIABLES}
    env["LEDGER_DIR"] = str(target)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env


def verify(target: Path):
    result = subprocess.run(
        ["make", "--no-print-directory", "verify-data", "LEDGER_DIR=" + str(target)],
        cwd=APPLICATION_ROOT,
        env=environment(target),
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise SetupError(
            "The new ledger did not pass make verify-data:\n"
            + (result.stdout + result.stderr)[-4000:]
        )


def create(
    target: Path,
    name: str,
    currency: str,
    locale: str | None = None,
    today: date | None = None,
) -> dict:
    target = check_target(target)
    documents, message = new_documents(name, currency, locale, today or date.today())
    created = not target.exists()
    try:
        write_ledger(target, documents, message)
        verify(target)
    except BaseException:
        # Leave nothing half-made: remove what this run wrote.
        if created:
            shutil.rmtree(target, ignore_errors=True)
        else:
            for child in target.iterdir():
                shutil.rmtree(
                    child
                ) if child.is_dir() and not child.is_symlink() else child.unlink()
        raise
    return dict(documents["ledger.json"], path=str(target))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--dir", required=True, type=Path, help="new ledger folder")
    parser.add_argument(
        "--name", required=True, help="the ledger owner's name, shown in the dashboard"
    )
    parser.add_argument(
        "--currency", required=True, help="main currency, an ISO 4217 code such as USD"
    )
    parser.add_argument(
        "--locale",
        help="optional number and date locale such as en-US; default: the browser locale",
    )
    args = parser.parse_args(argv)
    try:
        result = create(
            args.dir,
            args.name,
            args.currency.strip().upper(),
            args.locale or None,
        )
    except SetupError as exc:
        raise SystemExit(str(exc))
    print(
        f'Created the ledger "{result["name"]}" ({result["defaultCurrency"]}) at {result["path"]}.'
    )
    print(f'Next: export LEDGER_DIR="{result["path"]}" and continue with SETUP.md.')


if __name__ == "__main__":
    main()
