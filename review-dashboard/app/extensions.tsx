import { Fragment, type AriaAttributes, type ReactNode } from "react";
import { dashboard } from "./data";
import { dayLabel } from "./ui";
import type {
  DashboardTransaction,
  ExtensionDefinition,
  ExtensionField,
  ExtensionGroups,
  ExtensionValue,
} from "./data-types";

/** Extensions are generic: each field is shown and edited by its type, never by extension-specific screens. */
const definitions = (): ExtensionDefinition[] => dashboard.meta.extensions || [];
/** "trip-km" → "Trip km"; an extension's or field's name read as words. */
export const nameLabel = (name: string) =>
  name.charAt(0).toUpperCase() + name.slice(1).replaceAll("-", " ");

function valueText(field: ExtensionField, value: ExtensionValue): string {
  if (field.type === "yes-no") return value ? "Yes" : "No";
  if (field.type === "date" && typeof value === "string") return dayLabel(value);
  return String(value);
}

/** Entry details: each extension that holds values, with its field names. */
export function ExtensionFacts({
  transaction,
}: {
  transaction: Pick<DashboardTransaction, "extensions">;
}) {
  const shown = definitions().filter((item) => transaction.extensions?.[item.name]);
  return (
    <>
      {shown.map((item) => {
        const group = transaction.extensions[item.name]!;
        const fields = Object.entries(item.fields).filter(
          ([key]) => group[key] !== null && group[key] !== undefined,
        );
        return (
          <section key={item.name} className="inspector-section" aria-label={nameLabel(item.name)}>
            <h3>{nameLabel(item.name)}</h3>
            <dl className="facts">
              {fields.map(([key, field]) => (
                <Fragment key={key}>
                  <dt title={field.description}>{nameLabel(key)}</dt>
                  <dd>{valueText(field, group[key])}</dd>
                </Fragment>
              ))}
            </dl>
          </section>
        );
      })}
    </>
  );
}

/** Turn a control's text into the field's stored value: null when empty. */
export function parseValue(field: ExtensionField, text: string): ExtensionValue {
  if (text === "") return null;
  if (field.type === "whole-number") return /^\d+$/.test(text) ? Number(text) : text;
  if (field.type === "yes-no") return text === "yes";
  return text;
}

function Control({
  id,
  field,
  value,
  onChange,
  attributes,
}: {
  id: string;
  field: ExtensionField;
  value: ExtensionValue;
  onChange: (value: ExtensionValue) => void;
  attributes?: AriaAttributes;
}) {
  const text =
    value === null || value === undefined
      ? ""
      : field.type === "yes-no"
        ? value
          ? "yes"
          : "no"
        : String(value);
  const set = (next: string) => onChange(parseValue(field, next));
  if (field.type === "yes-no" || field.type === "choice") {
    const choices =
      field.type === "yes-no"
        ? [
            ["yes", "Yes"],
            ["no", "No"],
          ]
        : (field.values || []).map((option) => [option, option]);
    return (
      <select
        {...attributes}
        id={id}
        className="field"
        value={text}
        onChange={(event) => set(event.target.value)}
      >
        <option value="">Not given</option>
        {choices.map(([option, label]) => (
          <option key={option} value={option}>
            {label}
          </option>
        ))}
      </select>
    );
  }
  const whole = field.type === "whole-number";
  const decimal = field.type === "decimal";
  return (
    <input
      {...attributes}
      id={id}
      type={field.type === "date" ? "date" : undefined}
      className="field"
      inputMode={whole ? "numeric" : decimal ? "decimal" : undefined}
      pattern={whole ? "[0-9]*" : undefined}
      value={text}
      onChange={(event) => set(whole || decimal ? event.target.value.trim() : event.target.value)}
    />
  );
}

/** Edit entry and the hand form: one control per field of every listed extension. */
export function ExtensionFields({
  idPrefix,
  value,
  onChange,
  fieldAttrs,
  fieldError,
}: {
  idPrefix: string;
  value: ExtensionGroups;
  onChange: (value: ExtensionGroups) => void;
  fieldAttrs?: (path: string) => AriaAttributes;
  fieldError?: (path: string) => ReactNode;
}) {
  const listed = definitions().filter((item) => Object.hasOwn(value, item.name));
  return (
    <>
      {listed.map((item) => {
        const group = value[item.name];
        const update = (key: string, next: ExtensionValue) => {
          const values = Object.fromEntries(
            Object.keys(item.fields).map((name) => [
              name,
              name === key ? next : (group?.[name] ?? null),
            ]),
          );
          onChange({
            ...value,
            [item.name]: Object.values(values).some((v) => v !== null) ? values : null,
          });
        };
        return (
          <fieldset key={item.name} className="hand-extension">
            <legend className="sr-only">{nameLabel(item.name)}</legend>
            <p className="hand-extension-title" aria-hidden="true">
              {nameLabel(item.name)}
            </p>
            {Object.entries(item.fields).map(([key, field]) => {
              const id = `${idPrefix}-${item.name}-${key}`;
              const path = `entry.extensions.${item.name}.${key}`;
              return (
                <label key={key} htmlFor={id}>
                  {nameLabel(key)}
                  <Control
                    attributes={fieldAttrs?.(path)}
                    id={id}
                    field={field}
                    value={group?.[key] ?? null}
                    onChange={(next) => update(key, next)}
                  />
                  <small className="live-hint">{field.description}</small>
                  {fieldError?.(path)}
                </label>
              );
            })}
          </fieldset>
        );
      })}
    </>
  );
}
