import { useEffect, useRef, useState } from "react";
import { Dialog, Icon, type IconName, useDocumentScrollLock } from "./ui";
import { BasicSettings, AccountCurrency, clearSettingsDraft } from "./settings-dialog";
import { OwnerSettings } from "./owner-settings";
import { dashboard } from "./data";
import type { AgentStatus } from "./live/agent-status";
import { FullCheck } from "./live/full-check";
import { knownUpdateStatus, refreshUpdateStatus, UpdateNotice } from "./live/update-notice";
import "./styles/settings.css";

type Group = {
  category: string;
  title: string;
  icon: IconName;
  tasks: Record<string, string>;
  keywords: string;
};
const sections: Group[] = [
  {
    category: "General",
    title: "Ledger & display",
    icon: "journal",
    tasks: { ledger: "Ledger details", locale: "Numbers and dates" },
    keywords: "name main currency home time zone appearance light dark language region",
  },
  {
    category: "General",
    title: "Agents & models",
    icon: "integrity",
    tasks: { agents: "Agents and models" },
    keywords: "add weekly reviewer service provider status sign in usage limit fallback profile",
  },
  {
    category: "General",
    title: "Weekly review",
    icon: "calendar",
    tasks: { schedule: "Weekly review" },
    keywords: "schedule day automatic",
  },
  {
    category: "General",
    title: "Instructions & access",
    icon: "pencil",
    tasks: {
      instructions: "Personal instructions",
      "rules-file": "Whole rules file",
      history: "Older records",
    },
    keywords: "privacy journal history rules agents.md",
  },
  {
    category: "Bookkeeping",
    title: "Accounts & categories",
    icon: "accounts",
    tasks: {
      account: "Names and aliases",
      currency: "Account currency",
      create: "New account or category",
      category: "Category groups",
      opening: "Starting balances",
    },
    keywords: "opening points bank cash wallet",
  },
  {
    category: "Bookkeeping",
    title: "Statements",
    icon: "import",
    tasks: { reader: "Statement readers and columns" },
    keywords: "import file mapping sample",
  },
  {
    category: "Bookkeeping",
    title: "Recurring payments",
    icon: "pending",
    tasks: {
      exclude: "Automatic rules",
      backfill: "Find recurring payments",
      "catch-up": "Catch up schedules",
    },
    keywords: "exclude categories",
  },
  {
    category: "Bookkeeping",
    title: "Investments",
    icon: "forecast",
    tasks: {
      investments: "Views and price source",
      fund: "Fund mappings",
      price: "Enter a price",
      refresh: "Check prices",
    },
    keywords: "nav holdings",
  },
  {
    category: "Bookkeeping",
    title: "Extra fields",
    icon: "fuel",
    tasks: { extension: "Fields for Add", fuel: "Fuel readings" },
    keywords: "odometer petrol custom extensions",
  },
  {
    category: "Data & system",
    title: "Time limits",
    icon: "trash",
    tasks: { retention: "Time limits" },
    keywords: "delete trash keep saved for later queue retention",
  },
  {
    category: "Data & system",
    title: "Backups & export",
    icon: "export",
    tasks: { diagnostics: "Local snapshots", journal: "Export journal" },
    keywords: "download recovery private history",
  },
  {
    category: "Data & system",
    title: "Installation & updates",
    icon: "settings",
    tasks: { system: "Installation and updates" },
    keywords: "version diagnostic server format release checks doctor verify",
  },
];
function group(key: string) {
  return sections.find((s) => Object.hasOwn(s.tasks, key));
}
const first = (section: Group) => Object.keys(section.tasks)[0];
function CurrencyEditor({ close, dirty }: { close: () => void; dirty: boolean }) {
  const accounts = Object.entries(dashboard.meta.accounts).filter(([, a]) => a.kind);
  const [account, setAccount] = useState(accounts[0]?.[0] || "");
  if (!account) return <p>Create an account first.</p>;
  return (
    <>
      <label className="settings-picker">
        Account
        <select
          className="field"
          value={account}
          disabled={dirty}
          onChange={(e) => {
            e.stopPropagation();
            setAccount(e.target.value);
          }}
        >
          {accounts.map(([path, a]) => (
            <option key={path} value={path}>
              {a.label || path}
            </option>
          ))}
        </select>
      </label>
      <AccountCurrency key={account} account={account} onClose={close} />
    </>
  );
}

export default function SettingsPage({
  agent,
  initial,
  origin,
  onClose,
}: {
  agent: AgentStatus;
  initial: string;
  origin: string;
  onClose: () => void;
}) {
  useDocumentScrollLock();
  const [area, setArea] = useState(group(initial) ? initial : "ledger");
  const section = group(area)!;
  const [compact, setCompact] = useState(() => matchMedia("(max-width: 760px)").matches);
  const [drawer, setDrawer] = useState(compact && !initial);
  const [query, setQuery] = useState("");
  const [dirty, setDirty] = useState(false);
  const [pending, setPending] = useState<string | null>(null);
  const [update, setUpdate] = useState(knownUpdateStatus);
  const menu = useRef<HTMLButtonElement>(null),
    heading = useRef<HTMLHeadingElement>(null);
  const showMenu = compact && drawer;
  useEffect(() => {
    const media = matchMedia("(max-width: 760px)");
    const change = () => {
      setCompact(media.matches);
      setDrawer(false);
    };
    media.addEventListener("change", change);
    return () => media.removeEventListener("change", change);
  }, []);
  useEffect(() => {
    void refreshUpdateStatus().then(() => setUpdate(knownUpdateStatus()));
  }, []);
  const matches = sections.filter((s) =>
    query
      .trim()
      .toLowerCase()
      .split(/\s+/)
      .every((q) =>
        [
          s.category,
          s.title,
          s.keywords,
          ...Object.values(s.tasks),
          ...(s.tasks.agents
            ? [
                agent.model,
                agent.reviewer?.model,
                agent.adapter?.display_name,
                agent.reviewer?.adapter?.display_name,
              ]
            : []),
        ]
          .join(" ")
          .toLowerCase()
          .includes(q),
      ),
  );
  function destination(s: Group) {
    const needle = query.trim().toLowerCase();
    return (
      Object.entries(s.tasks).find(([, title]) => title.toLowerCase().includes(needle))?.[0] ??
      first(s)
    );
  }
  function leave(next: string) {
    setPending(null);
    setDirty(false);
    setDrawer(false);
    setQuery("");
    clearSettingsDraft();
    if (!next) {
      onClose();
      return;
    }
    setArea(next);
    requestAnimationFrame(() => {
      heading.current?.focus({ preventScroll: true });
    });
  }
  function choose(next: string) {
    if (next === area) {
      setDrawer(false);
      setQuery("");
      requestAnimationFrame(() => {
        (area === "ledger" ? document.getElementById("settings-name") : heading.current)?.focus();
      });
      return;
    }
    if (dirty) {
      setDrawer(false);
      setPending(next);
      return;
    }
    leave(next);
  }
  function hideMenu() {
    setDrawer(false);
    menu.current?.focus();
  }
  function keepEditing() {
    setPending(null);
    requestAnimationFrame(() => heading.current?.focus({ preventScroll: true }));
  }
  function close() {
    if (pending !== null) {
      keepEditing();
      return;
    }
    if (showMenu) hideMenu();
    else choose("");
  }
  const basic = ["ledger", "retention", "schedule"].includes(area);
  const related =
    area === "agents"
      ? ["schedule", "instructions"]
      : area === "schedule"
        ? ["agents"]
        : area === "account"
          ? ["reader"]
          : area === "system"
            ? ["diagnostics"]
            : [];
  return (
    <Dialog
      fullPage
      title="Settings"
      labelId="settings-title"
      initialFocus={
        showMenu ? ".settings-current" : area === "ledger" ? "#settings-name" : "#setting-heading"
      }
      onClose={close}
    >
      <div className="settings-top" inert={pending !== null}>
        <button
          ref={menu}
          className="button settings-menu"
          aria-expanded={showMenu}
          aria-controls="settings-navigation"
          onClick={() => setDrawer(!drawer)}
        >
          <Icon name="menu" />
          Settings
        </button>
        <button className="settings-return" onClick={() => choose("")}>
          <Icon name="chevron-left" />
          Back to {origin}
        </button>
      </div>
      {pending !== null && (
        <div className="settings-guard" role="alert">
          <strong>Discard unsaved changes to {section.tasks[area]}?</strong>
          <button className="button" autoFocus onClick={keepEditing}>
            Keep editing
          </button>
          <button className="button" onClick={() => leave(pending)}>
            Discard changes
          </button>
        </div>
      )}
      <div className="settings-layout" inert={pending !== null}>
        {showMenu && (
          <button className="settings-scrim" aria-label="Dismiss menu" onClick={hideMenu} />
        )}
        <nav id="settings-navigation" aria-label="Settings sections" hidden={compact && !drawer}>
          <div className="settings-brand">
            <span className="wordmark-badge">A</span> Settings
            {showMenu && (
              <button className="icon-button" aria-label="Close menu" onClick={hideMenu}>
                <Icon name="close" />
              </button>
            )}
          </div>
          <label className="settings-search">
            <Icon name="search" />
            <input
              type="search"
              placeholder="Search settings"
              aria-label="Search settings"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape" && query) {
                  e.preventDefault();
                  setQuery("");
                }
                if (e.key === "Enter" && matches.length === 1) choose(destination(matches[0]));
              }}
            />
          </label>
          {!matches.length && <p role="status">No matching settings.</p>}
          {matches.map((s, i) => (
            <div key={s.title}>
              {s.category !== matches[i - 1]?.category && <h3>{s.category}</h3>}
              <button
                type="button"
                data-section={first(s)}
                className={section === s ? "settings-current" : ""}
                aria-current={section === s ? "page" : undefined}
                onClick={() => choose(destination(s))}
              >
                <Icon name={s.icon} />
                {s.title}
                {s.tasks.agents && (agent.agent_pause || agent.reviewer?.agent_pause) && (
                  <span className="pause-dot" aria-label="Agent paused" />
                )}
              </button>
            </div>
          ))}
        </nav>
        <div className="settings-content" inert={showMenu} key={area}>
          <div className="settings-editor">
            <p className="settings-crumb">
              Settings <Icon name="chevron-right" /> {section.category}
            </p>
            <h1 ref={heading} tabIndex={-1} id="setting-heading">
              {section.title}
            </h1>
            {Object.keys(section.tasks).length > 1 && (
              <div className="settings-tasks">
                {Object.entries(section.tasks).map(([id, title]) => (
                  <button
                    key={id}
                    data-task={id}
                    aria-current={id === area ? "page" : undefined}
                    onClick={() => choose(id)}
                  >
                    {title}
                  </button>
                ))}
              </div>
            )}
            {area === "system" && (
              <>
                <UpdateNotice status={update} />
                <FullCheck />
              </>
            )}
            {basic ? (
              <BasicSettings area={area} onDirty={setDirty} onClose={onClose} agent={agent} />
            ) : area === "currency" ? (
              <div onChange={() => setDirty(true)}>
                <CurrencyEditor close={onClose} dirty={dirty} />
              </div>
            ) : (
              <OwnerSettings area={area} agent={agent} onDirty={setDirty} dirty={dirty} />
            )}
            {related.length > 0 && (
              <div className="settings-related">
                <h3>Related settings</h3>
                {related.map((id) => (
                  <button key={id} onClick={() => choose(id)}>
                    {group(id)!.title}
                    <Icon name="chevron-right" />
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>
    </Dialog>
  );
}
