import { useMemo, useState, type AriaAttributes } from "react";
import { dashboard } from "../data";
import { accountFieldLabel } from "../account-labels";

const NEW = "\u0000new";
/** Every account the ledger knows: declared metadata and every account an entry uses. */
function knownAccounts() {
  const set = new Set(Object.keys(dashboard.meta.accounts));
  for (const entry of dashboard.transactions)
    for (const posting of entry.postings) set.add(posting.account);
  return set;
}
const accountGroups = (known: Set<string>) => {
  const meta = dashboard.meta.accounts,
    all = [...known].sort((a, b) =>
      accountFieldLabel(a, meta).localeCompare(accountFieldLabel(b, meta)),
    );
  return [
    ["Accounts", all.filter((a) => meta[a]?.kind)],
    ["Categories", all.filter((a) => !meta[a]?.kind && a.startsWith("Expenses:"))],
    ["Income", all.filter((a) => !meta[a]?.kind && a.startsWith("Income:"))],
    ["Other", all.filter((a) => !meta[a]?.kind && !/^(Expenses|Income):/.test(a))],
  ] as const;
};
/** A posting's account: chosen by the name the rest of the app shows; the value stays the ledger path.
 * An account the ledger doesn't have yet is typed as an exact path. */
export function AccountField({
  value,
  readOnly,
  onChange,
  attributes,
  existing,
}: {
  value: string;
  readOnly?: boolean;
  onChange: (account: string) => void;
  attributes?: AriaAttributes;
  /** Offers only accounts the ledger already has. */
  existing?: boolean;
}) {
  const [known] = useState(() => {
    const accounts = knownAccounts();
    // A rule can name an account declared after the page's data was built.
    if (existing && value) accounts.add(value);
    return accounts;
  });
  const [typing, setTyping] = useState(() => !existing && !!value && !known.has(value));
  const meta = dashboard.meta.accounts;
  const options = useMemo(
    () =>
      readOnly || typing
        ? null
        : accountGroups(known)
            .filter(([, list]) => list.length)
            .map(([name, list]) => (
              <optgroup key={name} label={name}>
                {list.map((a) => (
                  <option key={a} value={a}>
                    {accountFieldLabel(a, meta)}
                    {meta[a]?.kind && meta[a]?.currency ? ` · ${meta[a].currency}` : ""}
                  </option>
                ))}
              </optgroup>
            )),
    [known, meta, readOnly, typing],
  );
  if (readOnly)
    return (
      <label>
        Account
        <input
          aria-label="Account"
          {...attributes}
          readOnly
          className="field"
          value={value && known.has(value) ? accountFieldLabel(value, meta) : value}
          title={value}
        />
      </label>
    );
  if (typing)
    return (
      <label>
        Account
        <span className="account-path-field">
          <input
            aria-label="Account"
            {...attributes}
            className="field"
            value={value}
            placeholder="Expenses:Category:Name"
            spellCheck={false}
            autoComplete="off"
            onChange={(e) => onChange(e.target.value)}
            required
          />
          <button
            type="button"
            className="button plain"
            onClick={() => {
              setTyping(false);
              if (!known.has(value)) onChange("");
            }}
          >
            Choose from list
          </button>
        </span>
        <small className="live-hint">A new account: its exact ledger path.</small>
      </label>
    );
  return (
    <label>
      Account
      <select
        aria-label="Account"
        {...attributes}
        className="field"
        value={value}
        title={value}
        onChange={(e) => {
          if (e.target.value === NEW) {
            setTyping(true);
            onChange("");
          } else onChange(e.target.value);
        }}
        required
      >
        <option value="">Choose an account</option>
        {options}
        {!existing && <option value={NEW}>New account…</option>}
      </select>
    </label>
  );
}
