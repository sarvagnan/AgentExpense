import { ActionFeedback } from "./pending-actions";
import { useState } from "react";
import { cadenceLabel } from "../../scripts/recurring-ui.mjs";
import { dayLabel } from "../ui";
import { RuleEditor } from "../rule-editor";
import { type Draft } from "./api";
import { type Rule, useRuleOperation, useRules } from "./rules-api";
/** Uses the completed draft receipt, independently of Add's layout. */
export function RuleSaved({
  draft,
  online,
  compact = false,
}: {
  draft: Draft;
  online: boolean | null;
  compact?: boolean;
}) {
  const { data, ready, refresh } = useRules(draft.result?.audit_id ? online : null),
    [editing, setEditing] = useState<Rule | null>(null),
    [keptPaused, setKeptPaused] = useState<string[]>([]),
    [more, setMore] = useState(false);
  const op = useRuleOperation(refresh),
    r = draft.result;
  // A refusal keeps the server's message on the card and reloads the rules.
  const act = async (body: object) => {
    const ok = await op.operate(body);
    if (!ok) void refresh();
    return ok;
  };
  const locked = (rule: Rule) => op.busy || online !== true || !rule.version;
  if (!r?.audit_id || r.outcome === "bill") return null;
  const dueRule =
    ready && data.fresh !== false && data.rules.find((rule) => rule.id === r.rule?.id);
  const made = data.rules.filter(
    (rule) => r.made_rules?.includes(rule.id) && rule.lifecycle !== "removed",
  );
  const resumes =
    r.resume_rules?.flatMap((item) => {
      const rule = data.rules.find((rule) => rule.id === item.id && rule.lifecycle === "paused");
      return rule && !keptPaused.includes(rule.id) ? [rule] : [];
    }) || [];
  if (compact && !r.usual_payment && !r.made_rules?.length && !r.resume_rules?.length && !r.rule)
    return null;
  return (
    <article
      className={`rule-saved ${compact ? "rule-saved-inline" : "panel"}`}
      aria-label="Added payment"
    >
      <header>
        {!compact && <h2>Added · {r.description}</h2>}
        {compact && <strong>Usual payment saved</strong>}
      </header>
      {r.next_due && <p>Next due {dayLabel((dueRule && dueRule.date) || r.next_due)}</p>}
      {r.usual_payment?.estimated && (
        <p className="rule-conversion">
          Added at the planned conversion. Statement reconciliation will correct it.
        </p>
      )}
      {made.map((rule) => (
        <section key={rule.id}>
          <p>
            <strong>Made a rule for {rule.description}.</strong> {cadenceLabel(rule.schedule)}
          </p>
          <div className="rule-actions">
            <button className="button" disabled={locked(rule)} onClick={() => setEditing(rule)}>
              Edit rule
            </button>
            <button
              className="button"
              disabled={locked(rule)}
              onClick={() =>
                void act({ action: "removed", rule_id: rule.id, version: rule.version })
              }
            >
              Don’t make a rule
            </button>
          </div>
        </section>
      ))}
      {resumes.map((rule) => (
        <section key={rule.id}>
          <p>
            <strong>Resume {rule.description}?</strong>
          </p>
          <div className="rule-actions">
            <button
              className="button"
              disabled={locked(rule)}
              onClick={() =>
                void act({ action: "resumed", rule_id: rule.id, version: rule.version })
              }
            >
              Resume
            </button>
            <button
              className="button"
              disabled={locked(rule)}
              onClick={() => {
                void act({
                  action: "kept",
                  rule_id: rule.id,
                  version: rule.version,
                  review_proposal_id:
                    rule.review?.rule_verdict === "propose-removal" ? rule.review.id : undefined,
                }).then((ok) => {
                  if (ok) setKeptPaused((xs) => [...xs, rule.id]);
                });
              }}
            >
              Keep paused
            </button>
          </div>
        </section>
      ))}
      {online === true && [...made, ...resumes].some((rule) => !rule.version) && (
        <p className="live-hint">Waiting for the current rule.</p>
      )}
      {!compact && draft.receipt_reading && (
        <p className="live-hint">
          {draft.receipt_reading.state === "question"
            ? "The receipt has details to check."
            : "The payment is saved. Receipt reading continues."}{" "}
          <a href={`${import.meta.env.BASE_URL}add/?draft=${draft.id}`}>Open receipt details</a>
        </p>
      )}
      {compact && (
        <button className="text-button" aria-expanded={more} onClick={() => setMore(!more)}>
          {more ? "Less" : "More"}
        </button>
      )}
      {(!compact || more) && (
        <p className="live-hint">The weekly review will look at this payment.</p>
      )}
      {op.error && (
        <p className="live-error" role="alert">
          {op.error}
        </p>
      )}
      {(!!r.made_rules?.length || !!r.resume_rules?.length) && (
        <ActionFeedback
          scope="rules"
          match={(item) => {
            const id = JSON.parse(item.body).rule_id;
            return !!r.made_rules?.includes(id) || !!r.resume_rules?.some((rule) => rule.id === id);
          }}
        />
      )}
      {editing && (
        <RuleEditor
          rule={editing}
          onClose={() => {
            setEditing(null);
            void refresh();
          }}
          onSaved={() => refresh()}
        />
      )}
    </article>
  );
}
