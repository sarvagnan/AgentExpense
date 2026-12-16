"""Download from the configured price source, then merge under the shared lock.

The public entry point is update_fund_prices.sh; --ledger-locked is internal.
On format 3 the download reads a pinned export and the merge saves through the seam.
"""

from datetime import date, timedelta
from decimal import Decimal
import argparse
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys

scripts = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(scripts), str(scripts / "ledger")]
from project_paths import ledger_root
from ledger_manifest import activated, read_manifest, price_source
from ledger_lock import LOCK_FD_ENV, ledger_lock
from setup_writes import file_versions, plan_setup
from write_format2 import WriteInputs, planner

INTERFACE_VERSION = 1
PRICE_PATH = "data/prices/mutual-funds.prices"


class PricePublicationError(RuntimeError):
    pass


def load_source(identity, root):
    if not re.fullmatch(r"[a-z][a-z0-9-]*", identity):
        raise ValueError("Invalid price source id")
    path = Path(__file__).with_name("sources") / (identity + ".py")
    if not path.is_file():
        raise ValueError("Unknown price source: " + identity)
    spec = importlib.util.spec_from_file_location("expense_price_source", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if getattr(module, "INTERFACE_VERSION", None) != INTERFACE_VERSION:
        raise ValueError("Unsupported price source interface")
    return module.Source(root)


def parse_directives(text, commodities=None):
    result = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith(";"):
            continue
        parts = shlex.split(line)
        if len(parts) != 5 or parts[0] != "P":
            raise ValueError("Price source must return hledger P directives")
        _, day, commodity, quantity, currency = parts
        date.fromisoformat(day)
        value = Decimal(quantity)
        if (
            not value.is_finite()
            or value <= 0
            or not all(
                re.fullmatch(r'[^\s";=@]+', token) for token in (commodity, currency)
            )
        ):
            raise ValueError("Invalid price directive")
        if commodities is not None and commodity not in commodities:
            raise ValueError("Price source returned an undeclared commodity")
        key = (day, commodity, currency)
        if key in result and Decimal(result[key]) != value:
            raise ValueError("Conflicting price directives")
        result[key] = quantity
    return result


def download(root, start, end):
    if activated(root):
        from format3_store import pinned_export

        # The committed state as format 2 files: the source reads its options there too.
        with pinned_export(root) as export:
            return download(export, start, end)
    identity = price_source(read_manifest(root))
    if identity is None:
        return None
    source = load_source(identity, root)
    if not source.commodities:
        return None
    path = root / PRICE_PATH
    text = path.read_text() if path.exists() else ""
    prices = parse_directives(text)
    if start is None:
        latest = [
            max((day for day, item, _ in prices if item == commodity), default=None)
            for commodity in source.commodities
        ]
        if not all(latest):
            raise ValueError(
                "--from is required when configured commodities have no stored prices"
            )
        start = date.fromisoformat(min(latest)) - timedelta(days=7)
    end = end or date.today()
    if start > end:
        raise ValueError("Price start date is after end date")
    fetched = parse_directives(source.fetch(start, end), set(source.commodities))
    if any(not start.isoformat() <= day <= end.isoformat() for day, _, _ in fetched):
        raise ValueError("Price source returned a date outside the requested range")
    return identity, prices, fetched


def price_rows(prices):
    for key, quantity in prices.items():
        value = Decimal(
            quantity
        ).as_tuple()  # parse_directives already checked finite and positive
        digits = "".join(map(str, value.digits))
        coefficient = digits.rstrip("0")
        yield dict(
            key=key,
            text=quantity,
            numeric=f"{coefficient}e{value.exponent + len(digits) - len(coefficient)}",
        )


def replace_bytes(path, data):
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def publish_prices(root, data, publish, inputs):
    from audit_changes import identities, identity, read_jj
    from commit import rollback_commit

    main = 'bookmarks("main")'
    if identities(root, f"@ & {main}"):
        raise PricePublicationError(
            "Scheduled prices stopped before writing because main points at the working copy."
        )
    origin = identity(root, "@")["change_id"]
    operation = read_jj(
        root, "op", "log", "--limit", "1", "--no-graph", "-T", "id"
    ).strip()
    path = root / PRICE_PATH
    journal = root / "expense_ledger.ledger"
    before = {
        target: target.read_bytes() if target.exists() else None
        for target in (path, journal)
    }
    inputs.check()
    replace_bytes(path, data)
    try:
        publish()
    except BaseException as error:
        try:
            if not rollback_commit(root, operation):
                return  # Publication already reached main.
        except Exception as rollback_error:
            detail = (
                getattr(rollback_error, "stderr", None) or str(rollback_error)
            ).strip()
            revision = f'@- & change_id("{origin}") ~ {main}'
            command = shlex.join(
                [
                    "jj",
                    "-R",
                    str(root),
                    "--config",
                    "snapshot.max-new-file-size=0",
                    "squash",
                    "--from",
                    revision,
                    "--into",
                    "@",
                    "--use-destination-message",
                ]
            )
            raise PricePublicationError(
                f"Scheduled price publication failed ({error}). Jujutsu rollback failed ({detail}). "
                "The price file and journal were kept. The unpublished price commit may still be at @-.\n"
                f"To return it to the working copy while preserving the files, run\n  {command}"
            ) from rollback_error
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        if current != data:
            raise PricePublicationError(
                f"Scheduled price publication failed ({error}). {path} changed after the job wrote it. The later state was kept."
            ) from error
        for target, previous in before.items():
            if previous is None:
                target.unlink(missing_ok=True)
            else:
                replace_bytes(target, previous)
        raise


def merge(root, identity, previous, fetched, *, publish=None, manual=False):
    path = root / PRICE_PATH
    paths = [root / "ledger.json", path]
    inputs = WriteInputs(lambda: file_versions(paths))
    configured = price_identity(root, manual)
    if configured == identity:
        text = path.read_text() if path.exists() else ""
        prices = parse_directives(text)
    elif planner():
        text = ""
        prices, previous, fetched = {}, {}, {}
    else:
        return False
    header = [line for line in text.splitlines() if line.startswith(";")]

    def write(text, message=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        if publish:
            publish_prices(root, data, lambda: publish(message), inputs)
        else:
            inputs.check()
            replace_bytes(path, data)
        return True

    if planner():
        native = plan_setup(
            root,
            "prices",
            versions=inputs.read,
            expected=inputs.expected,
            identity=identity,
            configured=configured,
            header=header,
            previous=list(price_rows(previous)),
            current=list(price_rows(prices)),
            fetched=list(price_rows(fetched)),
            scheduled=publish is not None,
        )
        if native:

            def persist(plan):
                return plan["receipt"]["result"] and write(
                    plan["text_files"][PRICE_PATH], plan["message"]
                )

            return native(persist)
    if configured != identity:
        return False
    # A price changed by another writer during the download takes precedence.
    fetched = {
        key: value
        for key, value in fetched.items()
        if prices.get(key) == previous.get(key)
    }
    changed = any(
        key not in prices or Decimal(prices[key]) != Decimal(value)
        for key, value in fetched.items()
    )
    if not changed:
        return False
    prices.update(fetched)
    if not header:
        header = [
            "; Price source: " + identity,
            "; Written by scripts/prices/fetch_fund_navs.py.",
        ]
    body = (
        header
        + [""]
        + [
            f'P {day} "{commodity}" {value} {currency}'
            for (day, commodity, currency), value in sorted(prices.items())
        ]
    )
    return write("\n".join(body) + "\n")


def price_identity(root, manual):
    manifest = read_manifest(root)
    if not manual:
        return price_source(manifest)
    from ledger_manifest import module_settings

    if module_settings(manifest)["investments"] is False:
        raise ValueError("Enable investments before adding prices.")
    return "manual"


def merge_format3(root, identity, previous, fetched, *, post_commit=None, manual=False):
    """One save through the seam. Every change commits, as a scheduled run does on format 2.

    The key is the download: a rerun after a stop between the commit and its follow-up finds
    the receipt instead of saving again. The server's tick publishes, as on format 2."""
    from audit import stamp
    from ledger_writer import LedgerWriter

    key = sha256(json.dumps([identity, sorted(fetched.items())]).encode()).hexdigest()
    writer = LedgerWriter(root, post_commit=(post_commit,) if post_commit else ())
    with writer.session() as session:
        export = session.export()
        configured = price_identity(export, manual)
        path = export / PRICE_PATH
        text = path.read_text() if path.exists() else ""
        prices = parse_directives(text)
        operation = key[:32]
        saved = session.prior(operation, key)
        if saved is not None:
            if all(prices.get(k) == v for k, v in fetched.items()):
                session.committed(saved)
                return False  # Saved before: no new prices, as format 2 reports.
            # Prices changed since: this is a new save.
            operation = secrets.token_hex(16)
        save = session.plan(
            "setup",
            dict(
                action="prices",
                identity=identity,
                configured=configured,
                header=[line for line in text.splitlines() if line.startswith(";")],
                previous=list(price_rows(previous)),
                current=list(price_rows(prices)),
                fetched=list(price_rows(fetched)),
                scheduled=True,
            ),
            lambda: dict(versions=session.versions("ledger"), documents={}),
            lambda: dict(
                time=stamp(),
                actor="user",
                operation_id=operation,
                audit_id=secrets.token_hex(16),
            ),
            key=key,
            no_op=lambda _plan: False,
        )
        return save()


def update(root, start=None, end=None, *, scheduled=False):
    # Network retries can take minutes. Let other ledger writers proceed meanwhile.
    downloaded = download(root, start, end)
    if downloaded is None or not downloaded[2]:
        return False
    return publish_download(root, downloaded, scheduled=scheduled)


def publish_download(root, downloaded, *, scheduled, manual=False, post_commit=None):
    if activated(root):
        saved = merge_format3(root, *downloaded, manual=manual, post_commit=post_commit)
        if saved and scheduled:
            print("Verified the ledger with the new prices and committed them.")
        return bool(saved)
    with ledger_lock(root) as lock_fd:

        def publish(message):
            env = {
                **os.environ,
                "LEDGER_DIR": str(root),
                LOCK_FD_ENV: str(lock_fd),
                "EXPENSES_PRICE_COMMIT_MESSAGE": message or "",
            }
            subprocess.run(
                [
                    "/bin/sh",
                    str(Path(__file__).with_name("update_fund_prices.sh")),
                    "--ledger-locked",
                ],
                env=env,
                pass_fds=(lock_fd,),
                check=True,
            )

        return merge(
            root, *downloaded, publish=publish if scheduled else None, manual=manual
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="start", type=date.fromisoformat)
    parser.add_argument("--to", dest="end", type=date.fromisoformat)
    parser.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--configured",
        action="store_true",
        help="Exit 0 if a price source is configured, otherwise 1",
    )
    args = parser.parse_args()
    root = ledger_root()
    if args.configured:
        if activated(root):
            from format3_store import pinned_export

            with pinned_export(root) as export:
                return 0 if price_source(read_manifest(export)) else 1
        return 0 if price_source(read_manifest(root)) else 1
    update(root, args.start, args.end, scheduled=args.scheduled)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PricePublicationError as error:
        sys.exit(str(error))
