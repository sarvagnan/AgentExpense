"""Download from the configured price source, then merge under the shared lock.

The public entry point is update_fund_prices.sh. The download reads a pinned export and
the merge saves through the ledger writer.
"""

from datetime import date, timedelta
from decimal import Decimal
import argparse
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import re
import secrets
import shlex
import sys

scripts = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(scripts), str(scripts / "ledger")]
from project_paths import ledger_root
from ledger_manifest import read_manifest, price_source

INTERFACE_VERSION = 1
PRICE_PATH = "data/prices/mutual-funds.prices"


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
    from format3_store import pinned_export

    # The committed state as JSON files: the source reads its options there too.
    with pinned_export(root) as export:
        return download_export(export, start, end)


def download_export(root, start, end):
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


def price_identity(root, manual):
    manifest = read_manifest(root)
    if not manual:
        return price_source(manifest)
    from ledger_manifest import module_settings

    if module_settings(manifest)["investments"] is False:
        raise ValueError("Enable investments before adding prices.")
    return "manual"


def merge(root, identity, previous, fetched, *, post_commit=None, manual=False):
    """One save of the prices that changed.

    The key is the download: a rerun after a stop between the commit and its follow-up finds
    the receipt instead of saving again. The server's tick publishes."""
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
                return False  # Saved before: no new prices.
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
    saved = merge(root, *downloaded, manual=manual, post_commit=post_commit)
    if saved and scheduled:
        print("Verified the ledger with the new prices and committed them.")
    return bool(saved)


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
        from format3_store import pinned_export

        with pinned_export(root) as export:
            return 0 if price_source(read_manifest(export)) else 1
    update(root, args.start, args.end, scheduled=args.scheduled)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as error:
        sys.exit(str(error))
