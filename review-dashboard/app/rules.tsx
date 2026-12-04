import { sortRules } from "../scripts/rule-sort.mjs";
import { enqueueWrite, retryWrite, writeSnapshot, type DirectWrite } from "./live/direct-writes";
import { useActionGuard, useInteractionSnapshot } from "./live/interaction";
import { ActionFeedback } from "./live/pending-actions";
import { useEffect, useState, useSyncExternalStore } from "react";
import { dashboard } from "./data";
import { localDate } from "./date-time";
import { dayLabel, Icon, money, PageHeader, useQueryState } from "./ui";
import {
  cadenceLabel,
  mainPostings,
  originReason,
  payer,
  ruleAmounts,
  ruleStatus,
  statusLabel,
} from "../scripts/recurring-ui.mjs";
import { RuleEditor } from "./rule-editor";
import { accountFieldLabel } from "./account-labels";
import type { Rule, RuleData, RulePosting } from "./live/rules-api";
import { useRules, useRuleOperation } from "./live/rules-api";
/** A rule's row (and its saved bill) on Forecast › Rules. */
export const ruleHref = (id: string) =>
  `${import.meta.env.BASE_URL}forecast/?section=rules#rule-${encodeURIComponent(id)}`;
export const entryHref = (id: string) => {
  const row = dashboard.transactions.find((e) => e.id === id || e.storeId === id);
  return `${import.meta.env.BASE_URL}explorer/?month=${row?.date.slice(0, 7) || localDate().slice(0, 7)}&entry=${encodeURIComponent(row?.id || id)}`;
};
export function RuleAmounts({ rule }: { rule: Rule }) {
  return (
    <>
      {Object.entries(ruleAmounts(rule, dashboard.meta.accounts)).map(([currency, amount], i) => (
        <span key={currency}>
          {i ? " + " : ""}
          {rule.amount === "varies" && !rule.bill ? "≈ " : ""}
          {money(Number(rule.bill?.amount ?? amount), currency)}
          {rule.bill && (
            <>
              {" "}
              <span className="bill-badge">bill</span>
            </>
          )}
        </span>
      ))}
      {rule.amount === "varies" && (
        <small className="rule-varying-range">
          varies ·{" "}
          {rule.varying?.min != null && rule.varying?.max != null
            ? `${money(Number(rule.varying.min), Object.keys(ruleAmounts(rule, dashboard.meta.accounts))[0])}–${money(Number(rule.varying.max), Object.keys(ruleAmounts(rule, dashboard.meta.accounts))[0])} last 3`
            : "No payments yet"}
        </small>
      )}
    </>
  );
}
export function RuleSummary({ rule }: { rule: Rule }) {
  const pay = payer(rule, dashboard.meta.accounts);
  return (
    <>
      <strong>
        <RuleAmounts rule={rule} />
      </strong>
      <span>
        {mainPostings(rule, dashboard.meta.accounts).some(
          (p: RulePosting) => dashboard.meta.accounts[p.account]?.kind === "investment",
        )
          ? "Money set aside · "
          : ""}
        {mainPostings(rule, dashboard.meta.accounts)
          .map((p: RulePosting) => accountFieldLabel(p.account))
          .join(", ")}
      </span>
      <span>
        {pay
          ? dashboard.meta.accounts[pay.account]?.label || pay.account
          : "Choose a paying account when adding"}
      </span>
    </>
  );
}
const scheduleLabel = (rule: Rule) =>
  `${cadenceLabel(rule.schedule)} · day ${rule.schedule["anchor-day"] || Number(rule.date.slice(8))}`;
let pending: string[] = [],
  latest: RuleData | undefined;
const listeners = new Set<() => void>();
const getPending = () => pending;
function subscribePending(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
function setPending(ids: string[]) {
  pending = ids;
  listeners.forEach((listener) => listener());
}
function rememberRules(value: RuleData) {
  if ((value.projection ?? 0) >= (latest?.projection ?? 0)) latest = value;
}
export default function Rules({ online }: { online: boolean | null }) {
  const settling = useSyncExternalStore(subscribePending, getPending, getPending);
  const { data: liveData, error, ready, refresh } = useRules(online, rememberRules),
    [editing, setEditing] = useState<Rule | true | null>(null),
    [dismissed, setDismissed] = useState<string[]>([]);
  const [data, interaction, release] = useInteractionSnapshot(liveData, ready),
    guard = useActionGuard();
  const [sort, setSort] = useQueryState("sort", "due"),
    [direction, setDirection] = useQueryState("direction", "asc");
  const ordered = sortRules(data.rules, sort, direction, dashboard.meta.accounts) as Rule[];
  const op = useRuleOperation(refresh),
    readonly = online !== true || !ready,
    catchingUp =
      !error &&
      online === true &&
      (liveData.fresh === false || data.projection !== liveData.projection);
  const operate = async (body: object, href?: string) => {
    const ticket = guard.begin(),
      ok = await op.operate(body, undefined, href);
    if (!ok || guard.unchanged(ticket)) release();
    return ok;
  };
  const settle = async (rule: Rule, action: string, proposal?: string) => {
    if (pending.includes(rule.id)) return;
    setPending([...pending, rule.id]);
    const href = ruleHref(rule.id);
    const body = { action, rule_id: rule.id, version: rule.version, review_proposal_id: proposal };
    try {
      const fresh = catchingUp || op.error ? await refresh(true) : liveData;
      const newest =
        (latest?.projection ?? 0) >= (fresh?.projection ?? 0) ? (latest ?? fresh) : fresh;
      const checked = fresh && newest?.fresh !== false && newest;
      const current = checked ? checked.rules.find((row) => row.id === rule.id) : undefined;
      if (
        current &&
        current.version === rule.version &&
        (rule.review?.rule_verdict !== "propose-removal" || current.review?.id === rule.review.id)
      )
        return await operate(body, href);
      release();
      const reason = checked
        ? "This rule changed; check it and try again"
        : "Rules are still catching up. Try again shortly.";
      if (guard.mounted()) op.setError(reason);
      else
        await enqueueWrite(
          "rules/operations/" + crypto.randomUUID().replaceAll("-", ""),
          { method: "POST", body: JSON.stringify(body), writeOwner: op.owner, writeHref: href },
          async () => ({ refused: true, reason }),
        );
    } finally {
      setPending(pending.filter((id) => id !== rule.id));
    }
  };
  const retry = async (item: DirectWrite) => {
    const ticket = guard.begin();
    await retryWrite(item.id);
    if (
      guard.unchanged(ticket) &&
      writeSnapshot().find((value) => value.id === item.id)?.state === "saved"
    )
      release();
  };
  // A link to one rule (a saved bill's result) scrolls to it once the rules arrive.
  useEffect(() => {
    const target = decodeURIComponent(location.hash.slice(1));
    if (!target.startsWith("rule-") || !data.rules.length) return;
    const row = document.getElementById(target);
    if (row) {
      row.scrollIntoView({ block: "start" });
      row.setAttribute("tabindex", "-1");
      row.focus({ preventScroll: true });
    }
  }, [data.rules.length]);
  const suggestions = data.suggestions.filter(
    (s) => !dismissed.includes(s.rule.origin?.["entry-ids"]?.join() || s.rule.id),
  );
  return (
    <section className="page rules-page" {...interaction}>
      <PageHeader
        title="Rules"
        subtitle={catchingUp ? "Rules are catching up." : "Regular payments, on your terms."}
      />
      {readonly && (
        <p className="live-notice" role="status">
          Rules are read-only here.{" "}
          {online === false
            ? "Reconnect to the live server to make changes."
            : error || "Waiting for the live server."}
        </p>
      )}
      <div className="rules-toolbar">
        <button className="button primary" disabled={readonly} onClick={() => setEditing(true)}>
          <Icon name="plus" />
          New rule
        </button>
        <button
          className="button"
          disabled={online !== true}
          onClick={() => {
            release();
            void refresh();
          }}
        >
          Refresh rules
        </button>
        <label className="rules-sort">
          Sort rules
          <select
            className="field"
            value={["due", "name", "amount", "account"].includes(sort) ? sort : "due"}
            onChange={(e) => setSort(e.target.value, "replace")}
          >
            <option value="due">Next due</option>
            <option value="name">Name</option>
            <option value="amount">Amount</option>
            <option value="account">Paying account</option>
          </select>
        </label>
        <label className="rules-sort">
          Order
          <select
            className="field"
            value={direction === "desc" ? "desc" : "asc"}
            onChange={(e) => setDirection(e.target.value, "replace")}
          >
            <option value="asc">Ascending</option>
            <option value="desc">Descending</option>
          </select>
        </label>
      </div>
      <div className="action-error-slot">
        {op.error && (
          <p className="live-error" role="alert">
            {op.error}
          </p>
        )}
      </div>
      <div className="rules-list">
        {data.rules.length === 0 ? (
          <div className="panel empty-state">
            <h2>No rules yet</h2>
            <p>Add a regular payment, or make your first rule here.</p>
          </div>
        ) : (
          ordered.map((rule) => (
            <RuleRow
              key={rule.id}
              rule={rule}
              readonly={readonly}
              busy={settling.includes(rule.id)}
              onEdit={setEditing}
              settle={(action, proposal) => settle(rule, action, proposal)}
              retry={retry}
              owner={op.owner}
            />
          ))
        )}
      </div>
      <section className="rules-suggestions" aria-label="Suggested rules">
        <h2>Suggested rules</h2>
        <p className="live-hint">These patterns need your say before becoming rules.</p>
        {suggestions.length ? (
          suggestions.map((s) => {
            const key = s.rule.origin?.["entry-ids"]?.join() || s.rule.id;
            return (
              <article className="panel rule-row" key={key}>
                <h3>{s.rule.description}</h3>
                <div className="rule-summary">
                  <RuleSummary rule={s.rule} />
                </div>
                <p>{s.reason}</p>
                <div className="rule-actions">
                  <button
                    className="button"
                    disabled={readonly}
                    onClick={() => {
                      void operate({
                        action: "made",
                        rule: { ...s.rule, origin: { ...s.rule.origin, kind: "owner" } },
                      });
                    }}
                  >
                    Confirm rule
                  </button>
                  <button
                    className="button"
                    disabled={readonly}
                    onClick={() => {
                      void operate({ action: "removed", rule: s.rule }).then((ok) => {
                        if (ok) setDismissed((xs) => [...xs, key]);
                      });
                    }}
                  >
                    Dismiss
                  </button>
                </div>
                <ActionFeedback
                  owner={op.owner}
                  scope="rules"
                  resource={s.rule.id}
                  onRetry={retry}
                />
              </article>
            );
          })
        ) : (
          <p>No suggestions waiting.</p>
        )}
      </section>
      <ActionFeedback owner={op.owner} scope="rules" onRetry={retry} />
      {editing && (
        <RuleEditor
          rule={editing === true ? undefined : editing}
          onClose={() => {
            setEditing(null);
            release();
          }}
          onSaved={async (unchanged) => {
            await refresh();
            if (unchanged?.()) release();
          }}
        />
      )}
    </section>
  );
}

export function RuleRow({
  rule,
  readonly,
  busy,
  onEdit,
  settle,
  retry,
  owner,
}: {
  owner?: import("./live/direct-writes").WriteOwner;
  rule: Rule;
  readonly: boolean;
  busy: boolean;
  onEdit: (rule: Rule) => void;
  settle: (action: string, proposal?: string) => void;
  retry?: (item: DirectWrite) => void;
}) {
  const life = rule.lifecycle || "active",
    status =
      life === "active" && !rule.bill && rule.rule_status === "stale"
        ? "stale"
        : ruleStatus(rule, localDate());
  return (
    <article
      className="panel rule-row"
      id={`rule-${rule.id}`}
      tabIndex={-1}
      aria-label={rule.description}
    >
      <header>
        <h2>{rule.description}</h2>
        <span className={`rule-status ${status}`}>{statusLabel(status)}</span>
      </header>
      <div className="rule-summary">
        <RuleSummary rule={rule} />
      </div>
      <dl className="rule-dates">
        <div>
          <dt>Schedule</dt>
          <dd>{scheduleLabel(rule)}</dd>
        </div>
        <div>
          <dt>Next due</dt>
          <dd>{dayLabel(rule.next_due || rule.date)}</dd>
        </div>
        <div>
          <dt>Last paid</dt>
          <dd>
            {rule.last_payment ? (
              <a href={entryHref(rule.last_payment.id)}>{dayLabel(rule.last_payment.date)}</a>
            ) : (
              "No payment recorded"
            )}
          </dd>
        </div>
      </dl>
      {rule.origin && rule.origin.kind !== "owner" && (
        <div className="rule-origin">
          <strong>Made automatically</strong>
          <p>
            {originReason(rule.origin)}
            {rule.origin["came-back"] ? " Returned after two new payments." : ""}
          </p>
          <span>
            {rule.review_state === "owner-kept"
              ? "Kept by you"
              : rule.review_state === "owner-removed"
                ? "Removed by you"
                : rule.review?.rule_verdict === "confirm"
                  ? "Confirmed in weekly review"
                  : rule.review?.rule_verdict === "propose-removal"
                    ? "Removal proposed"
                    : "Waiting for weekly review"}
          </span>
        </div>
      )}
      {rule.review?.rule_verdict === "propose-removal" && life !== "removed" && (
        <div className="rule-proposal">
          <p>
            <strong>Weekly review proposes removal</strong> · {rule.review.reason}
          </p>
          <div className="rule-actions">
            <button
              className="button"
              disabled={readonly || busy}
              onClick={() => settle("removed", rule.review?.id)}
            >
              Remove
            </button>
            <button
              className="button"
              disabled={readonly || busy}
              onClick={() => settle("kept", rule.review?.id)}
            >
              Keep
            </button>
            {busy && <span role="status">Working on this rule…</span>}
          </div>
        </div>
      )}
      <div className="rule-actions">
        <button className="button" disabled={readonly || busy} onClick={() => onEdit(rule)}>
          Edit rule
        </button>
        {(life === "active" || life === "paused") && (
          <button
            className="button"
            disabled={readonly || busy}
            onClick={() => settle(life === "paused" ? "resumed" : "paused")}
          >
            {life === "paused" ? "Resume" : "Pause"}
          </button>
        )}
        {["active", "paused"].includes(life) && (
          <button className="button" disabled={readonly || busy} onClick={() => settle("ended")}>
            End
          </button>
        )}
        {["ended", "removed"].includes(life) && (
          <button className="button" disabled={readonly || busy} onClick={() => settle("restored")}>
            Restore
          </button>
        )}
        {life !== "removed" && rule.review?.rule_verdict !== "propose-removal" && (
          <button className="button" disabled={readonly || busy} onClick={() => settle("removed")}>
            Remove
          </button>
        )}
        {status === "stale" && (
          <button className="button" disabled={readonly || busy} onClick={() => settle("catch-up")}>
            Move past last payment
          </button>
        )}
      </div>
      <ActionFeedback owner={owner} scope="rules" resource={rule.id} onRetry={retry} />
    </article>
  );
}
