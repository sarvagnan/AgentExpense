import { useState } from "react";
import { dashboard } from "../data";
import { ErrorText, Dialog, dayLabel } from "../ui";
import { RuleGuess, type UsualBar } from "./rule-guess";
import { validatePiece } from "./persistence";
import { LABELS, SOURCES } from "./builder";
import { type FileChoice, type intakeView, type InterpretedFile } from "./add-intake";
import type { Composer } from "./composer";
export function AddUnderstood({
  composer: c,
  online,
  intake,
  usualBar,
}: {
  composer: Composer;
  online: boolean | null;
  intake: ReturnType<typeof intakeView>;
  usualBar: UsualBar;
}) {
  const [edit, setEdit] = useState<string | null>(null),
    [value, setValue] = useState("");
  const editError = edit ? validatePiece(edit, value) : "";
  const { files, words, statement, wordsOnlyStatement, checking, expenseWords } = intake;
  const hasUploads = !!c.draft?.files.length || !!c.pending.length;
  const wordsBesideStatements =
    !!c.form.text.trim() && !!files.length && files.every((f) => f.kind === "statement");
  const hasPieces = !!c.form.text.trim() || hasUploads;
  function choice(id: string, next: FileChoice) {
    c.update((form) => ({ ...form, fileChoices: { ...form.fileChoices, [id]: next } }));
  }
  return (
    <section className="panel understood-panel" data-has-pieces={hasPieces}>
      <div className="panel-header">
        <h2>Understood as</h2>
        {hasPieces && (
          <span className="tag">
            {statement
              ? "Statement"
              : files.some((f) => f.kind === "ambiguous")
                ? "Statement or receipt?"
                : c.built.fields.category?.value.startsWith("Income:")
                  ? "Income"
                  : "Expense"}
          </span>
        )}
      </div>
      <div className="understood-body">
        {!hasPieces ? (
          <div className="sentence-empty">
            <p>The pieces will appear here as you type or attach a file.</p>
          </div>
        ) : (
          <>
            {files.map((file) => (
              <FileInterpretation
                key={file.id}
                file={file}
                choice={c.form.fileChoices?.[file.id] || {}}
                onChoice={(next) => choice(file.id, next)}
                password={c.passwords[file.id] || ""}
                onPassword={(password) => c.setPasswords((xs) => ({ ...xs, [file.id]: password }))}
              />
            ))}
            {wordsOnlyStatement ? (
              <>
                <h3>Statement</h3>
                <p>
                  {words?.account
                    ? dashboard.meta.accounts[words.account]?.label
                    : "Bank or card statement"}
                </p>
                <p className="live-hint">
                  Attach the statement file to continue. Its currency and printed figures will be
                  checked before anything is applied.
                </p>
              </>
            ) : (
              !c.usualCard &&
              (!files.length || files.some((f) => f.kind === "receipt") || expenseWords) && (
                <div className="expense-interpretation">
                  <div
                    className="interpretation-sentence"
                    role="group"
                    aria-label="Expense details"
                  >
                    {["what", "place", "service", "person", "purpose", "amount", "pay", "date"]
                      .filter((k) => c.built.fields[k])
                      .map((key) => (
                        <button
                          key={key}
                          type="button"
                          disabled={c.previewText !== c.form.text}
                          className={`sentence-piece source-${c.built.fields[key].source}`}
                          title={`${LABELS[key]} · ${SOURCES[c.built.fields[key].source]}`}
                          onClick={() => {
                            setEdit(key);
                            setValue(c.built.fields[key].value);
                          }}
                        >
                          {c.built.fields[key].shown}
                        </button>
                      ))}
                  </div>
                  <p className="live-hint">
                    {wordsBesideStatements && "Your words become a separate expense. "}
                    Tap a piece to change it. The agent checks the details.
                  </p>
                </div>
              )
            )}
            {wordsBesideStatements && expenseWords === false && words?.kind === "expense" && (
              <p className="live-hint">
                Your words only describe the statement. With an amount, they become a separate
                expense.
              </p>
            )}
            {!statement && (
              // Hidden, not removed, until the file's details are in: the date, account and
              // amount choices made on the card must survive adding a receipt.
              <div className="rule-guess-slot" hidden={hasUploads && !files.length}>
                <RuleGuess
                  composer={c}
                  bar={usualBar}
                  online={online}
                  hidden={hasUploads && !files.length}
                  checkingFiles={hasUploads && !c.interpretation.value}
                />
              </div>
            )}
            {hasUploads ? (
              <div className="file-check-status" role="status">
                {c.interpretation.error ? (
                  <p className="live-error" tabIndex={0}>
                    {c.interpretation.error}
                  </p>
                ) : checking ? (
                  <p className="live-hint">Checking the file…</p>
                ) : null}
              </div>
            ) : (
              c.interpretation.error && <p className="live-error">{c.interpretation.error}</p>
            )}
          </>
        )}
      </div>
      {edit && (
        <Dialog
          title={`Change ${LABELS[edit].toLowerCase()}`}
          labelId="edit-add-piece"
          initialFocus="input,select"
          onClose={() => setEdit(null)}
        >
          <form
            className="piece-editor"
            onSubmit={(e) => {
              e.preventDefault();
              if (editError) return;
              c.update((form) => ({ ...form, edits: { ...form.edits, [edit]: value } }));
              setEdit(null);
            }}
          >
            <label>
              {LABELS[edit]}
              {edit === "pay" ? (
                <select className="field" value={value} onChange={(e) => setValue(e.target.value)}>
                  <option value="">Choose an account</option>
                  {Object.entries(dashboard.meta.accounts)
                    .filter(
                      ([a, m]) =>
                        m.kind && (m.kind !== "person" || a === c.built.fields.pay?.value),
                    )
                    .map(([a, m]) => (
                      <option key={a} value={a}>
                        {m.label || a} · {m.currency}
                      </option>
                    ))}
                </select>
              ) : (
                <input
                  className="field"
                  value={value}
                  type={edit === "date" ? "date" : "text"}
                  onChange={(e) => setValue(e.target.value)}
                />
              )}
            </label>
            <ErrorText className="live-error">{editError}</ErrorText>
            <div className="piece-actions">
              <button className="button" type="button" onClick={() => setEdit(null)}>
                Cancel
              </button>
              <button className="button primary" disabled={!!editError}>
                Use this
              </button>
            </div>
          </form>
        </Dialog>
      )}
    </section>
  );
}
function FileInterpretation({
  file: f,
  choice,
  onChoice,
  password,
  onPassword,
}: {
  file: InterpretedFile;
  choice: FileChoice;
  onChoice: (next: FileChoice) => void;
  password: string;
  onPassword: (value: string) => void;
}) {
  const [adding, setAdding] = useState(false),
    [choosing, setChoosing] = useState(false),
    [name, setName] = useState(""),
    [kind, setKind] = useState("bank");
  const accounts = Object.entries(dashboard.meta.accounts).filter(
    ([, m]) =>
      ["bank", "card"].includes(m.kind || "") && (!f.currency || m.currency === f.currency),
  );
  const useAs =
    f.can_choose_kind && f.kind !== "ambiguous" ? (
      <button
        type="button"
        className="text-button"
        onClick={() =>
          onChoice({ ...choice, kind: f.kind === "statement" ? "receipt" : "statement" })
        }
      >
        Use as {f.kind === "statement" ? "receipt" : "statement"}
      </button>
    ) : null;
  return (
    <article className="file-interpretation">
      <strong>{f.name}</strong>
      {f.kind === "ambiguous" ? (
        <>
          <p>Is this a statement or a receipt?</p>
          <div className="statement-actions">
            <button className="button" onClick={() => onChoice({ ...choice, kind: "statement" })}>
              Statement
            </button>
            <button className="button" onClick={() => onChoice({ ...choice, kind: "receipt" })}>
              Receipt
            </button>
          </div>
        </>
      ) : f.kind === "receipt" ? (
        <p>Receipt · the agent reads its details</p>
      ) : (
        <>
          <h3>Statement</h3>
          <dl className="interpretation-details">
            <dt>Account</dt>
            <dd>{f.account_label || "Choose the account below"}</dd>
            <dt>Period</dt>
            <dd>
              {f.start && f.end
                ? `${dayLabel(f.start)} – ${dayLabel(f.end)}`
                : "Read from the file"}
            </dd>
            <dt>Currency</dt>
            <dd>{f.currency || "Read from the file"}</dd>
            <dt>Reader</dt>
            <dd>
              {f.reader
                ? f.builtin
                  ? "Read by the built-in reader"
                  : `Read by ${f.reader_name}`
                : "Will be read by the agent"}
            </dd>
          </dl>
          <p className="live-hint">
            {f.checks
              .map(
                (check) =>
                  ({
                    printed_totals: "Printed totals",
                    running_balance: "Running balance",
                    source_values: "Source values",
                  })[check] || check,
              )
              .join(" · ")}
            {f.checks.length ? " will be checked." : ""}
          </p>
          {((f.account && !f.mismatch) || useAs) && (
            <div className="quiet-actions">
              {f.account && !f.mismatch && (
                <button className="text-button" onClick={() => setChoosing(!choosing)}>
                  Change account
                </button>
              )}
              {useAs}
            </div>
          )}
          {(!f.account || f.mismatch || adding || f.new_account || choosing) && !f.locked && (
            <section className="statement-currency">
              <p className={f.mismatch ? "live-error" : "live-hint"}>
                {f.mismatch
                  ? `The file and account currencies must match. Choose an account in ${f.currency}.`
                  : "Choose the statement account."}
              </p>
              <label className="field-label" htmlFor={`add-account-${f.id}`}>
                {f.currency ? `Account in ${f.currency}` : "Statement account"}
              </label>
              <select
                id={`add-account-${f.id}`}
                className="field"
                value={choice.account || ""}
                onChange={(e) =>
                  onChoice({ ...choice, account: e.target.value, new_account: undefined })
                }
              >
                <option value="">Choose an account</option>
                {accounts.map(([a, m]) => (
                  <option key={a} value={a}>
                    {m.label || a} ({m.currency})
                  </option>
                ))}
              </select>
              {f.currency && (
                <button className="button" onClick={() => setAdding(!adding)}>
                  Add an account in {f.currency}
                </button>
              )}
              {adding && (
                <div className="inline-account form-block">
                  <h3>New account</h3>
                  <label>
                    Kind
                    <select
                      aria-label="Kind"
                      className="field"
                      value={kind}
                      onChange={(e) => {
                        setKind(e.target.value);
                        onChoice({
                          ...choice,
                          new_account: name.trim() ? { kind: e.target.value, name } : undefined,
                        });
                      }}
                    >
                      <option value="bank">Bank</option>
                      <option value="card">Card</option>
                    </select>
                  </label>
                  <label>
                    Name
                    <input
                      className="field"
                      value={name}
                      maxLength={100}
                      onChange={(e) => {
                        setName(e.target.value);
                        onChoice({
                          ...choice,
                          new_account: e.target.value.trim()
                            ? { kind, name: e.target.value }
                            : undefined,
                        });
                      }}
                    />
                  </label>
                  <label>
                    Currency
                    <input className="field" value={f.currency || ""} readOnly />
                  </label>
                  <p className="live-hint">Created when you Continue.</p>
                </div>
              )}
              {f.new_account && (
                <p>
                  New account: {f.new_account.name} ({f.new_account.currency}) · staged until
                  Continue
                </p>
              )}
            </section>
          )}
        </>
      )}
      {f.kind === "receipt" && useAs && <div className="quiet-actions">{useAs}</div>}
      {(f.locked || password || f.password_required) && (
        <label className="statement-password">
          File password
          <input
            type="password"
            className="field"
            autoComplete="off"
            value={password}
            onChange={(e) => onPassword(e.target.value)}
            aria-describedby={`password-hint-${f.id}`}
          />
          <small id={`password-hint-${f.id}`}>Kept in memory only.</small>
        </label>
      )}
      {(f.locked || password || f.password_required) && (
        <div className="file-check-status" role="status">
          {f.error && (
            <p className="live-error" tabIndex={0}>
              {f.error}
            </p>
          )}
        </div>
      )}
    </article>
  );
}
