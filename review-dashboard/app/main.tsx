import { editOverviewOnLoad, watchEditRestores } from "../scripts/edit-navigation.mjs";
import { sidebarSearch } from "../scripts/sidebar-navigation.mjs";
import { PendingActions } from "./live/pending-actions";
import {
  Component,
  lazy,
  StrictMode,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { createRoot } from "react-dom/client";
import type { View } from "./dashboard";
import { announce, sessionRead, sessionWrite, useAppearance } from "./ui";
import { dashboard, loadData } from "./data";
import { needsFirstRun } from "./first-run-state";
import "./globals.css";

const Dashboard = lazy(() => import("./dashboard"));
const FirstRun = lazy(() => import("./first-run"));

const basePath = import.meta.env.BASE_URL.replace(/\/$/, "");
const routes: Record<string, View> = {
  [basePath || "/"]: "explorer",
  [`${basePath}/explorer`]: "explorer",
  [`${basePath}/atlas`]: "atlas",
  [`${basePath}/journal`]: "journal",
  [`${basePath}/forecast`]: "forecast",
  [`${basePath}/review`]: "review",
  [`${basePath}/account-summary`]: "accounts",
  [`${basePath}/add`]: "add",
  [`${basePath}/queue`]: "queue",
  [`${basePath}/drafts`]: "queue",
  [`${basePath}/trash`]: "trash",
  [`${basePath}/statements`]: "add",
};

function routeFor(pathname: string): View {
  const path = pathname.replace(/\/$/, "") || "/";
  return routes[path] || "explorer";
}

const initialAttempt = new AbortController();
let initialRetried = false;
let reportInitialRetry = () => {
  initialRetried = true;
};
let initialRead: Promise<void> | undefined = loadData({
  signal: initialAttempt.signal,
  onRetry: () => reportInitialRetry(),
});
// The app takes over both outcomes when it mounts.
void initialRead.catch(() => {});

function App() {
  // Loading and recovery use the same remembered appearance as the dashboard.
  useAppearance();
  // A reload keeps the form's recovery but returns to the Queue overview.
  useState(() => {
    if (
      editOverviewOnLoad(
        location.search,
        history.state,
        (performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined)
          ?.type,
      )
    )
      window.history.replaceState({}, "", `${basePath}/queue/`);
    return null;
  });
  useEffect(() => watchEditRestores(window, location, history, `${basePath}/queue/`), []);
  if (window.location.pathname.replace(/\/$/, "") === `${basePath}/statements`)
    window.history.replaceState({}, "", `${basePath}/add/`);
  if (window.location.pathname.replace(/\/$/, "") === `${basePath}/drafts`)
    window.history.replaceState({}, "", `${basePath}/queue/${window.location.search}`);
  const [view, setView] = useState(() => routeFor(window.location.pathname));
  const [load, setLoad] = useState<
    | { state: "loading"; retrying?: boolean }
    | { state: "ready" }
    | { state: "failed"; message: string }
  >({ state: "loading" });
  // A ledger with no accounts opens the first-run screens instead of the dashboard.
  const [setup, setSetup] = useState(false);
  const focusAfterSetup = useRef(false);
  const finishSetup = useCallback(() => {
    focusAfterSetup.current = true;
    setSetup(false);
    window.history.pushState({}, "", `${basePath}/add/`);
    setView("add");
  }, []);
  // Add has rendered once this runs; reset scroll only after Import unmounts,
  // then its heading takes focus from the removed Finish button.
  useEffect(() => {
    if (setup || !focusAfterSetup.current) return;
    window.scrollTo({ top: 0, behavior: "instant" });
    const frame = requestAnimationFrame(() => {
      focusAfterSetup.current = false;
      document.querySelector<HTMLElement>(".content h1")?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [setup]);
  const attempt = useRef<AbortController>(null);
  const previousView = useRef(view);
  const focusAfterLoad = useRef<"retry" | "heading" | undefined>(undefined);
  useEffect(() => {
    if (load.state !== "ready" || !focusAfterLoad.current) return;
    const frame = requestAnimationFrame(() => {
      const retried = focusAfterLoad.current === "retry";
      focusAfterLoad.current = undefined;
      if (document.activeElement === document.body)
        document.querySelector<HTMLElement>(".content h1")?.focus({ preventScroll: true });
      if (retried) announce("Ledger loaded.");
    });
    return () => cancelAnimationFrame(frame);
  }, [load.state]);
  useLayoutEffect(() => {
    if (previousView.current === view) return;
    previousView.current = view;
    // Query changes keep focus; a newly opened modal manages its own focus.
    const focus = () => {
      if (!document.querySelector('[aria-modal="true"]'))
        document.querySelector<HTMLElement>(".content h1")?.focus({ preventScroll: true });
    };
    if (load.state === "loading") return focus();
    const frame = requestAnimationFrame(focus);
    return () => cancelAnimationFrame(frame);
  }, [view, load.state]);

  const retry = useCallback((explicit = false) => {
    focusAfterLoad.current = explicit ? "retry" : undefined;
    attempt.current?.abort();
    const pending = initialRead;
    initialRead = undefined;
    const current = (attempt.current = pending ? initialAttempt : new AbortController());
    const onRetry = () => setLoad({ state: "loading", retrying: true });
    if (explicit) setLoad({ state: "loading" });
    if (pending) {
      reportInitialRetry = onRetry;
      if (initialRetried) onRetry();
    }
    (pending ?? loadData({ signal: current.signal, onRetry })).then(
      () => {
        if (!current.signal.aborted) {
          if (document.activeElement?.matches(".loading-state h1"))
            focusAfterLoad.current ??= "heading";
          setSetup(needsFirstRun());
          setLoad({ state: "ready" });
        }
      },
      (error: unknown) => {
        if (!current.signal.aborted)
          setLoad({
            state: "failed",
            message: error instanceof Error ? error.message : String(error),
          });
      },
    );
  }, []);
  useEffect(() => {
    retry();
    return () => attempt.current?.abort();
  }, [retry]);

  useEffect(() => {
    const remember = () =>
      sessionWrite(`ledger-view:${routeFor(window.location.pathname)}`, window.location.search);
    const handleHistory = () => {
      remember();
      setView(routeFor(window.location.pathname));
      if (dashboard) setSetup((active) => needsFirstRun(active));
    };
    remember();
    const handleNavigation = (event: MouseEvent) => {
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey
      )
        return;
      const target = event.target instanceof Element ? event.target.closest("a[href]") : null;
      if (
        !(target instanceof HTMLAnchorElement) ||
        target.target === "_blank" ||
        target.hasAttribute("download")
      )
        return;

      const url = new URL(target.href, window.location.href);
      if (url.pathname.replace(/\/$/, "") === `${basePath}/drafts`)
        url.pathname = `${basePath}/queue/`;
      const path = url.pathname.replace(/\/$/, "") || "/";
      if (url.origin !== window.location.origin || !routes[path]) return;

      event.preventDefault();
      remember();
      if (target.closest(".sidebar, .phone-live-nav, #phone-more-views")) {
        url.search = sidebarSearch(routes[path], url.search, sessionRead);
      }
      if (
        `${url.pathname}${url.search}${url.hash}` !==
        `${window.location.pathname}${window.location.search}${window.location.hash}`
      ) {
        window.history.pushState({}, "", `${url.pathname}${url.search}${url.hash}`);
        window.dispatchEvent(new Event("ledger-navigate"));
      }
      setView(routes[path]);
      if (dashboard && needsFirstRun()) setSetup(true);
      window.scrollTo({ top: 0, behavior: "instant" });
    };

    window.addEventListener("popstate", handleHistory);
    window.addEventListener("ledger-query-change", remember);
    document.addEventListener("click", handleNavigation);
    return () => {
      window.removeEventListener("popstate", handleHistory);
      window.removeEventListener("ledger-query-change", remember);
      document.removeEventListener("click", handleNavigation);
    };
  }, []);

  if (load.state !== "failed")
    return (
      <>
        {load.state === "ready" && <PendingActions />}
        {setup ? (
          <Suspense fallback={<LoadScreen />}>
            <FirstRun onDone={finishSetup} />
          </Suspense>
        ) : (
          <Suspense fallback={<LoadScreen />}>
            <Dashboard
              view={view}
              loading={
                load.state === "loading"
                  ? load.retrying
                    ? "Ledger data took too long to load. Trying again…"
                    : "Loading ledger data…"
                  : undefined
              }
            />
          </Suspense>
        )}
      </>
    );
  return <LoadScreen message={load.message} retry={() => retry(true)} />;
}

function LoadScreen({ message, retry }: { message?: string; retry?: () => void }) {
  return (
    <main className="loading-state" aria-busy={!retry}>
      <div role="status" className={retry ? "load-failure" : undefined}>
        <span className="wordmark-badge" aria-hidden="true">
          A
        </span>
        {!retry && <p>Loading ledger data…</p>}
        {retry && (
          <>
            <h1>Ledger unavailable</h1>
            <p>We couldn’t fetch your ledger data. Check your connection and try again.</p>
            <button type="button" className="button primary" onClick={retry}>
              Retry
            </button>
            <details>
              <summary>Details</summary>
              <p>{message}</p>
              <p>
                If the data files are missing, restart the server or run{" "}
                <code>make dashboard-data</code> from the AgentExpense directory.
              </p>
            </details>
          </>
        )}
      </div>
    </main>
  );
}

class AssetBoundary extends Component<
  { children: ReactNode },
  { error: string | null; retrying: boolean }
> {
  state = { error: null as string | null, retrying: false };
  static getDerivedStateFromError(error: unknown) {
    return { error: error instanceof Error ? error.message : String(error), retrying: false };
  }
  retry = () => {
    if (this.state.retrying) return;
    this.setState({ retrying: true });
    // WebKit can retain failed module or stylesheet loads across a reload.
    const assets = document.querySelectorAll<HTMLLinkElement>("link[as=script], link[as=style]");
    const options = { cache: "reload", signal: AbortSignal.timeout(12_000) } as const;
    void Promise.allSettled(
      [...assets].map(({ href }) =>
        fetch(href, options).then((response) => response.arrayBuffer()),
      ),
    ).finally(() => location.reload());
  };
  render() {
    if (this.state.retrying) return <LoadScreen />;
    if (this.state.error !== null)
      return <LoadScreen message={this.state.error} retry={this.retry} />;
    return this.props.children;
  }
}

const root = createRoot(document.getElementById("root")!);
root.render(
  <StrictMode>
    <AssetBoundary>
      <App />
    </AssetBoundary>
  </StrictMode>,
);
