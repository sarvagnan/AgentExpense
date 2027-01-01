import {
  useCallback,
  useId,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type AriaAttributes,
  type KeyboardEvent,
  type Ref,
} from "react";
import { flushSync } from "react-dom";
import { dashboard } from "./data";
import type { DashboardData } from "./data-types";
import type { Accounts } from "./account-metadata";
import {
  accountFieldLabel,
  accountKindParents,
  createAccountIndex,
  newAccountPath,
  searchAccounts,
  searchText,
  type IndexedAccount,
} from "./account-labels";

export type CreatedAccount = { created: true; kind?: string };
type Kind = keyof typeof accountKindParents;
const paymentKinds: Kind[] = ["bank", "card", "cash", "wallet", "loan", "person"];
const noKinds: readonly Kind[] = [];
const allKinds = Object.keys(accountKindParents) as Kind[];
type Index = ReturnType<typeof createAccountIndex>;
const indexCache = new WeakMap<DashboardData, WeakMap<Accounts, Index>>();

function dashboardIndex(metadata: Accounts) {
  let snapshot = indexCache.get(dashboard);
  if (!snapshot) indexCache.set(dashboard, (snapshot = new WeakMap()));
  let index = snapshot.get(metadata);
  if (!index) {
    index = createAccountIndex(metadata, dashboard.transactions, dashboard.meta.today);
    snapshot.set(metadata, index);
  }
  return index;
}

type PickerProps = {
  value: string;
  onChange: (account: string, detail?: CreatedAccount) => void;
  attributes?: AriaAttributes;
  label?: string;
  /** Shown while no account is chosen. */
  placeholder?: string;
  only?: "category" | "payment";
  hint?: string;
  existing?: boolean;
  readOnly?: boolean;
  disabled?: boolean;
  required?: boolean;
  name?: string;
  inputRef?: Ref<HTMLInputElement>;
  /** Forms can narrow the known list to compatible accounts. */
  allow?: (path: string) => boolean;
  className?: string;
  metadata?: Accounts;
};

type Row = { key: string; text: string } & (
  | { type: "account"; account: IndexedAccount }
  | { type: "group"; group: string }
  | { type: "page"; offset: number }
  | { type: "back" | "clear" | "create" }
);

const accountRow = (account: IndexedAccount): Row => ({
  key: account.path,
  text: account.label,
  type: "account",
  account,
});

function PickerOption({
  row,
  id,
  active,
  currency,
  choose,
}: {
  row: Row;
  id: string;
  active: boolean;
  currency?: string;
  choose: (row: Row) => void;
}) {
  return (
    <button
      type="button"
      role="option"
      id={id}
      aria-selected={active}
      data-account={row.type === "account" ? row.account.path : undefined}
      tabIndex={-1}
      onClick={() => choose(row)}
    >
      <span>{row.text}</span>
      {row.type === "account" && (
        <small>
          {row.account.path}
          {currency && ` · ${currency}`}
        </small>
      )}
    </button>
  );
}

function placePopup(popup: HTMLElement, anchor: HTMLElement) {
  const viewport = window.visualViewport;
  const bounds = anchor.getBoundingClientRect();
  const margin = 8;
  const start = (viewport?.offsetTop ?? 0) + margin;
  const end = (viewport?.offsetTop ?? 0) + (viewport?.height ?? innerHeight) - margin;
  const below = end - bounds.bottom - 4;
  const above = bounds.top - start - 4;
  const up = below < 250 && above > below;
  const available = Math.min(320, up ? above : below);
  const left = (viewport?.offsetLeft ?? 0) + margin;
  const right = (viewport?.offsetLeft ?? 0) + (viewport?.width ?? innerWidth) - margin;
  const width = Math.min(right - left, Math.max(bounds.width, 272));
  Object.assign(popup.style, {
    left: Math.max(left, Math.min(bounds.left, right - width)) + "px",
    width: width + "px",
    top: up ? "auto" : Math.max(start, bounds.bottom + 4) + "px",
    bottom: up ? innerHeight - Math.min(end, bounds.top - 4) + "px" : "auto",
    maxHeight: Math.max(0, available) + "px",
  });
}

/** For a button that isn't the form's Save: typed text that names no account stops it too. */
export function unsettledAccount(form: HTMLFormElement | null) {
  const field = form?.querySelector<HTMLInputElement>("[data-unsettled]");
  field?.focus();
  return !!field;
}

export function AccountPicker({
  value,
  onChange,
  attributes,
  label = "Account",
  placeholder = "Choose",
  only,
  hint,
  existing,
  readOnly,
  disabled,
  required = true,
  name,
  allow,
  inputRef,
  className = "",
  metadata = dashboard.meta.accounts,
}: PickerProps) {
  const id = useId();
  const root = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const popup = useRef<HTMLDivElement>(null);
  useImperativeHandle(inputRef, () => input.current!, []);
  const [query, setQuery] = useState<string | null>(null);
  // Text left in the field that names no account. It stays, and stops the form's Save.
  const [unsettled, setUnsettled] = useState(false);
  const pressing = useRef(false);
  const [group, setGroup] = useState("");
  const [groupOffset, setGroupOffset] = useState(0);
  const [active, setActive] = useState(-1);
  const [creating, setCreating] = useState<string | null>(null);
  const index = dashboardIndex(metadata);
  const choices = useMemo(
    () =>
      index.accounts.filter(
        ({ path }) =>
          (!allow || allow(path)) &&
          (only === "category"
            ? /^(Expenses|Income):/.test(path)
            : only !== "payment" || paymentKinds.includes(metadata[path]?.kind as Kind)),
      ),
    [index, metadata, only, allow],
  );
  // Settings locks the account once its details change. Unsettled text must stay correctable.
  const locked = disabled && !unsettled;
  const opened = query !== null && !unsettled && !readOnly && !locked;
  const groups = useMemo(() => {
    const result = new Map<string, IndexedAccount[]>();
    if (!opened) return [];
    for (const account of choices) {
      const key = account.group.key;
      const members = result.get(key);
      if (members) members.push(account);
      else result.set(key, [account]);
    }
    return [...result.values()]
      .sort(
        (a, b) =>
          a[0].group.order - b[0].group.order || a[0].group.label.localeCompare(b[0].group.label),
      )
      .map((members) => ({
        key: members[0].group.key,
        label: members[0].group.label,
        members: members.sort(index.byName),
      }));
  }, [choices, index, opened]);
  const typed = query?.trim() ?? "";
  const suggestions = useMemo(
    () => (opened ? index.suggest(choices, hint) : []),
    [choices, hint, index, opened],
  );
  const selectedLabel = value
    ? (index.labels.get(value) ?? accountFieldLabel(value, metadata))
    : "";
  const close = useCallback(() => {
    setQuery(null);
    setUnsettled(false);
    setGroup("");
    setGroupOffset(0);
    setActive(-1);
  }, []);
  const open = (text = "", position = -1) => {
    if (input.current?.matches(":disabled")) return;
    setQuery(text);
    setUnsettled(false);
    setGroup("");
    setGroupOffset(0);
    setActive(position);
  };
  const finish = (path: string, detail?: CreatedAccount) => {
    close();
    setCreating(null);
    onChange(path, detail);
    input.current?.focus({ preventScroll: true });
  };

  // The account may change elsewhere, such as Discard kept edits. Text typed before that is over.
  const [shownValue, setShownValue] = useState(value);
  if (shownValue !== value) {
    setShownValue(value);
    if (unsettled) close();
  }
  const noun = only === "category" ? "a category" : "an account";
  const settleMessage =
    `Choose ${noun} from the list` +
    (existing ? "" : " or create it") +
    (value ? `, or clear this to keep “${selectedLabel}”.` : ".");
  /** Leaving takes the account the text names exactly. Other text stays for the person to settle. */
  function leave() {
    if (!opened) return;
    const text = searchText(typed);
    if (!text || [value, selectedLabel].some((shown) => shown && searchText(shown) === text)) {
      close();
      return;
    }
    const paths = choices.filter(({ path }) => searchText(path) === text);
    const named = paths.length
      ? paths
      : choices.filter((choice) => searchText(choice.label) === text);
    if (named.length === 1) {
      close();
      onChange(named[0].path);
    } else {
      setUnsettled(true);
      setActive(-1);
    }
  }

  const targetGroup = groups.find(({ key }) => key === group);
  const result = typed ? searchAccounts(choices, typed) : undefined;
  const browse = !typed && !targetGroup;
  const groupPage = (offset: number) => {
    setGroupOffset(offset);
    setActive(1);
    if (popup.current) popup.current.scrollTop = 0;
  };
  const rows: Row[] = !opened
    ? []
    : result
      ? result.matches.map(accountRow)
      : targetGroup
        ? [
            { key: "back", text: "All groups", type: "back" },
            ...(groupOffset
              ? [
                  {
                    key: "previous",
                    text: "Previous accounts",
                    type: "page" as const,
                    offset: groupOffset - 50,
                  },
                ]
              : []),
            ...targetGroup.members.slice(groupOffset, groupOffset + 50).map(accountRow),
            ...(targetGroup.members.length > groupOffset + 50
              ? [
                  {
                    key: "next",
                    text: "More in " + targetGroup.label,
                    type: "page" as const,
                    offset: groupOffset + 50,
                  },
                ]
              : []),
          ]
        : [
            ...suggestions.map(accountRow),
            ...groups.map(({ key, label: groupLabel, members }) => ({
              key,
              text: `${groupLabel} (${members.length})`,
              type: "group" as const,
              group: key,
            })),
          ];
  if (opened && value && !typed)
    rows.push({ key: "clear", text: "Clear selection", type: "clear" });
  if (opened && typed && !existing && !index.labels.has(typed))
    rows.push({
      key: "create",
      text: `Create “${typed}”`,
      type: "create",
    });
  const activeRow = Math.min(active, rows.length - 1);

  // Keep the popup in the top layer, above dialog scroll regions and the phone keyboard.
  useLayoutEffect(() => {
    if (!opened) return;
    const anchor = input.current!;
    const panel = popup.current!;
    const place = () => placePopup(panel, anchor);
    place();
    panel.showPopover();
    const viewport = window.visualViewport;
    viewport?.addEventListener("resize", place);
    viewport?.addEventListener("scroll", place);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    const observer = new MutationObserver(() => {
      if (anchor.matches(":disabled")) close();
    });
    for (
      let fieldset = anchor.closest("fieldset");
      fieldset;
      fieldset = fieldset.parentElement?.closest("fieldset") ?? null
    )
      observer.observe(fieldset, { attributes: true, attributeFilter: ["disabled"] });
    return () => {
      observer.disconnect();
      if (panel.matches(":popover-open")) panel.hidePopover();
      viewport?.removeEventListener("resize", place);
      viewport?.removeEventListener("scroll", place);
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [close, opened]);
  const latestLeave = useRef(leave);
  useLayoutEffect(() => {
    latestLeave.current = leave;
  });
  const typing = query !== null;
  useLayoutEffect(() => {
    if (!typing) return;
    let released = 0;
    const settle = () => {
      pressing.current = false;
      window.clearTimeout(released);
      flushSync(() => latestLeave.current());
    };
    const press = (event: PointerEvent) => {
      pressing.current = !root.current?.contains(event.target as Node);
    };
    // Settling may move what is being pressed, so it waits for the click. A press without one,
    // such as on a disabled button, settles soon after. A tap's click may follow its release.
    const release = (event: PointerEvent) => {
      if (pressing.current)
        released = window.setTimeout(settle, event.pointerType === "mouse" ? 0 : 350);
    };
    const click = () => {
      if (pressing.current) settle();
    };
    const stop = (event: SubmitEvent) => {
      settle();
      if (!input.current?.hasAttribute("data-unsettled")) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      input.current.focus();
    };
    const form = root.current?.closest("form");
    document.addEventListener("pointerdown", press, true);
    document.addEventListener("pointerup", release, true);
    document.addEventListener("pointercancel", release, true);
    document.addEventListener("click", click, true);
    form?.addEventListener("submit", stop, true);
    return () => {
      pressing.current = false;
      window.clearTimeout(released);
      document.removeEventListener("pointerdown", press, true);
      document.removeEventListener("pointerup", release, true);
      document.removeEventListener("pointercancel", release, true);
      document.removeEventListener("click", click, true);
      form?.removeEventListener("submit", stop, true);
    };
  }, [typing]);
  useLayoutEffect(() => {
    const panel = popup.current;
    if (!opened || !panel) return;
    const selected = document.getElementById(`${id}-option-${activeRow}`);
    if (!selected) return;
    const box = selected.getBoundingClientRect();
    const list = panel.getBoundingClientRect();
    if (box.bottom > list.bottom) panel.scrollTop += box.bottom - list.bottom;
    if (box.top < list.top) panel.scrollTop += box.top - list.top;
  }, [opened, activeRow, id]);
  const problem = unsettled ? settleMessage : required && !value ? `Choose ${noun}.` : "";
  useLayoutEffect(() => {
    input.current?.setCustomValidity(problem);
  }, [problem]);

  function choose(row: Row) {
    switch (row.type) {
      case "account":
        finish(row.account.path);
        break;
      case "group":
        setGroup(row.group);
        groupPage(0);
        break;
      case "page":
        groupPage(row.offset);
        break;
      case "back":
        open("", 0);
        break;
      case "clear":
        finish("");
        break;
      case "create":
        close();
        setCreating(typed);
        break;
    }
  }

  function keys(event: KeyboardEvent<HTMLInputElement>) {
    if (readOnly || creating !== null || event.nativeEvent.isComposing) return;
    const { key } = event;
    if (!opened && (key === "ArrowDown" || (unsettled && key === "Enter"))) {
      event.preventDefault();
      open(query ?? "", 0);
      return;
    }
    if (unsettled && key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    if (!opened) return;
    if (key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
    } else if (key === "Enter") {
      event.preventDefault();
      const row = rows[activeRow];
      if (row) choose(row);
      else close();
    } else if (["ArrowDown", "ArrowUp", "Home", "End"].includes(key)) {
      event.preventDefault();
      if (key === "Home") setActive(0);
      else if (key === "End" || (key === "ArrowUp" && activeRow < 0)) setActive(rows.length - 1);
      else
        setActive(
          Math.max(0, Math.min(rows.length - 1, activeRow + (key === "ArrowDown" ? 1 : -1))),
        );
    }
  }

  function option(row: Row, position: number) {
    return (
      <PickerOption
        key={row.key}
        row={row}
        id={`${id}-option-${position}`}
        active={activeRow === position}
        currency={row.type === "account" ? metadata[row.account.path]?.currency : undefined}
        choose={choose}
      />
    );
  }

  return (
    <div
      className={`account-picker ${className}`}
      ref={root}
      onBlur={(event) => {
        // Another window took the focus: the person is still in this field.
        if (document.activeElement === input.current || pressing.current) return;
        if (!event.currentTarget.contains(event.relatedTarget)) leave();
      }}
    >
      <label htmlFor={id}>{label}</label>
      <input
        {...attributes}
        ref={input}
        id={id}
        className="field account-picker-input"
        role={readOnly ? undefined : "combobox"}
        aria-expanded={readOnly ? undefined : opened}
        aria-controls={opened ? id + "-list" : undefined}
        aria-autocomplete={readOnly ? undefined : "list"}
        aria-activedescendant={opened && activeRow >= 0 ? `${id}-option-${activeRow}` : undefined}
        aria-required={(!readOnly && required) || undefined}
        aria-invalid={unsettled || attributes?.["aria-invalid"]}
        aria-describedby={
          [attributes?.["aria-describedby"], unsettled && id + "-problem"]
            .filter(Boolean)
            .join(" ") || undefined
        }
        data-unsettled={unsettled || undefined}
        value={opened || unsettled ? (query ?? "") : selectedLabel}
        title={value}
        placeholder={opened ? selectedLabel || "Search" : placeholder}
        autoComplete="off"
        spellCheck={false}
        readOnly={readOnly || creating !== null}
        disabled={locked}
        onFocus={(event) => {
          if (!opened && !readOnly) event.currentTarget.select();
        }}
        onClick={() => {
          if (!opened && !readOnly && creating === null) open(query ?? "");
        }}
        onChange={(event) => {
          event.stopPropagation();
          open(event.target.value, event.target.value.trim() ? 0 : -1);
        }}
        onKeyDown={keys}
      />
      {unsettled && (
        <small id={id + "-problem"} className="field-error" role="status">
          {settleMessage}
        </small>
      )}
      {name && <input type="hidden" name={name} value={value} />}
      {opened && (
        <div
          ref={popup}
          className="account-picker-popup"
          popover="manual"
          // A long list scrolls, and Tab would otherwise stop there instead of leaving the field.
          tabIndex={-1}
          onMouseDown={(event) => event.preventDefault()}
        >
          <div role="listbox" id={id + "-list"} aria-label={label}>
            {browse && suggestions.length > 0 ? (
              <>
                <div role="group" aria-label="Suggested">
                  <span aria-hidden="true" className="account-picker-heading">
                    Suggested
                  </span>
                  {rows.slice(0, suggestions.length).map(option)}
                </div>
                {rows
                  .slice(suggestions.length)
                  .map((row, offset) => option(row, offset + suggestions.length))}
              </>
            ) : (
              rows.map(option)
            )}
          </div>
          {result && result.count > 50 && (
            <p role="status">{result.count - 50} more matches. Keep typing to narrow the list.</p>
          )}
          {!rows.length && <p role="status">No matching accounts.</p>}
        </div>
      )}
      {creating !== null && (
        <NewAccountFields
          initial={creating}
          current={value}
          paths={index.labels}
          kinds={only === "category" ? noKinds : only === "payment" ? paymentKinds : allKinds}
          customPaths={!only}
          paymentOnly={only === "payment"}
          onCreate={(path, kind) => finish(path, { created: true, ...(kind ? { kind } : {}) })}
          cancel={() => {
            setCreating(null);
            input.current?.focus({ preventScroll: true });
          }}
        />
      )}
    </div>
  );
}

function initialParent(path: string) {
  const parts = path.split(":");
  if (!["Expenses", "Income", "Equity"].includes(parts[0])) return "Expenses";
  return (parts.length > 2 ? parts.slice(0, -1) : parts).join(":");
}

export function NewAccountFields({
  initial = "",
  current = "",
  paths,
  kinds = noKinds,
  paymentOnly,
  customPaths,
  onCreate,
  cancel,
}: {
  initial?: string;
  current?: string;
  paths: ReadonlyMap<string, string>;
  kinds?: readonly Kind[];
  paymentOnly?: boolean;
  customPaths?: boolean;
  onCreate?: (path: string, kind: string) => void;
  cancel?: () => void;
}) {
  const id = useId();
  const root = useRef<HTMLDivElement>(null);
  const nameField = useRef<HTMLInputElement>(null);
  const [unfinished, setUnfinished] = useState(false);
  const [kind, setKind] = useState<string>(
    () =>
      kinds.find((candidate) => initial.startsWith(accountKindParents[candidate] + ":")) ||
      (/^(Assets|Liabilities):/.test(initial) || paymentOnly ? kinds[0] : "") ||
      "",
  );
  const parentFor = (chosen: string) =>
    chosen ? accountKindParents[chosen as Kind] : initialParent(current);
  const [parent, setParent] = useState(() => parentFor(kind));
  const [name, setName] = useState(initial);
  const path = newAccountPath(name, parent, kind, customPaths);
  const duplicate = paths.has(path);
  const useLabel = `Use this ${kind ? "account" : "category"}`;
  const error = duplicate
    ? "This name already exists."
    : name.trim() && !path
      ? "Check the name and where it goes."
      : unfinished
        ? `Choose “${useLabel}” or “Cancel” first.`
        : "";
  const parents = useMemo(() => {
    const available = new Set(
      kind
        ? ["Assets", "Liabilities", accountKindParents[kind as Kind]]
        : ["Expenses", "Income", "Equity"],
    );
    for (const account of paths.keys()) {
      const parts = account.split(":");
      if (!available.has(parts[0])) continue;
      for (let depth = 2; depth <= parts.length; depth++)
        available.add(parts.slice(0, depth).join(":"));
    }
    return [...available]
      .sort((a, b) => a.localeCompare(b))
      .map((value) => ({ value, search: searchText(value) }));
  }, [kind, paths]);
  const parentOptions = parents
    .filter(({ search }) => search.includes(searchText(parent)))
    .slice(0, 20);

  useLayoutEffect(() => {
    if (nameField.current?.closest(".account-picker"))
      nameField.current.focus({ preventScroll: true });
  }, []);
  // Saving the form around an unfinished new name would keep the old account, so stop it here.
  useLayoutEffect(() => {
    const form = onCreate && root.current?.closest("form");
    if (!form) return;
    const stop = (event: SubmitEvent) => {
      event.preventDefault();
      event.stopPropagation();
      setUnfinished(true);
      nameField.current?.focus();
    };
    form.addEventListener("submit", stop, true);
    return () => form.removeEventListener("submit", stop, true);
  }, [onCreate]);
  useLayoutEffect(() => {
    if (!onCreate) nameField.current?.setCustomValidity(error);
  }, [error, onCreate]);
  return (
    <div
      ref={root}
      className="account-create-fields"
      onKeyDown={(event) => {
        if (event.nativeEvent.isComposing) return;
        if (event.key === "Escape" && cancel) {
          event.preventDefault();
          event.stopPropagation();
          cancel();
        } else if (event.key === "Enter" && onCreate && event.target instanceof HTMLInputElement) {
          event.preventDefault();
          if (path && !duplicate) onCreate(path, kind);
        }
      }}
    >
      {kinds.length > 0 && (
        <label>
          Kind
          <select
            aria-label="Kind"
            className="field"
            value={kind}
            onChange={(event) => {
              setKind(event.target.value);
              setParent(parentFor(event.target.value));
            }}
          >
            {!paymentOnly && <option value="">Category</option>}
            {kinds.map((chosen) => (
              <option key={chosen} value={chosen}>
                {chosen[0].toUpperCase() + chosen.slice(1)}
              </option>
            ))}
          </select>
        </label>
      )}
      <label>
        Name
        <input
          ref={nameField}
          className="field"
          value={name}
          onChange={(event) => {
            setName(event.target.value);
            setUnfinished(false);
          }}
          required={!onCreate}
          autoComplete="off"
          spellCheck={false}
          aria-describedby={id + "-preview"}
          aria-invalid={!!error || undefined}
        />
      </label>
      {!name.includes(":") && (
        <label>
          Inside
          <input
            aria-label="Inside"
            className="field"
            list={id + "-parents"}
            value={parent}
            onChange={(event) => setParent(event.target.value)}
            onFocus={(event) => event.currentTarget.select()}
            autoComplete="off"
            spellCheck={false}
          />
          <datalist id={id + "-parents"}>
            {parentOptions.map(({ value }) => (
              <option key={value} value={value} />
            ))}
          </datalist>
        </label>
      )}
      <p id={id + "-preview"} className="live-hint" aria-live="polite">
        {error || (path ? "Full name: " + path : "")}
      </p>
      {onCreate ? (
        <div className="account-create-actions">
          <button className="button" type="button" onClick={cancel}>
            Cancel
          </button>
          <button
            className="button primary"
            type="button"
            disabled={!path || duplicate}
            onClick={() => onCreate(path, kind)}
          >
            {useLabel}
          </button>
        </div>
      ) : (
        <input type="hidden" name="account" value={path} />
      )}
    </div>
  );
}
