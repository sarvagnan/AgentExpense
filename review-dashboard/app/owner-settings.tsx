import { useState, useCallback, useEffect, useMemo, useRef } from "react";
import { json, request } from "./live/api";
import { ErrorText, Icon } from "./ui";
import {
  AgentNotice,
  agentNoticeCopy,
  ReviewerRetry,
  FallbackNotice,
  agentIdentity,
  agentProgram,
  type AgentStatus,
} from "./live/agent-status";
import { AgentSignIn, signsInHere } from "./live/agent-sign-in";
import { requestId } from "./review/api";
import { reloadData } from "./data";
import { AccountPicker, NewAccountFields } from "./account-picker";
import { accountFieldLabels, searchText } from "./account-labels";
import type { AccountMetadata } from "./account-metadata";
import { lineChanges } from "./line-diff";
import { parseAmount, typedAmount } from "./amount-input";
import { today, formatTimestamp } from "./date-time";
import currencies from "../../schema/currencies.json";

type Profile = { connection?: number; adapter: string; model: string; effort: string };
type Reading = {
  id: string;
  date: string;
  ledgerStatus: string;
  payment: string;
  litres: number;
  cost: number;
  tripKm: number;
};
type Statement = {
  reader: string;
  identifier: string;
  columns?: Record<string, string | number>;
  header_row?: number;
  date_format?: string;
};
type Account = {
  kind?: AccountMetadata["kind"];
  label?: string;
  aliases?: string[];
  currency?: string;
  statement?: Statement;
  category?: string;
};
type LedgerSettings = {
  version: string;
  currency: string;
  accounts: Record<string, Account>;
  readers: { id: string; name: string; kinds: string[]; extensions: string[] }[];
  instructions: string | null;
  rulesFile: string | null;
  openings: Record<string, string>;
  start?: string;
  excluded: string[];
  locale: string;
  extensions: Record<string, boolean>;
  investments: false | { prices?: string };
  commodities: string[];
  funds: Record<string, string[]>;
  readings: Reading[] | null;
  choices: (Profile & { index: number; addAllowed: boolean; reviewAllowed: boolean })[];
  agents: Profile[];
  selected: number[] | null;
  fallbacks?: { add?: number[]; review?: number[] };
  profileVersion: string;
  discovery?: boolean;
  unavailable?: string[];
  history: string;
  format: number;
  appVersion: string;
  lastSnapshot: string | null;
  snapshot: boolean;
  currentSnapshot: boolean;
  updates: boolean;
  fuelReady: boolean;
  latest: Record<string, { date: string; amount: string; currency: string }>;
  priceStatus: string | null;
};
type Candidate = {
  key: string;
  description: string;
  before: string | null;
  after: string;
  schedule: { every: string; interval?: number };
  postings: { account: string; amount: string; commodity: string }[];
};
type Sample = {
  number: number;
  date: string;
  description: string;
  direction: string;
  amount: string;
};
type Body = Record<string, unknown>;
const send = <T,>(body: Body) => request<T>("settings/owner", json("POST", body), 180000);
const columns = [
  "date",
  "description",
  "amount",
  "debit",
  "credit",
  "reference",
  "direction",
  "identifier",
  "foreign_amount",
  "foreign_currency",
  "balance",
  "currency",
];
const connection = (p: Profile) =>
  providerName(p.adapter) + (p.connection ? " · connection " + p.connection : "");
const profile = (p: Profile) =>
  [connection(p), p.model, p.effort === "default" ? "provider default" : p.effort].join(" · ");
function field(
  name: string,
  label: string,
  value: string | number = "",
  type = "text",
  required = false,
) {
  return (
    <label key={name}>
      {label}
      <input
        className="field"
        name={name}
        type={type}
        defaultValue={value}
        required={required}
        maxLength={140}
      />
    </label>
  );
}
const option = (v: string) => (
  <option value={v} key={v}>
    {v}
  </option>
);
function check(name: string, title: string, checked = false, value = "yes") {
  return (
    <label className="owner-check" key={value}>
      <input type="checkbox" name={name} value={value} defaultChecked={checked} />
      {title}
    </label>
  );
}
function localePreview(locale: string) {
  try {
    return (
      new Intl.NumberFormat(locale || undefined).format(1234567.89) +
      " · " +
      new Intl.DateTimeFormat(locale || undefined, { dateStyle: "long" }).format(new Date())
    );
  } catch {
    return "Check the language and region.";
  }
}
function AccountFields({ data: d, area }: { data: LedgerSettings; area: string }) {
  const names = useMemo(
    () =>
      Object.keys(d.accounts).filter((n) =>
        area === "category"
          ? n.startsWith("Expenses:")
          : d.accounts[n].kind &&
            (area !== "reader" || d.readers.some((r) => r.kinds.includes(d.accounts[n].kind!))),
      ),
    [area, d.accounts, d.readers],
  );
  const allowed = useMemo(() => new Set(names), [names]);
  const allow = useCallback((path: string) => allowed.has(path), [allowed]);
  const [name, setName] = useState(names[0] || "");
  const [editing, setEditing] = useState(false);
  const a = d.accounts[name];
  if (!names.length) return <p>Create a compatible account first.</p>;
  const opening = d.openings[name];
  return (
    <>
      <AccountPicker
        label={area === "category" ? "Expense category" : "Account"}
        name="account"
        metadata={d.accounts}
        existing
        allow={allow}
        value={name}
        disabled={editing}
        onChange={setName}
      />
      {a && (
        <div key={name} className="settings-section" onChange={() => setEditing(true)}>
          {area === "account" && (
            <>
              {field("label", "Display name", a.label || "")}
              {field(
                "aliases",
                "Words the agent can recognise, separated by commas",
                a.aliases?.join(", "),
              )}
              <p>The account path stays the same on every payment.</p>
            </>
          )}
          {area === "category" && (
            <>
              {field("category", "Report group", a.category || "")}
              <p>
                Past and future reports use this group. Leave blank to inherit the parent group.
              </p>
              <ul>
                {names
                  .filter(
                    (n) =>
                      n === name ||
                      (n.startsWith(name + ":") &&
                        !names.some(
                          (p) =>
                            p.startsWith(name + ":") &&
                            (n === p || n.startsWith(p + ":")) &&
                            d.accounts[p].category,
                        )),
                  )
                  .map((n) => (
                    <li key={n}>{n}</li>
                  ))}
              </ul>
            </>
          )}
          {area === "reader" && <ReaderFields data={d} account={a} />}
          {area === "opening" && (
            <>
              <label>
                Opening date
                <input
                  type="date"
                  className="field"
                  name="start"
                  readOnly={!!(d.start || opening)}
                  defaultValue={d.start || today()}
                  max={today()}
                  required
                />
              </label>
              {field(
                "amount",
                "Opening balance in " + a.currency,
                opening && typedAmount(opening, a.currency!, d.locale || undefined),
                "text",
                true,
              )}
              {opening && <input type="hidden" name="previous" value={opening} />}
              <p>
                Use a positive amount for money owed on cards and loans. Earlier statement rows are
                reflected in this balance.
                {opening &&
                  " This corrects the balance the account started with. A later confirmed balance must still agree."}
              </p>
            </>
          )}
        </div>
      )}
    </>
  );
}
function ReaderFields({ data, account }: { data: LedgerSettings; account: Account }) {
  const statement = account.statement;
  const [reader, setReader] = useState(statement?.reader || "");
  const old = reader === statement?.reader ? statement : null;
  const [reset, setReset] = useState(false);
  const installed = data.readers.filter((r) => r.kinds.includes(account.kind || ""));
  return (
    <>
      <label>
        Statement reader
        <select
          className="field"
          name="reader"
          value={reader}
          onChange={(e) => {
            setReader(e.target.value);
            setReset(false);
          }}
        >
          <option value="">No reader</option>
          {installed.map((r) => (
            <option key={r.id} value={r.id}>
              {r.name}
            </option>
          ))}
        </select>
      </label>
      {reader ? (
        <div key={reader} className="settings-section">
          {field(
            "identifier",
            old?.identifier
              ? "New printed identifier, blank keeps " + old.identifier
              : "Printed identifier, if present",
          )}
          {old?.identifier && check("forget", "Forget the saved identifier")}
          {["generic-csv", "generic-sheet"].includes(reader) && (
            <>
              <p>
                Match the header names exactly. Choose either a single amount or separate debit and
                credit columns.
              </p>
              <label className="owner-check">
                <input
                  type="checkbox"
                  name="reset"
                  checked={reset}
                  onChange={(e) => setReset(e.target.checked)}
                />
                Forget saved mapping for future imports
              </label>
              {!reset && (
                <div className="owner-grid">
                  {columns.map((k) =>
                    field(
                      "column-" + k,
                      k[0].toUpperCase() + k.slice(1).replaceAll("_", " "),
                      old?.columns?.[k] ?? "",
                    ),
                  )}
                  {field("date_format", "Date pattern", old?.date_format || "%Y-%m-%d")}
                  {field("header_row", "Header row", old?.header_row || 1, "number")}
                </div>
              )}
            </>
          )}
          <label>
            Optional sample, up to 2 MB
            <input
              className="field"
              type="file"
              name="sample"
              accept={installed.find((r) => r.id === reader)?.extensions.join(",")}
            />
          </label>
          <p>
            Preview reads up to five transactions. The server discards the sample without importing
            it.
          </p>
        </div>
      ) : (
        <p>Saving removes the reader and saved mapping. Filed statements stay in the ledger.</p>
      )}
    </>
  );
}
function CreateAccount({
  currency,
  accounts,
}: {
  currency: string;
  accounts: LedgerSettings["accounts"];
}) {
  const [kind, setKind] = useState("bank");
  const labels = useMemo(() => accountFieldLabels(accounts), [accounts]);
  return (
    <>
      <label>
        Kind
        <select
          className="field"
          name="kind"
          value={kind}
          onChange={(e) => setKind(e.target.value)}
        >
          {["bank", "card", "cash", "wallet", "loan", "investment", "person", "points"].map(option)}
          <option value="">Category</option>
        </select>
      </label>
      {kind && (
        <>
          {field("label", "Display name", "", "text", true)}
          {kind === "points" ? (
            field("currency", "Points programme code, such as CLUBPTS", "", "text", true)
          ) : (
            <label>
              Currency
              <select className="field" name="currency" defaultValue={currency}>
                {currencies.map(option)}
              </select>
            </label>
          )}
          {field("aliases", "Words the agent can recognise, separated by commas")}
        </>
      )}
      {kind ? (
        field("account", "Custom account path, optional")
      ) : (
        <NewAccountFields paths={labels} />
      )}
    </>
  );
}

function InvestmentFields({ data: d, area }: { data: LedgerSettings; area: string }) {
  const [item, setItem] = useState(
    d.commodities.find((c) => !currencies.includes(c)) || d.commodities[0] || "",
  );
  const mapped = d.funds[item] || [];
  const current = d.investments ? d.investments.prices || "manual" : "off";
  if (area === "investments")
    return (
      <>
        <label>
          Investment views
          <select className="field" defaultValue={current} name="source">
            <option value="off">Hidden · stop price processing</option>
            <option value="manual">Show · manual prices</option>
            <option value="mutual-fund-nav">Show · mutual fund prices</option>
          </select>
        </label>
        <p>
          Hiding investments preserves transactions and recorded prices. Automatic price updates are
          set up on the computer that runs AgentExpense.
        </p>
      </>
    );
  return (
    <>
      {area === "refresh" ? (
        <p>
          {current === "mutual-fund-nav"
            ? "Checking now contacts the configured source for the mapped holdings."
            : "Select the mutual fund price source to check automatically."}{" "}
          {d.priceStatus}
        </p>
      ) : (
        <>
          <label>
            Holding
            <select
              className="field"
              name="commodity"
              value={item}
              onChange={(e) => setItem(e.target.value)}
            >
              {d.commodities.map(option)}
            </select>
          </label>
          <div key={item} className="settings-section">
            {area === "fund" ? (
              <>
                {field("house", "Fund house code", mapped[0])}
                {field("scheme", "Scheme code", mapped[1])}
                {field("isin", "Security identifier", mapped[2])}
                {mapped.length > 0 && check("remove", "Remove this mapping")}
              </>
            ) : (
              <>
                {field("day", "Price date", today(), "date", true)}
                {field("amount", "Price per unit", "", "text", true)}
                <label>
                  Currency
                  <select className="field" name="currency" defaultValue={d.currency}>
                    {d.commodities.filter((c) => currencies.includes(c) && c !== item).map(option)}
                  </select>
                </label>
              </>
            )}
          </div>
        </>
      )}
      <h4>Latest prices</h4>
      <ul>
        {d.commodities
          .filter((c) => !currencies.includes(c) || d.latest[c] || d.funds[c])
          .map((c) => (
            <li key={c}>
              {c} ·{" "}
              {d.latest[c]
                ? [d.latest[c].date, d.latest[c].amount, d.latest[c].currency].join(" · ")
                : "No price"}{" "}
              {!d.funds[c] && " · No mapping"}
            </li>
          ))}
      </ul>
    </>
  );
}
function FuelFields({ data: d }: { data: LedgerSettings }) {
  const [id, setId] = useState("");
  const row = d.readings?.find((r) => r.id === id);
  return (
    <>
      <label>
        Reading
        <select className="field" name="id" value={id} onChange={(e) => setId(e.target.value)}>
          <option value="">New reading</option>
          {d.readings
            ?.filter((r) => r.ledgerStatus === "Unlinked")
            .map((r) => (
              <option key={r.id} value={r.id}>
                {r.date} · {r.litres} L · {r.payment}
              </option>
            ))}
        </select>
      </label>
      <p>Change linked readings from the expense to keep both records together.</p>
      <div className="owner-grid" key={id}>
        {field("date", "Date", row?.date || today(), "date", true)}
        {field("payment", "Payment description", row?.payment)}
        {field("litres", "Litres", row?.litres, "text", true)}
        {field("tripKm", "Trip in km", row?.tripKm, "text", true)}
        {field("cost", "Cost", row?.cost, "text", true)}
      </div>
    </>
  );
}
function FuelSetup() {
  const [info, setInfo] = useState<{
    fields: string[];
    listed: boolean;
    log: boolean;
    affected: number;
  }>();
  const [message, setMessage] = useState("");
  async function inspect() {
    setMessage("Checking saved entries…");
    try {
      setInfo(await send({ action: "fuel-setup" }));
      setMessage("");
    } catch {
      setMessage(
        "The ledger couldn’t be checked. Try again. If it keeps failing, run make verify-data in the AgentExpense folder.",
      );
    }
  }
  return (
    <div>
      <button className="button" type="button" onClick={() => void inspect()}>
        Preview fuel setup
      </button>
      <div role="status">
        {message ||
          (info && (
            <>
              <p>
                Built-in fields include {info.fields.join(", ")}. The definition is{" "}
                {info.listed ? "enabled" : "disabled"} and the fuel log is{" "}
                {info.log ? "present" : "missing"}.
              </p>
              <p>
                Entries needing an empty fuel group · {info.affected}. To add it, follow
                docs/EXTENSIONS.md in the AgentExpense folder. This preview changes nothing.
              </p>
            </>
          ))}
      </div>
    </div>
  );
}

const providerNames: Record<string, string> = {
  codex: "Codex",
  claude: "Claude",
  openai: "OpenAI-compatible API",
  anthropic: "Anthropic API",
  pi: "Pi",
  opencode: "OpenCode",
};
const providerName = (id: string) => providerNames[id] ?? id;
const sameModel = (a: Profile, b: Profile) =>
  a.adapter === b.adapter && a.connection === b.connection && a.model === b.model;
type Choice = LedgerSettings["choices"][number];

// Model menus choose a starting profile. Only the effort control changes the
// profile within that model, so choosing High never changes the model option.
function initialProfile(options: Choice[]) {
  return (
    options.find((p) => p.effort === "medium") ??
    options.find((p) => p.effort === "default") ??
    options[0]
  );
}

function modelOptions(items: Choice[]) {
  const groups = new Map<string, Map<string, Choice[]>>();
  for (const item of items) {
    const group = groups.get(connection(item)) ?? new Map<string, Choice[]>();
    const options = group.get(item.model) ?? [];
    options.push(item);
    group.set(item.model, options);
    groups.set(connection(item), group);
  }
  return Array.from(groups, ([id, models]) => (
    <optgroup label={id} key={id}>
      {Array.from(models, ([model, options]) => (
        <option key={model} value={initialProfile(options).index}>
          {model}
        </option>
      ))}
    </optgroup>
  ));
}

function ModelChoices({
  data,
  review,
  onDirty,
  status,
}: {
  data: LedgerSettings;
  review: boolean;
  onDirty: (value: boolean) => void;
  status?: AgentStatus;
}) {
  const role = review ? "review" : "add";
  const title = review ? "Review" : "Add";
  const slot = review ? 1 : 0;
  const [primary, setPrimary] = useState(data.selected?.[slot] ?? slot);
  const [chain, setChain] = useState<number[]>(data.fallbacks?.[role] ?? []);
  const current = data.choices[primary];
  // Add and Review may inherit the same profile. Keep the selected index for form submission.
  const distinct = new Map<string, Choice>();
  for (const p of data.choices) {
    if (!(review ? p.reviewAllowed : p.addAllowed)) continue;
    const key = profile(p);
    if (!distinct.has(key) || p.index === primary || chain.includes(p.index)) distinct.set(key, p);
  }
  const allowed = [...distinct.values()];
  const unused = allowed.filter(
    (p) => !sameModel(p, current) && !chain.some((i) => sameModel(p, data.choices[i])),
  );
  const levels = (choice: Choice) => allowed.filter((p) => sameModel(p, choice));
  function effort(choice: Choice, update: (index: number) => void, label: string) {
    const options = levels(choice);
    if (options.length < 2) return null;
    return (
      <label className="model-choice">
        Reasoning effort
        <select
          className="field"
          aria-label={label + " reasoning effort"}
          value={choice.index}
          onChange={(e) => update(Number(e.target.value))}
        >
          {options.map((p) => (
            <option key={p.index} value={p.index}>
              {p.effort === "default"
                ? "Provider default"
                : p.effort[0].toUpperCase() + p.effort.slice(1)}
            </option>
          ))}
        </select>
      </label>
    );
  }
  function move(index: number) {
    const reordered = chain.slice();
    reordered.splice(index - 1, 0, ...reordered.splice(index, 1));
    setChain(reordered);
    onDirty(true);
  }
  return (
    <>
      <label className="model-choice">
        {title} model
        <select
          className="field"
          value={initialProfile(levels(current))?.index ?? ""}
          onChange={(e) => {
            const index = Number(e.target.value);
            setPrimary(index);
            setChain(chain.filter((i) => !sameModel(data.choices[i], data.choices[index])));
          }}
        >
          {modelOptions(allowed)}
        </select>
      </label>
      <input type="hidden" name={role} value={primary} />
      {effort(current, setPrimary, title)}
      <div className="fallback-options">
        <strong>When the usage limit is reached</strong>
        {!chain.length && <p className="live-hint">Wait for the primary model to reset.</p>}
        {chain.map((n, index) => {
          const choice = data.choices[n];
          const route = status?.routing?.find((r) => profile(r) === profile(choice));
          return (
            <div key={connection(choice) + " · " + choice.model} className="fallback-row">
              <input name={role + "Fallbacks"} type="hidden" value={n} />
              <div>
                {index + 1}. {connection(choice)} · {choice.model}
                {effort(
                  choice,
                  (value) => setChain(chain.map((x, i) => (i === index ? value : x))),
                  title + " " + choice.model,
                )}
                {route && (
                  <p className="live-hint">
                    {route.until
                      ? "Retry after " + formatTimestamp(route.until)
                      : route.active
                        ? "Selected for fallback"
                        : route.state === "ready"
                          ? "Ready"
                          : route.state === "unchecked" || route.state === "checking"
                            ? "Checked before use"
                            : route.state}
                  </p>
                )}
              </div>
              {index > 0 && (
                <button
                  type="button"
                  className="text-button"
                  aria-label={"Move " + choice.model + " up"}
                  onClick={() => move(index)}
                >
                  Move up
                </button>
              )}
              <button
                type="button"
                className="text-button"
                aria-label={"Remove " + choice.model}
                onClick={() => {
                  setChain(chain.filter((i) => i !== n));
                  onDirty(true);
                }}
              >
                Remove
              </button>
            </div>
          );
        })}
        {unused.length > 0 && (
          <select
            className="field"
            aria-label={title + " fallback"}
            value=""
            onChange={(e) => setChain([...chain, Number(e.target.value)])}
          >
            <option value="" disabled>
              Add a fallback…
            </option>
            {modelOptions(unused)}
          </select>
        )}
      </div>
    </>
  );
}
/** One sign-in per program: roles that use the same one share it, and Add's notice has its own. */
function offersSignIn(agent: AgentStatus, review: boolean) {
  if (review)
    return signsInHere(agent.reviewer) && agent.reviewer?.adapter?.id !== agent.adapter?.id;
  return signsInHere(agent) && !agentNoticeCopy(agent, "settings")?.signIn;
}
function AgentProfiles({
  data: d,
  agent,
  onDirty,
}: {
  data?: LedgerSettings;
  agent: AgentStatus;
  onDirty: (value: boolean) => void;
}) {
  return (
    <>
      {["Adding expenses", "Weekly review"].map((title, i) => {
        const status = i ? agent.reviewer : agent;
        const running = d?.agents[i];
        const paused = status?.agent_pause;
        return (
          <section key={title} className="model-card">
            <div className="model-heading">
              <span>
                <Icon name={i ? "calendar" : "plus"} />
              </span>
              <div>
                <h3>{title}</h3>
                <p>Primary · {running ? profile(running) : agentIdentity(status) || "Checking…"}</p>
                {agentProgram(status) && <p>{agentProgram(status)}</p>}
                {status?.routing?.[0]?.until && (
                  <p>Retry after {formatTimestamp(status.routing[0].until)}</p>
                )}
              </div>
              {status && (
                <strong
                  className={
                    paused || status.routing?.[0]?.until || status.state !== "ready"
                      ? "model-warning"
                      : "model-ready"
                  }
                >
                  {status.routing?.[0]?.until || paused?.kind === "usage_limit"
                    ? "Usage limit"
                    : paused
                      ? "Paused"
                      : status.state}
                </strong>
              )}
            </div>
            <FallbackNotice status={status} review={i === 1} />
            {paused && i === 1 ? (
              <div className="model-pause">
                <strong>Your answers stay in Queue.</strong>
                <ReviewerRetry pause={paused} />
              </div>
            ) : i === 0 ? (
              <AgentNotice status={status} place="settings" />
            ) : (
              status &&
              status.state !== "ready" && (
                <p className="model-pause">
                  {status.state === "signed out"
                    ? "The reviewer isn’t signed in."
                    : status.adapter?.program_problem ||
                      status.reason ||
                      (status.state === "checking"
                        ? "Checking reviewer availability…"
                        : "Reviewer availability has not been confirmed.")}
                </p>
              )
            )}
            {status && offersSignIn(agent, i === 1) && (
              <AgentSignIn
                key={status.adapter?.id}
                status={status}
                again={status.state !== "signed out" && paused?.kind !== "auth"}
              />
            )}
            {d && d.choices.length > 0 && (
              <ModelChoices review={i === 1} data={d} onDirty={onDirty} status={status} />
            )}
          </section>
        );
      })}
      {d && (
        <p className="live-hint">
          {d.choices.length
            ? "Checking new choices uses model quota and fictional data. If a check fails, your settings stay unchanged. Changes apply to the next request."
            : agent.profile_overrides?.length
              ? "Server overrides prevent model selection."
              : "There are no other models to choose from. Add them under availableAgents in local.json."}
        </p>
      )}
    </>
  );
}
function ExcludedCategories({ data, categories }: { data: LedgerSettings; categories: string[] }) {
  const [query, setQuery] = useState("");
  const labels = useMemo(() => accountFieldLabels(data.accounts), [data.accounts]);
  const rows = useMemo(
    () =>
      Array.from(new Set([...categories, ...data.excluded]), (name) => ({
        name,
        label: labels.get(name) ?? name,
        search: searchText(
          `${name} ${labels.get(name) ?? ""} ${data.accounts[name]?.aliases?.join(" ") ?? ""}`,
        ),
      })),
    [categories, data.accounts, data.excluded, labels],
  );
  const terms = searchText(query).trim().split(/\s+/);
  return (
    <>
      <p>
        Prevent automatic matches for the categories you select and their subcategories. Existing
        rules stay unchanged.
      </p>
      <label>
        Filter categories
        <input
          className="field"
          type="search"
          value={query}
          onChange={(event) => {
            event.stopPropagation();
            setQuery(event.target.value);
          }}
        />
      </label>
      {rows.map(({ name, label, search }) => (
        <div key={name} hidden={!terms.every((term) => search.includes(term))}>
          {check("excluded", label, data.excluded.includes(name), name)}
        </div>
      ))}
    </>
  );
}

function Fields({ data: d, area }: { data: LedgerSettings; area: string }) {
  const [locale, setLocale] = useState(d.locale);
  const [extra, setExtra] = useState(Object.keys(d.extensions)[0]);
  const categories = useMemo(
    () => Object.keys(d.accounts).filter((name) => name.startsWith("Expenses:")),
    [d.accounts],
  );
  switch (area) {
    case "instructions":
      return d.instructions === null ? (
        <p>
          This older ledger can send the entire instructions file to Add. To edit your rules here,
          first add a “Rules for entries” heading to its AGENTS.md.
        </p>
      ) : (
        <>
          <p>
            Add and weekly review use these personal rules alongside the general bookkeeping policy.
            Leave passwords and sign-in details out.
          </p>
          <label>
            Rules for entries
            <textarea
              className="field"
              rows={8}
              name="text"
              maxLength={12000}
              defaultValue={d.instructions}
            />
          </label>
        </>
      );
    case "rules-file":
      return d.rulesFile === null ? (
        <p>This ledger has no AGENTS.md file.</p>
      ) : (
        <>
          <p>
            The ledger’s AGENTS.md: your rules for agents that work on the ledger directly. Add and
            weekly review read only its Rules for entries section, so keep that heading.
          </p>
          <label>
            AGENTS.md
            <textarea
              className="field rules-file"
              rows={24}
              name="text"
              maxLength={100000}
              spellCheck={false}
              defaultValue={d.rulesFile}
            />
          </label>
        </>
      );
    case "locale":
      return (
        <>
          <label>
            Language and region
            <input
              className="field"
              name="locale"
              placeholder="Browser default"
              value={locale}
              onChange={(e) => setLocale(e.target.value)}
            />
          </label>
          <p>{localePreview(locale)}</p>
          <p>
            Use a language tag such as en-GB or leave blank for browser defaults. Times remain local
            to each viewer.
          </p>
        </>
      );
    case "history":
      return (
        <p>
          {d.history === "missing"
            ? "No older journal is set up, or it can’t be read."
            : d.history === "on"
              ? "Agents can search the older journal. Withdraw access for future runs."
              : "Older history is disabled. Allowing access lets future runs send matching records from your older journal to the configured provider."}
        </p>
      );
    case "account":
    case "reader":
    case "category":
    case "opening":
      return <AccountFields data={d} area={area} />;
    case "create":
      return <CreateAccount currency={d.currency} accounts={d.accounts} />;
    case "exclude":
      return <ExcludedCategories data={d} categories={categories} />;
    case "backfill":
      return (
        <p>
          Find schedules in confirmed payments. Review the proposed recurring payments and choose
          which rules to create.
        </p>
      );
    case "catch-up":
      return (
        <p>Advance due dates past payments already recorded. This creates no new transactions.</p>
      );
    case "extension":
      return (
        <>
          {extra && (
            <>
              <label>
                Installed field
                <select
                  className="field"
                  name="name"
                  value={extra}
                  onChange={(e) => setExtra(e.target.value)}
                >
                  {Object.keys(d.extensions).map(option)}
                </select>
              </label>
              <div key={extra}>
                {check("ask", "Ask Add to fill this field", d.extensions[extra])}
              </div>
            </>
          )}
          <p>
            Existing values are kept. To add a field of your own, see docs/EXTENSIONS.md in the
            AgentExpense folder.
          </p>
          <p>
            {d.fuelReady
              ? "Fuel tracking is ready."
              : "Fuel tracking isn’t set up yet. Preview what it needs."}
          </p>
          <FuelSetup />
        </>
      );
    case "fuel":
      return d.fuelReady ? (
        <FuelFields data={d} />
      ) : (
        <p>See Fields for Add for setup requirements.</p>
      );
    case "system":
      return (
        <>
          <h3>AgentExpense {d.appVersion}</h3>
          <p>
            Ledger format {d.format} · Settings readable · {d.readers.length} statement readers
            installed
          </p>
          <p>
            Daily update checks are {d.updates ? "on" : "off"}. Every save is checked, and a problem
            shows in Queue.
          </p>
        </>
      );
    case "diagnostics":
      return (
        <>
          <h3>Backups</h3>
          <p>
            {d.snapshot
              ? d.lastSnapshot
                ? "Last local snapshot " +
                  formatTimestamp(d.lastSnapshot) +
                  (d.currentSnapshot
                    ? " · matches the latest ledger revision"
                    : " · newer changes pending")
                : "No local snapshot recorded."
              : "No snapshot folder is set up. Add one under snapshots in local.json."}
          </p>
          <p>A local snapshot cannot confirm that an external backup finished.</p>
        </>
      );
    case "journal":
      return (
        <p>
          Download the full accounting journal with private transaction history. Keep it somewhere
          safe. This export cannot restore the ledger or its evidence.
        </p>
      );
    default:
      return <InvestmentFields area={area} data={d} />;
  }
}
function changes(area: string, d: LedgerSettings, f: FormData) {
  const b: Body = Object.fromEntries(f.entries());
  delete b.sample;
  if (area === "instructions") b.previous = d.instructions;
  if (area === "rules-file") b.previous = d.rulesFile;
  if (area === "opening") {
    const currency = d.accounts[String(b.account)].currency!;
    const parsed = parseAmount(String(b.amount ?? ""), currency, d.locale || undefined);
    if (parsed.value === null) throw Error(parsed.error || "Enter an opening balance.");
    b.amount = parsed.value;
    b.localDay = today();
  }
  if (area === "exclude") b.excluded = f.getAll("excluded");
  if (area === "agents")
    Object.assign(b, {
      add: Number(b.add),
      review: Number(b.review),
      profileVersion: d.profileVersion,
      reviewFallbacks: f.getAll("reviewFallbacks").map(Number),
      addFallbacks: f.getAll("addFallbacks").map(Number),
    });
  if (area === "history")
    Object.assign(b, { allow: d.history === "off", previouslyDisabled: d.history === "off" });
  if (area === "extension") b.ask = f.has("ask");
  if (area === "fund") b.remove = f.has("remove");
  if (area === "reader") {
    b.forget = f.has("forget");
    if (["generic-csv", "generic-sheet"].includes(String(b.reader))) {
      const original = d.accounts[String(b.account)].statement;
      b.columns = f.has("reset")
        ? {}
        : Object.fromEntries(
            columns
              .map((k) => {
                const v = String(f.get("column-" + k) || "").trim();
                delete b["column-" + k];
                const prev = original?.columns?.[k];
                return [k, typeof prev === "number" && String(prev) === v ? prev : v];
              })
              .filter(([, v]) => v),
          );
    }
  }
  return {
    ...b,
    action: area === "diagnostics" ? "snapshot" : area,
    request_id: requestId(),
    version: d.version,
    confirm: true,
  } as Body;
}
function sameProfiles(data: LedgerSettings, b: Body) {
  return (
    b.add === (data.selected?.[0] ?? 0) &&
    b.review === (data.selected?.[1] ?? 1) &&
    JSON.stringify(b.addFallbacks) === JSON.stringify(data.fallbacks?.add ?? []) &&
    JSON.stringify(b.reviewFallbacks) === JSON.stringify(data.fallbacks?.review ?? [])
  );
}
// A fallback can receive the same private inputs as a primary. Compare the
// saved recipients for each role, independent of model, effort and order.
function newProviderAccess(data: LedgerSettings, body: Body) {
  function recipient(index: number) {
    const p = data.choices[index];
    if (p.adapter === "pi" || p.adapter === "opencode")
      return connection(p) + " · " + p.model.split("/")[0];
    return connection(p);
  }
  return (["add", "review"] as const).flatMap((role, slot) => {
    const saved = [data.selected?.[slot] ?? slot, ...(data.fallbacks?.[role] ?? [])];
    const next = [Number(body[role]), ...(body[role + "Fallbacks"] as number[])];
    const existing = new Set(saved.map(recipient));
    const providers = [...new Set(next.map(recipient))].filter((name) => !existing.has(name));
    return providers.length ? [{ role, providers }] : [];
  });
}
function confirmation(area: string, b: Body, d: LedgerSettings, previous: string | null) {
  if (area === "instructions")
    return (
      <>
        <h4>Before</h4>
        <pre>{d.instructions || "No personal rules"}</pre>
        <h4>After</h4>
        <pre>{String(b.text) || "No personal rules"}</pre>
      </>
    );
  if (area === "rules-file") {
    const changed = lineChanges(d.rulesFile || "", String(b.text).trim() + "\n"),
      written = changed.filter((change) => change.text.trim()),
      lines = written.length ? written : changed;
    return lines.length ? (
      <>
        <h4>Changed lines</h4>
        <ul className="line-changes">
          {lines.map((change) => (
            <li key={change.kind + change.line} data-kind={change.kind}>
              <span>{change.kind === "added" ? "Added" : "Removed"}</span>
              {change.text || "(empty line)"}
            </li>
          ))}
        </ul>
      </>
    ) : (
      <p>Nothing changed.</p>
    );
  }
  if (area === "price")
    return (
      <p>
        Price on {String(b.day)} · {previous || "None"} → {String(b.amount)} {String(b.currency)}{" "}
        per {String(b.commodity)}
      </p>
    );
  if (area === "reader")
    return <p>Save these settings for future imports? The sample will not be filed.</p>;
  if (area === "opening" && b.previous)
    return (
      <p>
        Opening balance · {String(b.previous)} → {String(b.amount)}
      </p>
    );
  if (area === "category")
    return (
      <p>
        Recalculate reports using {String(b.category || "the inherited group")} for the categories
        shown above?
      </p>
    );
  if (area === "journal") return <p>Download private history on this device?</p>;
  if (area === "agents")
    return (
      <>
        <h4>Allow access to private data?</h4>
        {newProviderAccess(d, b).map(({ role, providers }) => (
          <p key={role}>
            <strong>
              {role === "add" ? "Adding expenses" : "Weekly review"} · {providers.join(", ")}
            </strong>
            <br />
            {role === "add"
              ? "This allows access to expense details, ledger records and attachments."
              : "This allows access to ledger records, attachments and saved answers."}
          </p>
        ))}
      </>
    );
  if (area === "diagnostics") return <p>Request a snapshot at the configured destination?</p>;
  if (area === "refresh") return <p>Contact the price source now?</p>;
  if (area === "history")
    return (
      <p>{b.allow ? "Allow searches of older records?" : "Withdraw access to older records?"}</p>
    );
  return <p>Apply the details shown above to this ledger?</p>;
}

export function OwnerSettings({
  area,
  agent,
  onDirty,
  dirty,
}: {
  area: string;
  agent: AgentStatus;
  onDirty: (value: boolean) => void;
  dirty: boolean;
}) {
  const [data, setData] = useState<LedgerSettings>(),
    [busy, setBusy] = useState(true);
  const [message, setMessage] = useState(""),
    [error, setError] = useState("");
  const [preview, setPreview] = useState<Body>(),
    [previous, setPrevious] = useState<string | null>(null),
    [rows, setRows] = useState<Sample[]>([]),
    [rules, setRules] = useState<Candidate[]>([]);
  const [generation, setGeneration] = useState(0);
  const status = useRef<HTMLDivElement>(null);
  const mounted = useRef(false);
  const bulk = ["backfill", "catch-up"].includes(area);
  function clear() {
    setPreview(undefined);
    setMessage("");
    setError("");
    setRows([]);
    setRules([]);
  }
  async function refresh(models?: "refresh") {
    const result = await send<LedgerSettings>({ action: "view", models });
    setData(result);
    if (mounted.current) onDirty(false);
    setGeneration((g) => g + 1);
    if (models && !result.unavailable?.length) setMessage("Model list refreshed.");
  }
  function run(fn: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError("");
    setMessage("");
    void fn()
      .catch((e) => setError(e.message || "Could not finish. Reload and check the saved values."))
      .finally(() => setBusy(false));
  }
  useEffect(() => {
    let active = true;
    mounted.current = true;
    void send<LedgerSettings>({ action: "view", models: area === "agents" ? "load" : undefined })
      .then((d) => {
        if (active) setData(d);
      })
      .catch((e) => {
        if (active) setError(e.message);
      })
      .finally(() => {
        if (active) setBusy(false);
      });
    return () => {
      active = false;
      mounted.current = false;
    };
  }, [area]);
  useEffect(() => {
    if (preview || error || message) status.current?.scrollIntoView({ block: "nearest" });
  }, [preview, error, message]);
  async function prepare(f: FormData) {
    if (!data) return;
    const b = changes(area, data, f);
    if (bulk) {
      const result = await send<{ rules: Candidate[] }>({ action: "preview", operation: area });
      setRules(result.rules);
      if (!result.rules.length) {
        setMessage("All caught up. No changes to make.");
        return;
      }
      b.action = "bulk";
      b.operation = area;
    } else if (area === "price") {
      const result = await send<{ previous: string | null }>({ ...b, action: "preview-price" });
      setPrevious(result.previous);
      b.previous = result.previous;
    } else if (area === "reader") {
      const file = f.get("sample");
      if (file instanceof File && file.size) {
        if (file.size > 2000000) throw Error("Choose a sample smaller than 2 MB.");
        const url = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader();
          reader.addEventListener("load", () => resolve(String(reader.result)));
          reader.addEventListener("error", () => reject(Error("Could not open this sample.")));
          reader.readAsDataURL(file);
        });
        setRows(
          (
            await send<{ rows: Sample[] }>({
              ...b,
              action: "sample",
              suffix: file.name.slice(file.name.lastIndexOf(".")).toLowerCase(),
              content: url.split(",")[1],
            })
          ).rows,
        );
      }
    }
    if (area === "agents") {
      if (sameProfiles(data, b)) {
        setMessage("These choices are already in use.");
        onDirty(false);
        return;
      }
      if (!newProviderAccess(data, b).length) return apply(f, b);
    }
    setPreview(b);
  }
  async function apply(f: FormData, selection: Body) {
    if (area === "journal") {
      const { journal } = await send<{ journal: string }>(selection);
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([journal], { type: "text/plain" }));
      a.download = "journal.ledger";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 30000);
      clear();
      setMessage("Journal download requested.");
      return;
    }
    const body = bulk ? { ...selection, selected: f.getAll("selected") } : selection;
    await send(body);
    if (mounted.current) onDirty(false);
    clear();
    setMessage(
      ["diagnostics", "refresh"].includes(area)
        ? "Request sent. Reload for the latest status."
        : area === "agents"
          ? "Saved and applied."
          : "Saved. Dashboard totals may take a moment to refresh.",
    );
    if (area === "agents") window.dispatchEvent(new Event("drafts-changed"));
    else void reloadData().catch(() => {});
    await refresh();
  }
  const disabled =
    !data ||
    area === "system" ||
    (area === "agents" && !data.choices.length) ||
    (area === "instructions" && data.instructions === null) ||
    (area === "rules-file" && data.rulesFile === null) ||
    (area === "history" && data.history === "missing") ||
    (area === "fuel" && !data.fuelReady) ||
    (area === "extension" && !Object.keys(data.extensions).length) ||
    (area === "refresh" && (!data.investments || data.investments.prices !== "mutual-fund-nav")) ||
    (area === "diagnostics" && !data.snapshot);
  return (
    <form
      className="settings-form owner-settings"
      onSubmit={(e) => {
        e.preventDefault();
        if (disabled || (area === "agents" && !dirty)) return;
        const f = new FormData(e.currentTarget);
        run(() => (preview ? apply(f, preview) : prepare(f)));
      }}
    >
      <div className="settings-body">
        {busy && !data && <p role="status">Loading settings…</p>}
        {(data || area === "agents") && (
          <fieldset
            className="settings-section"
            key={area + generation}
            disabled={busy || !!preview}
            onChange={() => onDirty(true)}
          >
            {area === "agents" ? (
              <>
                {data?.discovery && (
                  <div className="model-refresh">
                    <p className="live-hint" role="status">
                      {data.unavailable?.length
                        ? "Couldn’t refresh " +
                          data.unavailable.map(providerName).join(", ") +
                          ". Showing saved choices."
                        : "Models reported by your configured providers."}
                    </p>
                    <button
                      type="button"
                      className="text-button"
                      disabled={dirty}
                      onClick={() => run(() => refresh("refresh"))}
                    >
                      Refresh models
                    </button>
                  </div>
                )}
                <AgentProfiles data={data} agent={agent} onDirty={onDirty} />
              </>
            ) : (
              data && <Fields area={area} data={data} />
            )}
          </fieldset>
        )}
        <div ref={status} className="settings-section" aria-live="polite">
          {preview && data && (
            <div className="settings-inset">
              {rows.map((r) => (
                <p key={r.number}>
                  {r.date} · {r.description} · {r.direction} {r.amount}
                </p>
              ))}
              {bulk ? (
                <>
                  <h4>Choose rules to apply</h4>
                  {rules.map((r) => (
                    <div key={r.key}>
                      {check(
                        "selected",
                        r.description + " · " + (r.before ? r.before + " → " : "") + r.after,
                        true,
                        r.key,
                      )}
                      <p>
                        Every {r.schedule.interval || 1} {r.schedule.every} ·{" "}
                        {r.postings
                          .map((p) => [p.account, p.amount, p.commodity].join(" "))
                          .join(", ")}
                      </p>
                    </div>
                  ))}
                </>
              ) : (
                confirmation(area, preview, data, previous)
              )}
            </div>
          )}
          <ErrorText className="live-error">{error}</ErrorText>
          {message && <p>{message}</p>}
        </div>
      </div>
      <footer className="dialog-footer">
        {preview ? (
          <button type="button" className="button" disabled={busy} onClick={clear}>
            Edit
          </button>
        ) : (
          <button
            type="button"
            className="button"
            disabled={busy}
            onClick={() => {
              clear();
              run(refresh);
            }}
          >
            {dirty ? "Discard changes" : "Reload"}
          </button>
        )}
        {!disabled && (
          <button
            type="submit"
            className="button primary"
            disabled={busy || (area === "agents" && !dirty)}
          >
            {busy
              ? area === "agents" && dirty
                ? "Checking models…"
                : "Working…"
              : area === "agents"
                ? preview
                  ? "Allow and apply"
                  : "Save and apply"
                : preview
                  ? area === "journal"
                    ? "Download journal"
                    : area === "diagnostics"
                      ? "Request snapshot"
                      : area === "refresh"
                        ? "Check prices"
                        : "Confirm changes"
                  : area === "journal"
                    ? "Export…"
                    : area === "diagnostics"
                      ? "Snapshot…"
                      : area === "refresh"
                        ? "Check now…"
                        : "Preview"}
          </button>
        )}
      </footer>
    </form>
  );
}
