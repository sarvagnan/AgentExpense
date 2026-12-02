"""Export example card statements for the read-only reconciliation CLI."""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from project_paths import ledger_root
from statement_pdf import parse_text, checks
from statement_batch import file_version, plan_batch
from store import write_text


def read_statements(paths):
    for path in paths:
        statement = parse_text(path.read_text())
        failures = [check["text"] for check in checks(statement) if not check["ok"]]
        if failures:
            raise ValueError(f"{path.name}: " + "; ".join(failures))
        yield dict(source=path.with_suffix(".pdf").name, statement=statement)


def assemble(input_statements):
    statements, transactions = [], []
    for item in input_statements:
        source, statement = item["source"], item["statement"]
        statements.append(
            {key: value for key, value in statement.items() if key != "rows"}
            | dict(sourceFile=source, transactionCount=len(statement["rows"]))
        )
        for row in statement["rows"]:
            transactions.append(
                dict(
                    date=row["date"],
                    serialNumber=row["serial"],
                    description=row["description"],
                    amount=row["amount"],
                    currency=statement.get("currency"),
                    direction=row["direction"],
                    pageNumber=row["page"],
                    internationalAmount=row["foreignAmount"],
                    internationalCurrency=row["foreignCurrency"],
                    statementEnd=statement["periodEnd"],
                    sourceFile=source,
                )
            )
    return dict(statements=statements, transactions=transactions, errors=[])


def extract(source_dir):
    return assemble(read_statements(sorted(Path(source_dir).glob("*.txt"))))


def export(source, output):
    def versions(_=None):
        return {
            str(path): file_version(path)
            for path in [*sorted(source.glob("*.txt")), output]
        }

    expected = versions()
    parsed = list(read_statements(sorted(source.glob("*.txt"))))

    def publish(data):
        text = json.dumps(data, indent=2) + "\n"
        destination = output.resolve()
        if not destination.parent.is_dir():
            # Preserve the terminal error for an absent output directory.
            output.write_text(text)
        else:
            write_text(destination, text)

    def stage(plan):
        publish(plan["documents"][str(output)])
        return plan["receipt"]["result"]

    planned = plan_batch(
        {"export": dict(output=str(output), statements=parsed)}, expected, versions
    )
    if planned:
        return planned(stage)
    data = assemble(parsed)
    publish(data)
    return dict(
        statementCount=len(data["statements"]),
        transactionCount=len(data["transactions"]),
        errorCount=0,
    )


def main():
    source = (
        Path(sys.argv[1]) if len(sys.argv) > 1 else ledger_root() / "data/statements"
    )
    output = Path(sys.argv[2]) if len(sys.argv) > 2 else source / "extracted.json"
    print(json.dumps(export(source, output)))


if __name__ == "__main__":
    main()
