import { moduleSettings } from "./ledger-modules.mjs";
export { moduleSettings, hasExtension, priceSource } from "./ledger-modules.mjs";
// Shared format gate; validate the application-owned manifest schema before defaults.
import { readFile } from "node:fs/promises";
import { ledgerRoot, applicationRoot } from "../../scripts/project-paths.mjs";
import path from "node:path";

export const CURRENT_FORMAT = 2;
// Built-in extensions live in the application's extensions/; a ledger can't define its own with these names.
export const BUILT_IN_EXTENSIONS = new Set(["fuel"]);
const expressions = new Map();
const expression = (pattern) =>
  expressions.get(pattern) ?? expressions.set(pattern, new RegExp(pattern)).get(pattern);

/**
 * JSON.parse for store documents. A number written with a decimal point or an exponent
 * (`5.0`, `5e0`) stays a Number object, so it is never taken for an integer: pydantic's
 * strict models refuse it where an integer belongs, and so does `validate`.
 */
export function parseStoreJson(text, label = "JSON") {
  let value = JSON.parse(text);
  // JSON.parse keeps the last of repeated keys and converts 5.0/5e0 to integers; Python refuses both.
  // Scan once with zero match-array allocations to count keys and detect any unquoted float/exponent.
  const { keys, hasFloat } = scanJson(text);
  if (hasFloat) {
    value = JSON.parse(text, (key, item, context) =>
      typeof item === "number" && context?.source && /[.eE]/.test(context.source)
        ? new Number(item)
        : item,
    );
  }
  if (keys !== keyCount(value))
    throw new Error(`Invalid ${label}: Duplicate JSON key: ${JSON.stringify(duplicateKey(text))}.`);
  return value;
}

// Single linear pass over valid JSON text: counts object keys and detects any unquoted number
// literal with "." or an exponent ("e"/"E" after a digit). Zero match-array allocations.
function scanJson(text) {
  let keys = 0;
  let hasFloat = false;
  const len = text.length;
  let i = 0;
  while (i < len) {
    const start = text.indexOf('"', i);
    if (!hasFloat) {
      const gapEnd = start === -1 ? len : start;
      for (let g = i; g < gapEnd; g++) {
        const c = text.charCodeAt(g);
        if (
          c === 46 ||
          c === 69 ||
          (c === 101 && g > i && text.charCodeAt(g - 1) >= 48 && text.charCodeAt(g - 1) <= 57)
        ) {
          hasFloat = true;
          break;
        }
      }
    }
    if (start === -1) break;
    let end = text.indexOf('"', start + 1);
    while (end !== -1 && text.charCodeAt(end - 1) === 92) {
      let bs = end - 1;
      while (bs > start && text.charCodeAt(bs - 1) === 92) bs--;
      if (((end - bs) & 1) === 0) break;
      end = text.indexOf('"', end + 1);
    }
    if (end === -1) break;
    i = end + 1;
    while (i < len) {
      const c = text.charCodeAt(i);
      if (c === 32 || c === 10 || c === 13 || c === 9) i++;
      else break;
    }
    if (i < len && text.charCodeAt(i) === 58) {
      keys++;
      i++;
    }
  }
  return { keys, hasFloat };
}

const TOKENS = /"(?:[^"\\]|\\.)*"(\s*:)?|[{}[\]]/g;
function keyCount(value) {
  if (value === null || typeof value !== "object") return 0;
  let sum = 0;
  if (Array.isArray(value)) {
    for (let i = 0; i < value.length; i++) sum += keyCount(value[i]);
    return sum;
  }
  for (const key in value) {
    sum += 1 + keyCount(value[key]);
  }
  return sum;
}
function duplicateKey(text) {
  const open = [];
  for (const [token, colon] of text.matchAll(TOKENS)) {
    if (token === "{" || token === "[") open.push(token === "{" ? new Set() : null);
    else if (token === "}" || token === "]") open.pop();
    else if (colon !== undefined) {
      const key = JSON.parse(token.slice(0, token.length - colon.length)),
        keys = open.at(-1);
      if (keys.has(key)) return key;
      keys.add(key);
    }
  }
  return null;
}

// Exact decimal text as an integer count of 10^-scale units.
const decimal = (text) => {
  const [whole, fraction = ""] = String(text).split(".");
  return { units: BigInt(whole + fraction), scale: fraction.length };
};
const scaled = ({ units, scale }, to) => units * 10n ** BigInt(to - scale);

/**
 * Each commodity's exact sum, as store_models.balance counts it (as hledger does): a unit
 * cost counts price × quantity; a total cost counts its amount, negated for a negative
 * quantity. Returns the sorted commodities that don't sum to zero.
 */
export function unbalancedCommodities(postings) {
  const totals = new Map();
  const add = (commodity, value) => {
    const current = totals.get(commodity);
    if (!current) return totals.set(commodity, value);
    const scale = Math.max(current.scale, value.scale);
    totals.set(commodity, { units: scaled(current, scale) + scaled(value, scale), scale });
  };
  for (const posting of postings) {
    const amount = decimal(posting.amount);
    if (!posting.cost) {
      add(posting.commodity, amount);
      continue;
    }
    const price = decimal(posting.cost.amount);
    if (posting.cost.per === "total")
      add(posting.cost.commodity, amount.units < 0n ? { ...price, units: -price.units } : price);
    else
      add(posting.cost.commodity, {
        units: price.units * amount.units,
        scale: price.scale + amount.scale,
      });
  }
  return [...totals]
    .filter(([, value]) => value.units !== 0n)
    .map(([commodity]) => commodity)
    .sort();
}

/** Why postings don't balance exactly (store_models.unbalanced), or null. */
export function unbalanced(postings) {
  const residue = unbalancedCommodities(postings);
  if (!residue.length) return null;
  const commodities = new Set(
    postings.flatMap((p) => [p.commodity, ...(p.cost ? [p.cost.commodity] : [])]),
  );
  return (
    `the postings do not balance exactly in ${residue.join(", ")}` +
    (commodities.size > 1
      ? "; amounts in different commodities need a cost (no implicit conversion)"
      : "")
  );
}

const empty = (value) => value === null || (Array.isArray(value) && !value.length);
const positive = (text) => decimal(text).units > 0n;
/**
 * The pydantic models' own validators (store_models.py), by $defs name, with their
 * messages: what one entry, posting, rule or statement must satisfy beyond its shape.
 */
const MODEL_CHECKS = {
  Posting: (p) =>
    p.cost !== null && p.cost.commodity === p.commodity
      ? "a cost must be in a different commodity from its posting"
      : p.cost !== null && p.cost.per === "total" && decimal(p.amount).units === 0n
        ? "a total cost needs a non-zero amount"
        : null,
  Entry: (e) => {
    const problem = unbalanced(e.postings);
    if (problem) return problem;
    const row = e.statement;
    if (row && row.end !== null && (row.serial === null || row.page === null))
      return "a card statement row needs its serial and page";
    const targets = e["possible-duplicate-of"].map((link) => link.id);
    if (
      targets.join() !== [...new Set(targets)].sort().join() ||
      targets.some((target) => target <= e.id)
    )
      return "possible-duplicate-of needs unique, sorted IDs greater than the entry ID";
    return null;
  },
  Rule: (r) => {
    const problem = unbalanced(r.postings);
    if (problem) return problem;
    if (r.date !== r.schedule.from) return "a rule date must equal schedule.from";
    if (r.lifecycle === "removed" && r.removal === null) return "a removed rule needs removal";
    if (r.postings.some((p) => p.assert !== null)) return "rule postings have no assert";
    if (
      r.amount === "varies" &&
      (r.postings.length !== 2 ||
        new Set(r.postings.map((p) => p.commodity)).size !== 1 ||
        r.postings.some((p) => p.cost !== null))
    )
      return "only simple two-posting payments in one currency can vary";
    if (
      r.bill !== null &&
      (r.amount !== "varies" || !positive(r.bill.amount) || r.bill.occurrence !== r.date)
    )
      return "a bill needs a varying rule, a positive amount and the current occurrence";
    return null;
  },
  BankStatement: (s) =>
    s["source-balance-style"] === null && s["assertion-id"] === null
      ? "a balance-style statement needs assertion-id"
      : null,
};
const modelCheck = (name, definition, value) =>
  definition["x-group"] && Object.values(value).every(empty)
    ? "a group with no values must be null"
    : (MODEL_CHECKS[name]?.(value) ?? null);

// ISO date and time with an offset or Z, real on the calendar and the clock (pydantic: datetime.fromisoformat).
// Like Python, 24:00:00 (with a zero fraction) is the end of the day.
const realDateTime = (value) => {
  const match =
    /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(?:Z|[+-](\d{2}):(\d{2}))$/.exec(
      value,
    );
  if (
    !match ||
    !realDate(match[1]) ||
    +match[3] > 59 ||
    +match[4] > 59 ||
    (match[6] !== undefined && (+match[6] > 23 || +match[7] > 59))
  )
    return false;
  return (
    +match[2] < 24 ||
    (+match[2] === 24 &&
      +match[3] === 0 &&
      +match[4] === 0 &&
      !/[1-9]/.test((match[5] || "").slice(0, 6)))
  );
};
const days = new Map();
// Python's dates start at year 1; JavaScript also accepts year 0000.
const realDate = (value) =>
  days.get(value) ??
  days
    .set(
      value,
      /^\d{4}-\d{2}-\d{2}$/.test(value) &&
        !value.startsWith("0000") &&
        Number.isFinite(Date.parse(`${value}T00:00:00Z`)) &&
        new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) === value,
    )
    .get(value);

// Per schema node: its non-null anyOf options and its patternProperties as compiled pairs, computed once.
const nonNull = new WeakMap(),
  patterns = new WeakMap();
const optionsOf = (schema) =>
  nonNull.get(schema) ??
  nonNull
    .set(
      schema,
      schema.anyOf.filter((option) => option.type !== "null"),
    )
    .get(schema);
const patternsOf = (schema) =>
  patterns.get(schema) ??
  patterns
    .set(
      schema,
      Object.entries(schema.patternProperties || {}).map(([pattern, rule]) => [
        expression(pattern),
        rule,
      ]),
    )
    .get(schema);

export function validate(value, schema, field = "ledger.json", rootSchema = schema) {
  if (schema.oneOf && schema.discriminator) {
    // A tagged union (pydantic's discriminator): the tag picks the one shape, and its error is reported.
    const tag = value?.[schema.discriminator.propertyName];
    const target =
      typeof tag === "string" && Object.hasOwn(schema.discriminator.mapping, tag)
        ? schema.discriminator.mapping[tag]
        : null;
    if (!target || value === null || typeof value !== "object" || Array.isArray(value))
      throw new Error(`Invalid ${field}.`);
    return validate(value, { $ref: target }, `${field}.${tag}`, rootSchema);
  }
  if (schema.anyOf) {
    // A nullable field with a value reports what is wrong inside it, not only that it is invalid.
    const options = value === null ? schema.anyOf : optionsOf(schema);
    if (options.length === 1) return validate(value, options[0], field, rootSchema);
    if (
      !schema.anyOf.some((option) => {
        try {
          validate(value, option, field, rootSchema);
          return true;
        } catch {
          return false;
        }
      })
    )
      throw new Error(`Invalid ${field}.`);
    return;
  }
  if (schema.$ref) {
    const name = schema.$ref.slice("#/$defs/".length),
      definition = rootSchema.$defs[name];
    validate(value, definition, field, rootSchema);
    const problem =
      value !== null && typeof value === "object" && !Array.isArray(value)
        ? modelCheck(name, definition, value)
        : null;
    if (problem) throw new Error(`Invalid ${field}: ${problem}.`);
    return;
  }
  const types = Array.isArray(schema.type) ? schema.type : [schema.type];
  // A boxed Number is a number written with a decimal point or exponent (parseStoreJson): never an integer.
  const type =
    value === null
      ? "null"
      : Array.isArray(value)
        ? "array"
        : value instanceof Number
          ? "number"
          : typeof value === "number" && Number.isInteger(value)
            ? "integer"
            : typeof value;
  if (schema.type && !types.includes(type) && !(type === "integer" && types.includes("number")))
    throw new Error(`Invalid ${field}: expected ${types.join(" or ")}.`);
  if ("const" in schema && value !== schema.const) throw new Error(`Invalid ${field}.`);
  if (schema.enum && !schema.enum.includes(value)) throw new Error(`Invalid ${field}.`);
  if (
    typeof value === "number" &&
    ((schema.minimum !== undefined && value < schema.minimum) ||
      (schema.maximum !== undefined && value > schema.maximum))
  )
    throw new Error(`Invalid ${field}.`);
  if (
    schema.not?.pattern &&
    typeof value === "string" &&
    expression(schema.not.pattern).test(value)
  )
    throw new Error(`Invalid ${field}.`);
  if (typeof value === "string") {
    if (
      (schema.minLength && value.length < schema.minLength) ||
      (schema.pattern && !expression(schema.pattern).test(value))
    )
      throw new Error(`Invalid ${field}.`);
    if (
      schema.format === "uuid" &&
      !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)
    )
      throw new Error(`Invalid ${field}.`);
    if (schema.format === "date" && !realDate(value)) throw new Error(`Invalid ${field}.`);
    if (schema.format === "date-time" && !realDateTime(value)) throw new Error(`Invalid ${field}.`);
  }
  if (type === "array") {
    if (schema.minItems && value.length < schema.minItems)
      throw new Error(`Invalid ${field}: too few items.`);
    if (
      schema.uniqueItems &&
      new Set(value.map((item) => JSON.stringify(item))).size !== value.length
    )
      throw new Error(`Invalid ${field}: duplicate items.`);
    if (schema.items)
      value.forEach((item, index) => validate(item, schema.items, `${field}.${index}`, rootSchema));
  }
  if (type === "object") {
    for (const key of schema.required || [])
      if (!(key in value)) throw new Error(`Invalid ${field}: missing ${key}.`);
    if (schema.minProperties && Object.keys(value).length < schema.minProperties)
      throw new Error(`Invalid ${field}: too few properties.`);
    const compiled = patternsOf(schema);
    for (const [key, item] of Object.entries(value)) {
      if (schema.propertyNames) validate(key, schema.propertyNames, field, rootSchema);
      const matches = compiled.length
        ? compiled.filter(([pattern]) => pattern.test(key))
        : compiled;
      for (const [, rule] of matches) validate(item, rule, `${field}.${key}`, rootSchema);
      if (Object.hasOwn(schema.properties || {}, key)) {
        validate(item, schema.properties[key], `${field}.${key}`, rootSchema);
      } else if (!matches.length) {
        if (schema.additionalProperties === false)
          throw new Error(`Invalid ${field}: unexpected ${key}.`);
        if (typeof schema.additionalProperties === "object")
          validate(item, schema.additionalProperties, `${field}.${key}`, rootSchema);
      }
    }
  }
}
const appSchemaCache = new Map();
const readAppJson = (relativePath) => {
  let promise = appSchemaCache.get(relativePath);
  if (!promise) {
    promise = readJson(path.join(applicationRoot, relativePath));
    appSchemaCache.set(relativePath, promise);
  }
  return promise;
};

export async function readManifest(root = ledgerRoot()) {
  try {
    const pending = await readFile(path.join(root, ".format3/pending"), "utf8");
    if (pending.startsWith("switch-back-"))
      throw new Error(
        'SQLite switch-back is incomplete. Resume with make upgrade-ledger ARGS="--to 2 --from-recovery".',
      );
    throw new Error(
      "SQLite activation or restore is incomplete. Resume or roll it back before opening the ledger.",
    );
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  let value;
  try {
    value = JSON.parse(await readFile(path.join(root, "ledger.json"), "utf8"));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    value = { format: 0 };
  }
  const version = value?.format;
  if (!Number.isInteger(version) || version < 0) throw new Error("Invalid ledger format.");
  if (version < CURRENT_FORMAT)
    throw new Error(`This ledger uses format ${version}; run make upgrade-ledger.`);
  if (version > CURRENT_FORMAT)
    throw new Error(
      `This app reads format ${CURRENT_FORMAT}; this ledger uses format ${version}; a newer AgentExpense is needed.`,
    );
  const schema = await readAppJson("schema/ledger.schema.json");
  validate(value, schema);
  return {
    ...value,
    modules: moduleSettings(value),
    extensions: value.extensions,
    review: { storageKey: null, ...value.review },
  };
}

const readJson = async (file) => JSON.parse(await readFile(file, "utf8"));

/** The extensions ledger.json lists, in order: {name, ask, definition}, checked like the Python store does. */
export async function readExtensions(root = ledgerRoot(), manifest) {
  manifest ??= await readManifest(root);
  const schema = await readAppJson("schema/extension-definition.schema.json");
  const result = [],
    owners = new Map();
  for (const [name, settings] of Object.entries(manifest.extensions || {})) {
    const own = path.join(root, "extensions", `${name}.json`);
    let file = own;
    if (BUILT_IN_EXTENSIONS.has(name)) {
      if (
        await readFile(own).then(
          () => true,
          () => false,
        )
      )
        throw new Error(
          `extensions/${name}.json: "${name}" is a built-in extension; choose another name`,
        );
      file =
        process.env.EXPENSES_PINNED_EXTENSIONS === "1"
          ? path.join(root, "@extensions", `${name}.json`)
          : path.join(applicationRoot, "extensions", `${name}.json`);
    }
    let definition;
    try {
      definition = await readJson(file);
    } catch (error) {
      throw new Error(
        error.code === "ENOENT"
          ? `ledger.json lists the extension "${name}", but extensions/${name}.json is missing`
          : `extensions/${name}.json is not valid JSON`,
      );
    }
    validate(definition, schema, `extensions/${name}.json`);
    if (definition.name !== name)
      throw new Error(`extensions/${name}.json: the name must match the file name`);
    const tags = Object.values(definition.fields).map((field) => field["journal-tag"]);
    if (new Set(tags).size !== tags.length)
      throw new Error(`extensions/${name}.json: journal tags must differ`);
    const clash = tags.filter((tag) => schema["x-reserved-journal-tags"].includes(tag)).sort();
    if (clash.length)
      throw new Error(
        `extensions/${name}.json is not a valid extension definition: journal tags clash with core labels: ${clash.join(", ")}`,
      );
    for (const tag of tags) {
      if (owners.has(tag))
        throw new Error(
          `The journal tag "${tag}" of extension "${name}" clashes with extension "${owners.get(tag)}"`,
        );
      owners.set(tag, name);
    }
    result.push({ name, ask: settings.ask, definition });
  }
  return result;
}

const pascal = (name) =>
  name
    .split("-")
    .map((part) => part[0].toUpperCase() + part.slice(1))
    .join("");

/**
 * A ledger's store schema: the core schema with each extension's group composed into
 * $defs.Extensions, using the type map in schema/extension-types.json. The Python
 * models compose the same schema (store_models.compose_store_schema); tests compare them.
 */
export function composeStoreSchema(core, extensions, types) {
  if (!extensions.length) return core;
  const schema = structuredClone(core),
    properties = {};
  for (const { name, definition } of extensions) {
    const group = `${pascal(name)}Extension`,
      fields = {};
    for (const [key, item] of Object.entries(definition.fields)) {
      const value = { ...types[item.type] };
      if (item.type === "choice") value.enum = [...item.values];
      fields[key] = {
        anyOf: [value, { type: "null" }],
        description: item.description,
        "x-journal-tag": item["journal-tag"],
        "x-set-by": item["filled-by"] === "agent" ? ["agent", "person"] : ["person"],
      };
    }
    schema.$defs[group] = {
      additionalProperties: false,
      description: definition.description,
      properties: fields,
      required: Object.keys(fields),
      type: "object",
      "x-group": true,
    };
    properties[name] = {
      anyOf: [{ $ref: `#/$defs/${group}` }, { type: "null" }],
      description: definition.description,
      "x-set-by": [...new Set(Object.values(fields).flatMap((field) => field["x-set-by"]))],
    };
  }
  schema.$defs.Extensions = {
    ...schema.$defs.Extensions,
    properties,
    required: Object.keys(properties),
  };
  return schema;
}

/** The selected ledger's composed store schema and its listed extensions. */
export async function storeSchema(root = ledgerRoot(), manifest) {
  manifest ??= await readManifest(root);
  const extensions = await readExtensions(root, manifest);
  const [core, types] = await Promise.all([
    readAppJson("schema/store.schema.json"),
    readAppJson("schema/extension-types.json"),
  ]);
  return { schema: composeStoreSchema(core, extensions, types), extensions };
}

// Precompiled patterns and helpers for the core store.schema.json fast-path validator.
// Whenever a fast-path check fails, validateDocument delegates to generic validate() so every
// error message, field path and refusal stays 100% identical to Python (test_store_parity.py).
const STORE_SCHEMA_ID = "https://example.invalid/expense-ledger/store.schema.json";
const RE_ID16 = /^[0-9a-f]{16}$/;
const RE_ID32 = /^[0-9a-f]{32}$/;
const RE_ACCOUNT = /^[^\r\n:]+(?::[^\r\n:]+)*$/;
const RE_SIGNED_DEC = /^-?(0|[1-9][0-9]*)\.[0-9]+$/;
const RE_NONNEG_DEC = /^(0|[1-9][0-9]*)\.[0-9]+$/;
const RE_NONNEG_DEC2 = /^(0|[1-9][0-9]*)\.[0-9]{2}$/;
const RE_POS_DEC = /^([1-9][0-9]*(\.[0-9]+)?|0\.[0-9]*[1-9][0-9]*)$/;
const RE_OPT_DEC = /^-?(0|[1-9][0-9]*)(\.[0-9]+)?$/;
const RE_CURRENCY_CODE = expression(
  '^[^\\t\\n\\x0b\\x0c\\r\\x1c-\\x1f \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff";=@]+$',
);
const RE_NONZERO_DIGIT = /[1-9]/;
const RE_BILLS_PDF = /^Bills\/[^\r\n]+\.pdf$/;
const RE_BILLS_EXT = /^Bills\/[^\r\n]+\.[A-Za-z0-9]+$/;
const RE_TRASH_ORIG = /^Bills\/[^.][^\r\n]*$/;
const RE_TRASH_STORED = /^data\/trash-files\/[a-f0-9]{32}\/[^/\r\n]+$/;

const DUPLICATE_REASONS = new Set([
  "amount-date-gap",
  "dissimilar-name",
  "several-candidates",
  "overlapping-statements",
  "imported-after-start",
]);
const ORIGIN_KINDS = new Set(["owner", "subscription-words", "monthly-history", "history-pass"]);
const RULE_LIFECYCLES = new Set(["active", "paused", "ended", "removed"]);
const STATEMENT_DISPOSITIONS = new Set([
  "recorded",
  "already-in-ledger",
  "pre-start",
  "overlap-pending",
]);
const POW10 = [1, 10, 100, 1000, 10000, 100000, 1000000];

const validAccounts = new Set();
const validCommodities = new Set();

const isPlainObject = (v) => {
  if (v === null || typeof v !== "object") return false;
  const proto = Object.getPrototypeOf(v);
  return proto === Object.prototype || proto === null;
};
function ownKeyCount(obj) {
  let n = 0;
  for (const _ in obj) n++;
  return n;
}
const isSingleLine = (v) =>
  typeof v === "string" && v.length > 0 && v.indexOf("\n") === -1 && v.indexOf("\r") === -1;
const isNote = (v) => typeof v === "string" && v.indexOf("\n") === -1 && v.indexOf("\r") === -1;
const isId16 = (v) => typeof v === "string" && v.length === 16 && RE_ID16.test(v);
const isId32 = (v) => typeof v === "string" && v.length === 32 && RE_ID32.test(v);
const isDate = (v) => typeof v === "string" && v.length === 10 && realDate(v);
const isDateTime = (v) => typeof v === "string" && realDateTime(v);
const isIntMin = (v, min) => typeof v === "number" && Number.isInteger(v) && v >= min;
const isSignedDec = (v) => typeof v === "string" && RE_SIGNED_DEC.test(v);
const isNonNegDec = (v) => typeof v === "string" && RE_NONNEG_DEC.test(v);
const isNonNegDec2 = (v) => typeof v === "string" && RE_NONNEG_DEC2.test(v);
const isPosDec = (v) => typeof v === "string" && RE_POS_DEC.test(v);
const isOptDec = (v) => typeof v === "string" && RE_OPT_DEC.test(v);

function isAccount(v) {
  if (typeof v !== "string") return false;
  if (validAccounts.has(v)) return true;
  if (!RE_ACCOUNT.test(v)) return false;
  if (validAccounts.size >= 4096) validAccounts.clear();
  validAccounts.add(v);
  return true;
}

function isCommodity(v) {
  if (typeof v !== "string") return false;
  if (validCommodities.has(v)) return true;
  if (v.length === 0 || v.indexOf("\n") !== -1 || v.indexOf("\r") !== -1 || v.indexOf('"') !== -1)
    return false;
  if (validCommodities.size >= 1024) validCommodities.clear();
  validCommodities.add(v);
  return true;
}

function isStringArray(arr, checkItem) {
  if (!Array.isArray(arr)) return false;
  for (let i = 0; i < arr.length; i++) {
    if (!checkItem(arr[i])) return false;
  }
  return true;
}

function isUniqueStrings(arr, checkItem) {
  if (!Array.isArray(arr)) return false;
  const len = arr.length;
  if (len === 0) return true;
  if (len === 1) return checkItem(arr[0]);
  if (len === 2) return checkItem(arr[0]) && checkItem(arr[1]) && arr[0] !== arr[1];
  const seen = new Set();
  for (let i = 0; i < len; i++) {
    const x = arr[i];
    if (!checkItem(x) || seen.has(x)) return false;
    seen.add(x);
  }
  return true;
}

function isCost(v) {
  return (
    isPlainObject(v) &&
    isPosDec(v.amount) &&
    isCommodity(v.commodity) &&
    (v.per === "total" || v.per === "unit") &&
    ownKeyCount(v) === 3
  );
}

function isAssertion(v) {
  return (
    isPlainObject(v) && isSignedDec(v.amount) && isCommodity(v.commodity) && ownKeyCount(v) === 2
  );
}

function isPosting(p) {
  if (!isPlainObject(p)) return false;
  if (!isAccount(p.account) || !isSignedDec(p.amount) || !isCommodity(p.commodity)) return false;
  const cost = p.cost;
  if (cost !== null) {
    if (!isCost(cost)) return false;
    if (cost.commodity === p.commodity) return false;
    if (cost.per === "total" && !RE_NONZERO_DIGIT.test(p.amount)) return false;
  }
  if (p.assert !== null && !isAssertion(p.assert)) return false;
  if (!isStringArray(p.notes, isNote)) return false;
  return ownKeyCount(p) === 6;
}

function postingsBalanced(postings) {
  const len = postings.length;
  // Fast shortcut for the dominant 2-posting same-commodity exact negation case (any digit length).
  if (len === 2) {
    const p0 = postings[0];
    const p1 = postings[1];
    if (p0.cost === null && p1.cost === null && p0.commodity === p1.commodity) {
      const a0 = p0.amount;
      const a1 = p1.amount;
      if (
        (a0.charCodeAt(0) === 45 &&
          a1.charCodeAt(0) !== 45 &&
          a0.length === a1.length + 1 &&
          a0.endsWith(a1)) ||
        (a1.charCodeAt(0) === 45 &&
          a0.charCodeAt(0) !== 45 &&
          a1.length === a0.length + 1 &&
          a1.endsWith(a0))
      ) {
        return true;
      }
    }
  }
  // Safe-integer minor-unit path for 1- or 2-commodity no-cost postings with <=12 chars and <=6 decimals.
  let c0 = null,
    u0 = 0,
    s0 = 0;
  let c1 = null,
    u1 = 0,
    s1 = 0;
  for (let i = 0; i < len; i++) {
    const p = postings[i];
    if (p.cost !== null) return unbalanced(postings) === null;
    const text = p.amount;
    if (text.length > 12) return unbalanced(postings) === null;
    let j = 0;
    let neg = false;
    if (text.charCodeAt(0) === 45) {
      neg = true;
      j = 1;
    }
    let units = 0;
    let scale = 0;
    let seenDot = false;
    for (; j < text.length; j++) {
      const ch = text.charCodeAt(j);
      if (ch === 46) {
        seenDot = true;
        continue;
      }
      units = units * 10 + (ch - 48);
      if (seenDot) scale++;
    }
    if (scale > 6) return unbalanced(postings) === null;
    if (neg) units = -units;
    const comm = p.commodity;
    if (c0 === null || c0 === comm) {
      if (c0 === null) {
        c0 = comm;
        u0 = units;
        s0 = scale;
      } else if (s0 === scale) {
        u0 += units;
      } else if (s0 < scale) {
        const scaledPrev = u0 * POW10[scale - s0];
        if (Math.abs(scaledPrev) > 1e15) return unbalanced(postings) === null;
        u0 = scaledPrev + units;
        s0 = scale;
      } else {
        const scaledAdd = units * POW10[s0 - scale];
        if (Math.abs(scaledAdd) > 1e15) return unbalanced(postings) === null;
        u0 += scaledAdd;
      }
      if (Math.abs(u0) > 1e15) return unbalanced(postings) === null;
    } else if (c1 === null || c1 === comm) {
      if (c1 === null) {
        c1 = comm;
        u1 = units;
        s1 = scale;
      } else if (s1 === scale) {
        u1 += units;
      } else if (s1 < scale) {
        const scaledPrev = u1 * POW10[scale - s1];
        if (Math.abs(scaledPrev) > 1e15) return unbalanced(postings) === null;
        u1 = scaledPrev + units;
        s1 = scale;
      } else {
        const scaledAdd = units * POW10[s1 - scale];
        if (Math.abs(scaledAdd) > 1e15) return unbalanced(postings) === null;
        u1 += scaledAdd;
      }
      if (Math.abs(u1) > 1e15) return unbalanced(postings) === null;
    } else {
      return unbalanced(postings) === null;
    }
  }
  return u0 === 0 && u1 === 0;
}

function isStatementRow(v) {
  if (!isPlainObject(v)) return false;
  const end = v.end;
  const serial = v.serial;
  const page = v.page;
  const sourcePage = v["source-page"];
  const sourceRow = v["source-row"];
  if (end !== null && !isDate(end)) return false;
  if (serial !== null && !isSingleLine(serial)) return false;
  if (page !== null && !isIntMin(page, 1)) return false;
  if (sourcePage !== null && !isIntMin(sourcePage, 1)) return false;
  if (sourceRow !== null && !isIntMin(sourceRow, 1)) return false;
  if (end === null && serial === null && page === null && sourcePage === null && sourceRow === null)
    return false;
  return ownKeyCount(v) === 5;
}

function isReferences(v) {
  if (!isPlainObject(v)) return false;
  const ref = v.reference;
  const orderId = v["order-id"];
  if (ref !== null && !isSingleLine(ref)) return false;
  if (!isUniqueStrings(orderId, isSingleLine)) return false;
  if (ref === null && orderId.length === 0) return false;
  return ownKeyCount(v) === 2;
}

function isMoney(v) {
  return (
    isPlainObject(v) &&
    isOptDec(v.amount) &&
    typeof v.commodity === "string" &&
    RE_CURRENCY_CODE.test(v.commodity) &&
    ownKeyCount(v) === 2
  );
}

function isReimbursement(v) {
  return (
    isPlainObject(v) &&
    isSingleLine(v.group) &&
    (v.label === null || isSingleLine(v.label)) &&
    ownKeyCount(v) === 2
  );
}

function isEstimateExclusion(v) {
  return isPlainObject(v) && isSingleLine(v.reason) && ownKeyCount(v) === 1;
}

function isRuleLink(v) {
  return isPlainObject(v) && isId16(v.id) && isDate(v.occurrence) && ownKeyCount(v) === 2;
}

function isDuplicateLink(v) {
  return (
    isPlainObject(v) &&
    isId16(v.id) &&
    typeof v.reason === "string" &&
    DUPLICATE_REASONS.has(v.reason) &&
    ownKeyCount(v) === 2
  );
}

function compileExtensionField(valSchema) {
  if (!valSchema || typeof valSchema !== "object" || valSchema.$ref || valSchema.anyOf) return null;
  if (valSchema.type === "boolean") return (v) => typeof v === "boolean";
  if (valSchema.type === "integer") {
    const min = valSchema.minimum;
    const max = valSchema.maximum;
    return (v) =>
      typeof v === "number" &&
      Number.isInteger(v) &&
      (min === undefined || v >= min) &&
      (max === undefined || v <= max);
  }
  if (valSchema.type === "string") {
    const pattern = valSchema.pattern ? expression(valSchema.pattern) : null;
    const format = valSchema.format || null;
    if (format && format !== "date") return null;
    const enumSet = valSchema.enum ? new Set(valSchema.enum) : null;
    const minLength = valSchema.minLength || 0;
    return (v) =>
      typeof v === "string" &&
      v.length >= minLength &&
      (!pattern || pattern.test(v)) &&
      (!format || realDate(v)) &&
      (!enumSet || enumSet.has(v));
  }
  return null;
}

function compileExtensionsChecker(schema) {
  const extDef = schema.$defs?.Extensions;
  if (!extDef || extDef.type !== "object" || extDef.additionalProperties !== false) return null;
  const propEntries = Object.entries(extDef.properties || {});
  const required = extDef.required || [];
  if (propEntries.length !== required.length) return null;
  if (propEntries.length === 0) return (v) => isPlainObject(v) && ownKeyCount(v) === 0;
  const groups = [];
  for (const [name, propSchema] of propEntries) {
    if (!Array.isArray(propSchema.anyOf) || propSchema.anyOf.length !== 2) return null;
    const refOpt = propSchema.anyOf.find((o) => o.$ref);
    const nullOpt = propSchema.anyOf.find((o) => o.type === "null");
    if (!refOpt || !nullOpt) return null;
    const groupDef = schema.$defs[refOpt.$ref.slice("#/$defs/".length)];
    if (
      !groupDef ||
      groupDef.type !== "object" ||
      groupDef.additionalProperties !== false ||
      !groupDef["x-group"]
    )
      return null;
    const fieldEntries = Object.entries(groupDef.properties || {});
    if (fieldEntries.length !== (groupDef.required || []).length) return null;
    const fieldChecks = [];
    for (const [key, fieldSchema] of fieldEntries) {
      if (!Array.isArray(fieldSchema.anyOf) || fieldSchema.anyOf.length !== 2) return null;
      const valOpt = fieldSchema.anyOf.find((o) => o.type !== "null");
      const hasNull = fieldSchema.anyOf.some((o) => o.type === "null");
      if (!valOpt || !hasNull) return null;
      const check = compileExtensionField(valOpt);
      if (!check) return null;
      fieldChecks.push({ key, check });
    }
    const fieldCount = fieldChecks.length;
    groups.push({
      name,
      checkGroup: (g) => {
        if (!isPlainObject(g) || ownKeyCount(g) !== fieldCount) return false;
        let anyNonNull = false;
        for (let i = 0; i < fieldCount; i++) {
          const { key, check } = fieldChecks[i];
          if (!Object.hasOwn(g, key)) return false;
          const val = g[key];
          if (val === null) continue;
          anyNonNull = true;
          if (!check(val)) return false;
        }
        return anyNonNull;
      },
    });
  }
  const groupCount = groups.length;
  return (ext) => {
    if (!isPlainObject(ext) || ownKeyCount(ext) !== groupCount) return false;
    for (let i = 0; i < groupCount; i++) {
      const { name, checkGroup } = groups[i];
      if (!Object.hasOwn(ext, name)) return false;
      const g = ext[name];
      if (g !== null && !checkGroup(g)) return false;
    }
    return true;
  };
}

function makeEntryChecker(checkExtensions) {
  return function isEntry(e) {
    if (!isPlainObject(e)) return false;
    if (
      !isId16(e.id) ||
      !isDate(e.date) ||
      (e.status !== "confirmed" && e.status !== "pending") ||
      !isSingleLine(e.description)
    )
      return false;
    if (!isStringArray(e.evidence, isSingleLine)) return false;
    const stmt = e.statement;
    if (stmt !== null) {
      if (!isStatementRow(stmt)) return false;
      if (stmt.end !== null && (stmt.serial === null || stmt.page === null)) return false;
    }
    if (e.references !== null && !isReferences(e.references)) return false;
    if (e.classification !== null && !isSingleLine(e.classification)) return false;
    if (e["original-amount"] !== null && !isMoney(e["original-amount"])) return false;
    if (e.reimbursement !== null && !isReimbursement(e.reimbursement)) return false;
    if (e["excluded-from-estimate"] !== null && !isEstimateExclusion(e["excluded-from-estimate"]))
      return false;
    if (!checkExtensions(e.extensions)) return false;
    if (e.rule !== null && !isRuleLink(e.rule)) return false;
    const dups = e["possible-duplicate-of"];
    if (!Array.isArray(dups)) return false;
    if (dups.length > 0) {
      let prev = "";
      for (let i = 0; i < dups.length; i++) {
        const link = dups[i];
        if (!isDuplicateLink(link) || link.id <= e.id || (i > 0 && link.id <= prev)) return false;
        prev = link.id;
      }
    }
    if (!isStringArray(e.notes, isNote)) return false;
    const postings = e.postings;
    if (!Array.isArray(postings) || postings.length === 0) return false;
    for (let i = 0; i < postings.length; i++) {
      if (!isPosting(postings[i])) return false;
    }
    if (!postingsBalanced(postings)) return false;
    return ownKeyCount(e) === 16;
  };
}

function isSchedule(v) {
  if (!isPlainObject(v)) return false;
  const anchor = v["anchor-day"];
  return (
    (v.every === "month" || v.every === "year") &&
    isDate(v.from) &&
    isIntMin(v.interval, 1) &&
    (anchor === null ||
      (typeof anchor === "number" && Number.isInteger(anchor) && anchor >= 1 && anchor <= 31)) &&
    ownKeyCount(v) === 4
  );
}

function isOrigin(v) {
  return (
    isPlainObject(v) &&
    typeof v.kind === "string" &&
    ORIGIN_KINDS.has(v.kind) &&
    (v.words === null || typeof v.words === "string") &&
    isUniqueStrings(v["entry-ids"], isId16) &&
    typeof v["came-back"] === "boolean" &&
    ownKeyCount(v) === 4
  );
}

function isRemoval(v) {
  return (
    isPlainObject(v) &&
    isDate(v.date) &&
    isUniqueStrings(v["entry-ids"], isId16) &&
    ownKeyCount(v) === 2
  );
}

function isBill(v) {
  return (
    isPlainObject(v) &&
    isNonNegDec(v.amount) &&
    isDate(v.received) &&
    (v["pay-by"] === null || isDate(v["pay-by"])) &&
    isDate(v.occurrence) &&
    isUniqueStrings(v.evidence, isSingleLine) &&
    ownKeyCount(v) === 5
  );
}

function isRule(r) {
  if (!isPlainObject(r)) return false;
  if (
    !isId16(r.id) ||
    !isDate(r.date) ||
    (r.status !== "confirmed" && r.status !== "pending") ||
    !isSingleLine(r.description) ||
    !isSchedule(r.schedule) ||
    (r.amount !== "fixed" && r.amount !== "varies") ||
    typeof r.lifecycle !== "string" ||
    !RULE_LIFECYCLES.has(r.lifecycle)
  )
    return false;
  if (r.origin !== null && !isOrigin(r.origin)) return false;
  if (r.created !== null && !isDate(r.created)) return false;
  if (r.removal !== null && !isRemoval(r.removal)) return false;
  if (r.bill !== null && !isBill(r.bill)) return false;
  if (!isStringArray(r.evidence, isSingleLine)) return false;
  if (r.references !== null && !isReferences(r.references)) return false;
  if (r.classification !== null && !isSingleLine(r.classification)) return false;
  if (r["original-amount"] !== null && !isMoney(r["original-amount"])) return false;
  if (r.reimbursement !== null && !isReimbursement(r.reimbursement)) return false;
  if (r["excluded-from-estimate"] !== null && !isEstimateExclusion(r["excluded-from-estimate"]))
    return false;
  if (!isStringArray(r.notes, isNote)) return false;
  const postings = r.postings;
  if (!Array.isArray(postings) || postings.length === 0) return false;
  for (let i = 0; i < postings.length; i++) {
    const p = postings[i];
    if (!isPosting(p) || p.assert !== null) return false;
  }
  if (!postingsBalanced(postings)) return false;
  if (r.date !== r.schedule.from) return false;
  if (r.lifecycle === "removed" && r.removal === null) return false;
  if (
    r.amount === "varies" &&
    (postings.length !== 2 ||
      postings[0].commodity !== postings[1].commodity ||
      postings[0].cost !== null ||
      postings[1].cost !== null)
  )
    return false;
  if (
    r.bill !== null &&
    (r.amount !== "varies" || !RE_NONZERO_DIGIT.test(r.bill.amount) || r.bill.occurrence !== r.date)
  )
    return false;
  return ownKeyCount(r) === 19;
}

function isStatementMember(m) {
  if (!isPlainObject(m)) return false;
  if (
    !isDate(m.date) ||
    typeof m.serial !== "string" ||
    m.serial.length < 1 ||
    typeof m.description !== "string" ||
    m.description.length < 1 ||
    !isNonNegDec(m.amount) ||
    (m.direction !== "Debit" && m.direction !== "Credit")
  )
    return false;
  const cit = m.citation;
  if (!isPlainObject(cit) || ownKeyCount(cit) !== 2) return false;
  const validCit =
    (isIntMin(cit.page, 1) && isIntMin(cit.line, 1)) ||
    (typeof cit.sheet === "string" && cit.sheet.length >= 1 && isIntMin(cit.row, 1));
  if (!validCit) return false;
  if (m.reference !== null && typeof m.reference !== "string") return false;
  if (m.balance !== null && !isSignedDec(m.balance)) return false;
  if (m["entry-id"] !== null && !isId16(m["entry-id"])) return false;
  if (typeof m.disposition !== "string" || !STATEMENT_DISPOSITIONS.has(m.disposition)) return false;
  if (!isUniqueStrings(m["review-candidates"], isId16)) return false;
  return ownKeyCount(m) === 11;
}

function isStatement(s) {
  if (!isPlainObject(s)) return false;
  if (s.kind === "card") {
    return (
      isId16(s.id) &&
      isAccount(s.account) &&
      isDate(s.start) &&
      isDate(s.end) &&
      typeof s.source === "string" &&
      RE_BILLS_PDF.test(s.source) &&
      isNonNegDec2(s["previous-balance"]) &&
      isNonNegDec2(s.purchases) &&
      (s["cash-advances"] === null || isNonNegDec2(s["cash-advances"])) &&
      isNonNegDec2(s.credits) &&
      isNonNegDec2(s["total-due"]) &&
      isIntMin(s.rows, 1) &&
      ownKeyCount(s) === 12
    );
  }
  if (s.kind === "bank") {
    if (
      !isId16(s.id) ||
      !isAccount(s.account) ||
      !isDate(s.start) ||
      !isDate(s.end) ||
      typeof s.source !== "string" ||
      !RE_BILLS_EXT.test(s.source) ||
      (s["source-balance-style"] !== null && s["source-balance-style"] !== "debt") ||
      !isSignedDec(s["opening-balance"]) ||
      !isSignedDec(s["closing-balance"]) ||
      !isNonNegDec(s.debits) ||
      !isNonNegDec(s.credits) ||
      !isIntMin(s.rows, 1) ||
      (s["assertion-id"] !== null && !isId16(s["assertion-id"])) ||
      !isSingleLine(s.reader)
    )
      return false;
    if (s["source-balance-style"] === null && s["assertion-id"] === null) return false;
    if (!Array.isArray(s.members) || s.members.length === 0) return false;
    for (let i = 0; i < s.members.length; i++) {
      if (!isStatementMember(s.members[i])) return false;
    }
    return ownKeyCount(s) === 15;
  }
  return false;
}

function isTrashFile(f) {
  return (
    isPlainObject(f) &&
    typeof f.original === "string" &&
    RE_TRASH_ORIG.test(f.original) &&
    typeof f.stored === "string" &&
    RE_TRASH_STORED.test(f.stored) &&
    ownKeyCount(f) === 2
  );
}

function isKeptFile(f) {
  return (
    isPlainObject(f) &&
    typeof f.path === "string" &&
    RE_TRASH_ORIG.test(f.path) &&
    isIntMin(f.citations, 1) &&
    ownKeyCount(f) === 2
  );
}

function isRuleChange(c) {
  return (
    isPlainObject(c) &&
    isId16(c.id) &&
    (c.before === null || isRule(c.before)) &&
    (c.after === null || isRule(c.after)) &&
    ownKeyCount(c) === 3
  );
}

function makeTrashItemChecker(isEntry) {
  return function isTrashItem(t) {
    if (!isPlainObject(t)) return false;
    if (
      !isId32(t.id) ||
      !isEntry(t.entry) ||
      !isDateTime(t["removed-at"]) ||
      (t["added-at"] !== null && !isDateTime(t["added-at"])) ||
      typeof t.reason !== "string" ||
      !isIntMin(t.index, 0)
    )
      return false;
    if (!Array.isArray(t.files) || !Array.isArray(t.kept) || !Array.isArray(t["rule-changes"]))
      return false;
    for (let i = 0; i < t.files.length; i++) if (!isTrashFile(t.files[i])) return false;
    for (let i = 0; i < t.kept.length; i++) if (!isKeptFile(t.kept[i])) return false;
    for (let i = 0; i < t["rule-changes"].length; i++)
      if (!isRuleChange(t["rule-changes"][i])) return false;
    const links = t["duplicate-links"];
    if (!isPlainObject(links)) return false;
    for (const key in links) {
      if (!isId16(key)) return false;
      const arr = links[key];
      if (!Array.isArray(arr)) return false;
      for (let i = 0; i < arr.length; i++) if (!isDuplicateLink(arr[i])) return false;
    }
    return ownKeyCount(t) === 10;
  };
}

const fastStoreValidators = new WeakMap();
function getFastStoreValidators(schema) {
  let cached = fastStoreValidators.get(schema);
  if (cached !== undefined) return cached;
  if (schema?.$id !== STORE_SCHEMA_ID || schema["x-format"] !== CURRENT_FORMAT || !schema.$defs) {
    fastStoreValidators.set(schema, null);
    return null;
  }
  const checkExtensions = compileExtensionsChecker(schema);
  if (!checkExtensions) {
    fastStoreValidators.set(schema, null);
    return null;
  }
  const isEntry = makeEntryChecker(checkExtensions);
  const isTrashItem = makeTrashItemChecker(isEntry);
  cached = {
    ExpenseYear: (value, label) => {
      if (!Array.isArray(value)) {
        validate(value, schema.$defs.ExpenseYear, label, schema);
        return;
      }
      const itemSchema = schema.$defs.ExpenseYear.items;
      for (let i = 0; i < value.length; i++) {
        if (!isEntry(value[i])) validate(value[i], itemSchema, `${label}.${i}`, schema);
      }
    },
    Forecast: (value, label) => {
      if (!Array.isArray(value)) {
        validate(value, schema.$defs.Forecast, label, schema);
        return;
      }
      const itemSchema = schema.$defs.Forecast.items;
      for (let i = 0; i < value.length; i++) {
        if (!isRule(value[i])) validate(value[i], itemSchema, `${label}.${i}`, schema);
      }
    },
    Statements: (value, label) => {
      if (!Array.isArray(value)) {
        validate(value, schema.$defs.Statements, label, schema);
        return;
      }
      const itemSchema = schema.$defs.Statements.items;
      for (let i = 0; i < value.length; i++) {
        if (!isStatement(value[i])) validate(value[i], itemSchema, `${label}.${i}`, schema);
      }
    },
    Trash: (value, label) => {
      if (!Array.isArray(value)) {
        validate(value, schema.$defs.Trash, label, schema);
        return;
      }
      const itemSchema = schema.$defs.Trash.items;
      for (let i = 0; i < value.length; i++) {
        if (!isTrashItem(value[i])) validate(value[i], itemSchema, `${label}.${i}`, schema);
      }
    },
    RecurringSettings: (value, label) => {
      if (
        !isPlainObject(value) ||
        !isUniqueStrings(value["never-automatic"], isAccount) ||
        ownKeyCount(value) !== 1
      ) {
        validate(value, schema.$defs.RecurringSettings, label, schema);
      }
    },
  };
  fastStoreValidators.set(schema, cached);
  return cached;
}

/** Validate one store document against the definition x-documents names for its path. */
export function validateDocument(value, schema, documentPath, label = documentPath) {
  const reference = schema["x-documents"][documentPath];
  const defName = reference.slice("#/$defs/".length);
  const fast = getFastStoreValidators(schema)?.[defName];
  if (fast) {
    fast(value, label);
    return;
  }
  validate(value, schema.$defs[defName], label, schema);
}
