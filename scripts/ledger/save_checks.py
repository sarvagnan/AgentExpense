"""Use the native financial checks on the same loaded candidate as the save.

Only adapter errors request a fresh run through the existing Python gate.
A native refusal is converted to the usual Python exception after that boundary.
"""

from decimal import DefaultContext, getcontext
import logging
import os

from check_store import _check
from store import APPLICATION_ROOT

log = logging.getLogger(__name__)


class NativeCheckError(Exception):
    pass


def _core():
    if os.environ.get("EXPENSES_CORE") == "0":
        return None
    try:
        import agentexpense_core
    except ImportError:
        return None
    return agentexpense_core


def _call(function, *args):
    try:
        return function(*args)
    except Exception as error:
        raise NativeCheckError from error


class SaveChecks:
    def __init__(self, index=None):
        self.index = index
        self.validated = None

    def run(self, root, loaded, canonical_cache, emit):
        self.validated = None
        python_checks = {
            "membership_checker": self.index.check_membership if self.index else None,
            "strict_checker": self.index.check if self.index else None,
        }
        core = _core()
        context = getcontext()
        # The reference inherits the caller's Decimal context, except for the
        # 200-digit precision of journal assertions and posting balance.
        compatible = all(
            getattr(context, key) == getattr(DefaultContext, key)
            for key in ("prec", "rounding", "Emin", "Emax", "clamp", "traps")
        )
        if core is None or not compatible:
            return _check(
                root,
                loaded=loaded,
                canonical_cache=canonical_cache,
                emit=emit,
                **python_checks,
            )
        from ledger_manifest import module_settings, price_source, read_manifest
        from generate_ledger import forecast_templates, period
        from statement_readers import RowDateError
        from strict_check import StrictCheckError

        baseline = getattr(self.index, "native", None)
        previous = baseline[0] if baseline else None
        native = prices = history = None

        def evidence(documents, root, path):
            nonlocal native
            if native is None:
                manifest = read_manifest(root)
                payload = {
                    p.relative_to(root).as_posix(): value
                    for p, value in documents.items()
                }
                native = _call(
                    lambda: core.save_documents(
                        root,
                        APPLICATION_ROOT,
                        payload,
                        manifest.get("startDate"),
                        previous,
                    )
                )
            paths, error = _call(
                native.evidence, root, path.relative_to(root).as_posix()
            )
            if error is not None:
                raise ValueError(error)
            return paths

        def membership(_documents, _root):
            result = _call(native.membership, previous)
            if "error" in result:
                raise ValueError(result["error"])
            if "date_error" in result:
                raise RowDateError(result["date_error"])
            return result["result"]

        def coverage(_documents, root):
            nonlocal prices
            manifest = read_manifest(root)
            if module_settings(manifest)["investments"] is False:
                return
            path = root / "data/prices/mutual-funds.prices"
            prices = path.read_text(encoding="utf-8") if path.exists() else None
            error = _call(
                native.price_coverage, prices or "", bool(price_source(manifest))
            )
            if error is not None:
                raise ValueError(error)

        def strict(documents, root):
            nonlocal history
            rules = documents[root / "data/forecast.json"]

            def forecast(index):
                return (
                    (period(row["schedule"]), row["postings"])
                    for row in forecast_templates(rules[index])
                )

            accounts = set(documents[root / "data/accounts.json"]["accounts"])
            history, error = _call(
                native.strict, baseline, list(accounts), prices, forecast
            )
            if error is None:
                return
            if error["kind"] == "disagreement":
                raise RuntimeError(error["message"])
            refusal = StrictCheckError(
                error["kind"], error["message"], refusal=error["refusal"]
            )
            refusal.problems[:] = error["problems"]
            raise refusal

        output = []
        try:
            _check(
                root,
                loaded=loaded,
                canonical_cache=canonical_cache,
                emit=lambda *args: output.append(args),
                evidence_checker=evidence,
                membership_checker=membership,
                price_checker=coverage,
                strict_checker=strict,
            )
        except NativeCheckError as error:
            output.clear()
            log.warning(
                "Rust save checks failed (%s); using Python for this save",
                type(error.__cause__).__name__,
            )
            return _check(
                root,
                loaded=loaded,
                canonical_cache=canonical_cache,
                emit=emit,
                **python_checks,
            )
        finally:
            for args in output:
                emit(*args)
        self.validated = native, history
