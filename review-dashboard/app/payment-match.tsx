import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { request } from "./live/api";
import { requestId } from "./review/api";
import { reviewPost } from "./review/weekly-api";
import { refreshSavedViews } from "./data";
import { accountFieldLabel } from "./account-labels";
import { dayLabel, money } from "./ui";
import "./styles/payment-match.css";

type Part = { index: number; account: string; amount: string };
type Payment = {
  id: string;
  description: string;
  date: string;
  amount: string;
  account: string;
  parts?: Part[];
  changes?: string[];
  also?: { id: string; description: string; amount: string; next_due: string }[];
  /** The unpaid due dates this payment could cover, and what each choice does to the rule. */
  due_dates?: { date: string; next_due: string; skipped: string[] }[];
  linked?: string | null;
  suggested?: string | null;
};
type Match = {
  kind: "rule" | "repayment";
  target: string;
  version: string;
  description: string;
  date: string;
  amount: string;
  currency: string;
  places: number;
  account: string;
  candidates: Payment[];
};
type Props = {
  target: string;
  issue?: string;
  finding?: string;
  label?: string;
  disabled?: boolean;
  onSaved?: () => void;
  payment?: string;
  /** Keeps the button after a match, for a rule that can have more payments to match. */
  again?: boolean;
};

export function MatchButton(props: Props) {
  const [open, setOpen] = useState(false);
  const [saved, setSaved] = useState(false);
  if (saved && !props.again) return <span role="status">Payment matched</span>;
  return (
    <>
      <button
        type="button"
        className="button"
        disabled={props.disabled}
        onClick={() => {
          setSaved(false);
          setOpen(true);
        }}
      >
        {props.label || "Match repayment"}
      </button>
      {saved && <span role="status">Payment matched</span>}
      {open &&
        createPortal(
          <MatchDialog
            {...props}
            close={() => setOpen(false)}
            onSaved={() => {
              setSaved(true);
              props.onSaved?.();
            }}
          />,
          document.body,
        )}
    </>
  );
}

const dates = new Intl.ListFormat("en-GB");
function units(text: string, places: number) {
  if (!/^[0-9]{1,18}(?:\.[0-9]{1,8})?$/.test(text)) return;
  const [whole, part = ""] = text.split(".");
  if (/[1-9]/.test(part.slice(places))) return;
  return BigInt(whole + part.slice(0, places).padEnd(places, "0"));
}

function MatchDialog({
  target,
  issue = "",
  finding,
  onSaved,
  close,
  payment,
}: Props & { close: () => void }) {
  const title = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const [data, setData] = useState<Match>(),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  const [resolves, setResolves] = useState(false);
  const [other, setOther] = useState("");
  const [dueDate, setDueDate] = useState("");
  const [selected, setSelected] = useState(payment || ""),
    [query, setQuery] = useState("");
  const [shares, setShares] = useState<Record<string, string>>({});
  const [limit, setLimit] = useState(20);
  const retry = useRef<{ key: string; operation: string } | null>(null);
  // Closing before the dialog leaves the page returns focus to the button that opened it.
  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);
  useEffect(() => {
    let active = true;
    void request<Match>("payment-matches?" + new URLSearchParams({ target, issue }))
      .then((m) => {
        if (active) setData(m);
      })
      .catch((e) => {
        if (active) setError(e.message);
      });
    return () => {
      active = false;
    };
  }, [target, issue]);
  const rule = data?.kind === "rule";
  const places = data?.places ?? 2;
  const amount = (value: string | number) => money(Number(value), data!.currency);
  const display = (value: bigint) => amount(Number(value) / 10 ** places);
  const parts =
    data?.candidates.flatMap((c) =>
      (c.parts || []).map((p) => ({
        index: p.index,
        amount: p.amount,
        key: c.id + "/" + p.index,
        id: c.id,
      })),
    ) || [];
  const chosen = parts.filter((p) => Object.hasOwn(shares, p.key));
  let total = BigInt(0),
    valid = true;
  for (const part of chosen) {
    const value = units(shares[part.key], places),
      max = units(part.amount, places);
    if (!value || !max || value > max) valid = false;
    else total += value;
  }
  const needed = units(data?.amount || "0", places);
  const left = (needed ?? BigInt(0)) - total;
  const picked = data?.candidates.find((c) => c.id === selected);
  const dues = picked?.due_dates ?? [];
  const due =
    dues.find((d) => d.date === (dueDate || picked?.suggested)) ??
    (dues.length === 1 ? dues[0] : undefined);
  const combinations = due?.date === data?.date ? picked?.also : undefined;
  const ok = rule
    ? !!due && (!combinations || !!other)
    : valid && needed && left === BigInt(0) && (!issue || resolves);
  const show =
    data?.candidates.filter(
      (c) =>
        c.id === selected ||
        c.parts?.some((p) => Object.hasOwn(shares, c.id + "/" + p.index)) ||
        [c.description, c.date, c.account, ...(c.parts || []).map((p) => p.account)]
          .join(" ")
          .toLowerCase()
          .includes(query.trim().toLowerCase()),
    ) || [];
  async function save() {
    if (!ok || busy || !data) return;
    const selection = rule
      ? {
          payment: selected,
          due_date: due!.date,
          ...(combinations && other !== "single" ? { also: other } : {}),
        }
      : chosen.map((p) => ({ id: p.id, index: p.index, amount: shares[p.key] }));
    const key = JSON.stringify(selection);
    if (retry.current?.key !== key) retry.current = { key, operation: requestId() };
    setBusy(true);
    setError("");
    try {
      const result = await reviewPost<{ commit_id: string }>("payment-matches", {
        target,
        issue,
        selection,
        version: data.version,
        operation: retry.current.operation,
      });
      refreshSavedViews(result);
      window.dispatchEvent(new Event("drafts-changed"));
      close();
      onSaved?.();
    } catch (e) {
      setBusy(false);
      setError(e instanceof Error ? e.message : "Could not save the match.");
    }
  }
  return (
    <dialog
      className="payment-match"
      aria-labelledby={title}
      ref={dialog}
      onCancel={(e) => {
        e.preventDefault();
        if (!busy) close();
      }}
      onClose={() => {
        // The browser closes it at a second Escape. Keep it for the result of the save.
        if (busy) dialog.current?.showModal();
      }}
    >
      <header>
        <h2 id={title}>
          {rule ? "Match a saved payment" : data ? "Match repayment" : "Check saved payments"}
        </h2>
        {data && (
          <>
            <strong>
              {data.description} · {amount(data.amount)}
            </strong>
            <p>
              {rule && "Next due "}
              {dayLabel(data.date)} · {accountFieldLabel(data.account)}
            </p>
          </>
        )}
        {!data && !error && <p role="status">Looking for payments…</p>}
      </header>
      {data && (
        <div className="match-options">
          <p>
            {rule
              ? "Choose a payment and the due date it covered. This won’t record another expense."
              : "Select only costs still counted as your spending. Enter the share they repaid for each item. If you already recorded an advance, cancel to avoid counting it twice."}
          </p>
          {!rule && (
            <input
              type="search"
              aria-label="Find a purchase"
              placeholder="Search purchases, categories or dates"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setLimit(20);
              }}
            />
          )}
          {!show.length && (
            <p>No eligible purchases found. Check the date, currency and any existing matches.</p>
          )}
          {show.slice(0, limit).map((c) => {
            const info = (
              <span>
                <strong>
                  {c.description} · {amount(c.amount)}
                </strong>
                <small>
                  {dayLabel(c.date)} · {accountFieldLabel(c.account)}
                </small>
                {c.linked ? (
                  <small>Already covers {dayLabel(c.linked)}. You can move it.</small>
                ) : (
                  !!c.changes?.length && <small>Different {c.changes.join(", ")}</small>
                )}
              </span>
            );
            return (
              <section key={c.id}>
                {rule ? (
                  <label>
                    <input
                      type="radio"
                      name="paid"
                      checked={selected === c.id}
                      onChange={() => {
                        setSelected(c.id);
                        setDueDate("");
                        setOther("");
                      }}
                    />
                    {info}
                  </label>
                ) : (
                  info
                )}
                {rule && selected === c.id && (dues.length > 1 || !due) && (
                  <fieldset>
                    <legend>Which due date did it cover?</legend>
                    {dues.map((d) => (
                      <label key={d.date}>
                        <input
                          type="radio"
                          name="due"
                          checked={due?.date === d.date}
                          onChange={() => {
                            setDueDate(d.date);
                            setOther("");
                          }}
                        />
                        <span>
                          {dayLabel(d.date)}
                          <small>
                            {d.date === data.date
                              ? "Next due"
                              : d.date < data.date
                                ? "Earlier, no payment yet"
                                : "Later"}
                          </small>
                        </span>
                      </label>
                    ))}
                  </fieldset>
                )}
                {selected === c.id && combinations && (
                  <fieldset>
                    <legend>This payment equals two expected charges. What did it cover?</legend>
                    {combinations.map((r) => (
                      <label key={r.id}>
                        <input
                          type="radio"
                          name="scope"
                          checked={other === r.id}
                          onChange={() => setOther(r.id)}
                        />
                        <span>
                          Both this and {r.description} · {amount(r.amount)}
                          <small>Also move its next due date to {dayLabel(r.next_due)}.</small>
                        </span>
                      </label>
                    ))}
                    <label>
                      <input
                        type="radio"
                        name="scope"
                        checked={other === "single"}
                        onChange={() => setOther("single")}
                      />
                      Only {data.description}
                    </label>
                  </fieldset>
                )}
                {c.parts?.map((p) => {
                  const key = c.id + "/" + p.index,
                    checked = Object.hasOwn(shares, key);
                  const value = units(shares[key] || "", places),
                    max = units(p.amount, places);
                  const category = accountFieldLabel(p.account);
                  return (
                    <div key={key}>
                      <label>
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => {
                            const next = { ...shares };
                            if (checked) delete next[key];
                            else next[key] = p.amount;
                            setShares(next);
                          }}
                        />
                        {category} · {amount(p.amount)}
                      </label>
                      {checked && (
                        <label className="match-share">
                          Repaid
                          <input
                            type="text"
                            inputMode="decimal"
                            aria-label={"Repaid for " + category + " on " + c.description}
                            value={shares[key]}
                            onChange={(e) => setShares({ ...shares, [key]: e.target.value })}
                          />
                          <span>
                            {value && max && value <= max
                              ? "Your share " + display(max - value)
                              : "Check amount"}
                          </span>
                        </label>
                      )}
                    </div>
                  );
                })}
              </section>
            );
          })}
          {show.length > limit && (
            <button type="button" className="text-button" onClick={() => setLimit(limit + 20)}>
              {rule ? "Show more payments" : "Show more purchases"}
            </button>
          )}
        </div>
      )}
      <footer>
        {data &&
          (rule ? (
            <div className="match-outcome" role="status">
              {due ? (
                <>
                  <strong>
                    {due.next_due === data.date ? "Next due stays " : "Next due becomes "}
                    {dayLabel(due.next_due)}
                  </strong>
                  {dues.length === 1 && due.date !== data.date && (
                    <p>It covers {dayLabel(due.date)}.</p>
                  )}
                  {!!due.skipped.length && (
                    <p>
                      {due.skipped.length > 3
                        ? `${due.skipped.length} due dates from ${dayLabel(due.skipped[0])}`
                        : dates.format(due.skipped.map((d) => dayLabel(d)))}{" "}
                      will be skipped without a payment.
                    </p>
                  )}
                  {picked?.linked && !due.skipped.includes(picked.linked) && (
                    <p>{dayLabel(picked.linked)} will have no payment.</p>
                  )}
                </>
              ) : (
                <p>{picked ? "Choose the due date it covered." : "Choose a payment."}</p>
              )}
            </div>
          ) : (
            <>
              <strong aria-live="polite">
                {!valid
                  ? "Check the selected amounts"
                  : left === BigInt(0)
                    ? "Fully matched · " + display(total)
                    : left > BigInt(0)
                      ? display(left) + " left to match"
                      : display(-left) + " over the repayment"}
              </strong>
              <p>
                Spending on the purchase dates falls by {display(total)}. Bank and card amounts stay
                the same.
              </p>
            </>
          ))}
        {issue && data && (
          <label>
            <input
              type="checkbox"
              checked={resolves}
              onChange={(e) => setResolves(e.target.checked)}
            />
            This match resolves “{finding}”.
          </label>
        )}
        {error && <p role="alert">{error}</p>}
        <div className="match-actions">
          <button type="button" className="button" disabled={busy} onClick={close}>
            Cancel
          </button>
          <button
            type="button"
            className="button primary"
            disabled={!ok || busy}
            onClick={() => void save()}
          >
            {busy
              ? "Saving…"
              : issue
                ? "Apply and resolve"
                : rule
                  ? combinations && other && other !== "single"
                    ? "Link both rules"
                    : picked?.linked
                      ? "Move payment"
                      : "Link payment"
                  : "Apply match"}
          </button>
        </div>
      </footer>
    </dialog>
  );
}

export function ForecastMatches({ payment }: { payment?: string }) {
  const [rules, setRules] = useState<Match[]>([]);
  const [error, setError] = useState(false);
  useEffect(() => {
    let current = true,
      token = 0;
    const load = () => {
      const attempt = ++token;
      void request<{ rules: Match[] }>(
        "payment-matches" + (payment ? "?" + new URLSearchParams({ payment }) : ""),
      )
        .then((result) => {
          if (current && token === attempt) {
            setRules(result.rules);
            setError(false);
          }
        })
        .catch(() => {
          if (current && token === attempt) setError(true);
        });
    };
    load();
    window.addEventListener("drafts-changed", load);
    return () => {
      current = false;
      window.removeEventListener("drafts-changed", load);
    };
  }, [payment]);
  if (error && !payment)
    return (
      <p role="status">
        Couldn’t check for saved payments. Open Rules to check an individual payment.
      </p>
    );
  if (!rules.length) return null;
  return (
    <section className="panel forecast-matches">
      <strong>
        {payment ? "Does this payment cover a rule?" : "Possible payments already recorded"}
      </strong>
      {rules.map((r) => (
        <div key={r.target}>
          <span>
            {r.description} · due {dayLabel(r.date)} · {money(Number(r.amount), r.currency)}
          </span>
          <MatchButton target={r.target} label="Check payment" payment={payment} />
        </div>
      ))}
    </section>
  );
}
