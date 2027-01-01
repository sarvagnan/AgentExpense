import { useLayoutEffect, useRef, useState } from "react";
import { EffectAction } from "../review/effect-action";
import { ErrorText, announce } from "../ui";

/** Retry can take Stop's place, so the item changes only once a double click has passed. */
const afterDoubleClick = () => new Promise((done) => setTimeout(done, 500));

/** Stop, for the item the agent is working on. It answers the press at once; the item itself
 * shows as stopped when the server says the agent has ended. */
export function StopAgent({
  attempt,
  requested = false,
  saving = false,
  effect,
  stop,
  onAction,
}: {
  /** When this work was queued: a late Stop never reaches the work that Retry started. */
  attempt: string;
  /** Stop was pressed already, here or on another page. */
  requested?: boolean;
  /** The agent has answered, and its entry is being saved. */
  saving?: boolean;
  effect?: string;
  stop: (attempt: string) => Promise<{ stop_requested?: boolean }>;
  onAction: () => Promise<void>;
}) {
  const [pressed, setPressed] = useState(""),
    [error, setError] = useState(""),
    button = useRef<HTMLButtonElement>(null),
    stopping = requested || pressed === attempt;
  // The button leaves with the work: keyboard focus goes to the item's title, not to the page.
  useLayoutEffect(() => {
    const node = button.current!;
    return () => {
      if (document.activeElement !== node) return;
      const title = node
        .closest("article, .statement-current")
        ?.querySelector<HTMLElement>("h2, h3");
      requestAnimationFrame(() => {
        if (!title?.isConnected || document.activeElement !== document.body) return;
        title.tabIndex = -1;
        title.focus({ preventScroll: true });
      });
    };
  }, []);
  async function press() {
    if (stopping || saving) return;
    setPressed(attempt);
    setError("");
    try {
      const [item] = await Promise.all([stop(attempt), afterDoubleClick()]);
      if (!item.stop_requested) announce("The agent stopped.");
    } catch (e) {
      setPressed("");
      setError((e as Error).message);
    }
    await onAction();
  }
  return (
    <div className="stop-agent">
      <EffectAction
        ref={button}
        className="button"
        effect={saving ? "Too late to stop. It is being saved." : effect}
        aria-disabled={stopping || saving || undefined}
        onClick={() => void press()}
      >
        {stopping ? "Stopping…" : "Stop"}
      </EffectAction>
      <ErrorText className="live-error">{error}</ErrorText>
    </div>
  );
}
