import type { Proposal } from "../live/api";
import type { Rule } from "../live/rules-api";
import { nameLabel } from "../extensions";
import { accountLabel, dayLabel, plural } from "../ui";
import { commodityAmount, isCurrency, minorUnits } from "../../scripts/formatting.mjs";

type Money = { amount: string; commodity: string };
type Posting = Money & {
  account: string;
  cost?: (Money & { per?: "total" | "unit" }) | null;
  assert?: Money | null;
  notes?: string[];
};
type Form = Proposal | Rule;
const number = (value: string) =>
  value.includes(".") ? value.replace(/0+$/, "").replace(/\.$/, "") : value;
const amount = (value: Money) => {
  const decimal = number(value.amount),
    precision = decimal.split(".")[1]?.length ?? 0;
  const digits = Math.max(minorUnits(value.commodity), Math.min(precision, 20));
  const formatted = commodityAmount(Number(decimal), value.commodity, digits);
  const exact =
    !isCurrency(value.commodity) ||
    decimal.replace(/[-.]/g, "").length > 15 ||
    value.amount.split(".")[1]?.length !== digits ||
    /^-0(?:\.0+)?$/.test(value.amount);
  return exact ? `${formatted} (${value.amount} ${value.commodity})` : formatted;
};
const moneyKey = (value: Money | null | undefined) =>
  value ? [number(value.amount), value.commodity] : null;
const exactMoney = (value: Money | null | undefined) =>
  value ? [value.amount, value.commodity] : null;
const postingKey = (p: Posting) => [
  p.account,
  moneyKey(p),
  moneyKey(p.cost),
  p.cost?.per ?? "total",
];
const listKey = (values: unknown[]) =>
  values
    .map((value) => JSON.stringify(value))
    .sort()
    .join("\n");
const unchanged = "Amounts and accounts unchanged";
const unknownChanges = (a: object, b: object, shown: string[]) => {
  const old = a as Record<string, unknown>,
    next = b as Record<string, unknown>;
  return [...new Set([...Object.keys(old), ...Object.keys(next)])].some(
    (key) => !shown.includes(key) && JSON.stringify(old[key]) !== JSON.stringify(next[key]),
  );
};

function noteDifference(notes: string[], other: string[]) {
  const remaining = [...other];
  return notes.filter((note) => {
    const index = remaining.indexOf(note);
    if (index === -1) return true;
    remaining.splice(index, 1);
    return false;
  });
}

export function suggestionDiff(before: Form, after: Form, newAccounts?: string[]) {
  const oldEntry = (before as Proposal).entry,
    newEntry = (after as Proposal).entry;
  const old = oldEntry || (before as Rule),
    next = newEntry || { ...(before as Rule), ...(after as Rule) };
  const fields: [string, string, string][] = [];
  const compare = (label: string, a?: string | null, b?: string | null) => {
    if ((a ?? "") !== (b ?? "")) fields.push([label, a || "None", b || "None"]);
  };
  compare("Date", dayLabel(old.date), dayLabel(next.date));
  compare("Description", old.description, next.description);
  compare("Status", old.status, next.status);
  let complete = true,
    originalAmountChanged = false;
  if (oldEntry && newEntry) {
    compare("Payment reference", oldEntry.references?.reference, newEntry.references?.reference);
    const orderIds = (entry: Proposal["entry"]) =>
      entry.references?.["order-id"]?.map((value) => JSON.stringify(value)).join(", ");
    compare("Order references", orderIds(oldEntry), orderIds(newEntry));
    compare("Classification", oldEntry.classification, newEntry.classification);
    const a = oldEntry["original-amount"],
      b = newEntry["original-amount"];
    originalAmountChanged = JSON.stringify(moneyKey(a)) !== JSON.stringify(moneyKey(b));
    if (JSON.stringify(exactMoney(a)) !== JSON.stringify(exactMoney(b)))
      fields.push(["Original amount", a ? amount(a) : "None", b ? amount(b) : "None"]);
    const earlier = oldEntry.extensions ?? {},
      later = newEntry.extensions ?? {};
    for (const group of new Set([...Object.keys(earlier), ...Object.keys(later)])) {
      const a = earlier[group] ?? {},
        b = later[group] ?? {};
      for (const key of new Set([...Object.keys(a), ...Object.keys(b)])) {
        const display = (value: (typeof a)[string]) =>
          typeof value === "boolean"
            ? value
              ? "Yes"
              : "No"
            : value == null
              ? null
              : String(value);
        compare(`${nameLabel(group)} · ${nameLabel(key)}`, display(a[key]), display(b[key]));
      }
    }
    complete =
      !unknownChanges(oldEntry, newEntry, [
        "date",
        "description",
        "status",
        "references",
        "classification",
        "original-amount",
        "notes",
        "postings",
        "extensions",
      ]) &&
      !unknownChanges(oldEntry.references ?? {}, newEntry.references ?? {}, [
        "reference",
        "order-id",
      ]) &&
      !(after as Proposal)["attachment-names"].length &&
      !Object.keys((after as Proposal)["account-metadata"] ?? {}).length;
  } else {
    const a = before as Rule,
      b = next as Rule;
    const schedule = ({ every, interval, "anchor-day": day }: Rule["schedule"]) =>
      `${interval && interval > 1 ? `Every ${interval} ${every}s` : every === "month" ? "Monthly" : "Yearly"}${day ? ` on day ${day}` : ""}`;
    compare("Schedule", schedule(a.schedule), schedule(b.schedule));
    compare(
      "Amount type",
      a.amount === "varies" ? "Varies" : "Same each time",
      b.amount === "varies" ? "Varies" : "Same each time",
    );
    complete =
      b.date === b.schedule.from &&
      !unknownChanges(a, b, [
        "date",
        "description",
        "status",
        "notes",
        "postings",
        "schedule",
        "amount",
      ]) &&
      !unknownChanges(a.schedule, b.schedule, ["every", "interval", "anchor-day", "from"]);
  }
  const oldNotes = (old.notes || []).flatMap((note) => note.split("\n")),
    notes = (next.notes || []).flatMap((note) => note.split("\n"));
  const added = noteDifference(notes, oldNotes),
    removed = noteDifference(oldNotes, notes);
  const reordered =
    JSON.stringify(notes) !== JSON.stringify([...noteDifference(oldNotes, removed), ...added]);
  const accounts = newAccounts ?? (after as Proposal)["new-accounts"] ?? [];
  const financial =
    listKey(old.postings.map(postingKey)) !== listKey(next.postings.map(postingKey));
  const fullPostingKey = (p: Posting) => [
    p.account,
    exactMoney(p),
    exactMoney(p.cost),
    p.cost?.per ?? "total",
    exactMoney(p.assert),
    p.notes ?? [],
  ];
  const postings =
    JSON.stringify(old.postings.map(fullPostingKey)) !==
    JSON.stringify(next.postings.map(fullPostingKey));
  complete =
    complete &&
    [...old.postings, ...next.postings].every(
      (posting: Posting) =>
        !unknownChanges({}, posting, [
          "account",
          "amount",
          "commodity",
          "cost",
          "assert",
          "notes",
        ]) &&
        !unknownChanges({}, posting.cost ?? {}, ["amount", "commodity", "per"]) &&
        !unknownChanges({}, posting.assert ?? {}, ["amount", "commodity"]),
    );
  if (!newEntry && (after as Rule).amount === "varies" && (postings || fields.length))
    complete = false;
  const sameMoney = !financial && !originalAmountChanged && !accounts.length;
  const changed = !!(
    fields.length ||
    postings ||
    added.length ||
    removed.length ||
    reordered ||
    accounts.length
  );
  const summary = [
    ...fields.map(([label]) => `Changes ${label.toLowerCase()}`),
    postings && "Changes amounts or accounts",
    added.length > 0 && `Adds ${plural(added.length, "note")}`,
    removed.length > 0 && `Removes ${plural(removed.length, "note")}`,
    reordered && "Reorders notes",
    accounts.length > 0 && `Creates ${plural(accounts.length, "account")}`,
  ];
  const summaryText = summary.filter(Boolean).join(", ");
  return {
    fields,
    added,
    removed,
    oldNotes,
    notes,
    reordered,
    accounts,
    postings: postings ? [old.postings, next.postings] : [],
    sameMoney,
    complete: complete && changed,
    otherChanges: !complete,
    summary:
      summaryText + (sameMoney ? (summaryText ? ` · ${unchanged.toLowerCase()}` : unchanged) : ""),
  };
}

function PostingList({ postings }: { postings: Posting[] }) {
  return (
    <dl>
      {postings.map((p, index) => (
        <div key={index}>
          <dt>
            {accountLabel(p.account)}
            <small className="live-hint">{p.account}</small>
          </dt>
          <dd>
            {amount(p)}
            {p.cost && ` · ${p.cost.per === "unit" ? "each" : "total cost"} ${amount(p.cost)}`}
            {p.assert && ` · balance ${amount(p.assert)}`}
            {p.notes?.map((note, i) => (
              <div key={i}>{note}</div>
            ))}
          </dd>
        </div>
      ))}
    </dl>
  );
}

export function SuggestionDiff({
  diff,
  limit,
  heading = "Suggested fix",
  detail,
}: {
  diff: ReturnType<typeof suggestionDiff>;
  limit?: string | null;
  heading?: string;
  detail?: string;
}) {
  return (
    <section className="weekly-suggestion inset" aria-label={heading}>
      <h4>{heading}</h4>
      {detail && <p className="live-hint">{detail}</p>}
      {!!diff.fields.length && (
        <dl>
          {diff.fields.map(([label, before, after]) => (
            <div key={label}>
              <dt>{label}</dt>
              <dd>
                {before} → {after}
              </dd>
            </div>
          ))}
        </dl>
      )}
      {!!diff.postings.length && (
        <>
          <p>
            <strong>Current amounts and accounts</strong>
          </p>
          <PostingList postings={diff.postings[0]} />
          <p>
            <strong>Proposed amounts and accounts</strong>
          </p>
          <PostingList postings={diff.postings[1]} />
        </>
      )}
      {(
        [
          [diff.added, "Notes added"],
          [diff.removed, "Notes removed"],
          [diff.accounts.map((account) => `None → ${account}`), "New accounts"],
          [diff.reordered ? diff.oldNotes : [], "Saved note order"],
          [diff.reordered ? diff.notes : [], "Suggested note order"],
        ] as const
      ).map(
        ([rows, title]) =>
          !!rows.length && (
            <div key={title}>
              <p>
                <strong>{title}</strong>
              </p>
              <ul>
                {rows.map((row, index) => (
                  <li key={index}>{row || "Blank line"}</li>
                ))}
              </ul>
            </div>
          ),
      )}
      {diff.sameMoney && <p>Amounts and accounts unchanged</p>}
      {(limit || diff.otherChanges) && (
        <p>{limit && `${limit} `}Open Edit first to review the other changes.</p>
      )}
    </section>
  );
}

export function SuggestionBanner({ before, after }: { before: Form; after: Form }) {
  const { summary } = suggestionDiff(before, after);
  return (
    <section className="live-notice" aria-label="Weekly review suggestion">
      <div>
        <h3>Weekly review suggestion</h3>
        {summary && <p>{summary}</p>}
        <p>Save to apply it and close the finding. Leaving without saving keeps it open.</p>
      </div>
    </section>
  );
}
