import { useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useEscape } from "./ui";

/** Keep focus and tooltip updates local so the table children need no render. */
export function EntryTableScroll({
  children,
  setCursor,
}: {
  children: ReactNode;
  setCursor: (id: string) => void;
}) {
  const [tip, setTip] = useState<{ text: string; left: number; top: number } | null>(null);
  const hide = () => setTip(null);
  useEscape(!!tip, hide);
  return (
    <div
      className="table-scroll"
      onFocus={({ target }) => {
        if (!target.dataset.rowId) return;
        setCursor(target.dataset.rowId);
        const text = target.getAttribute("aria-label");
        if (!text || !target.matches("a:focus-visible")) return;
        const box = target.getBoundingClientRect();
        setTip({
          text,
          left: Math.max(8, Math.min(box.left, innerWidth - 488)),
          top: Math.max(8, Math.min(box.bottom + 6, innerHeight - 180)),
        });
      }}
      onBlur={hide}
    >
      {children}
      {tip &&
        createPortal(
          <div
            className="entry-text-tooltip"
            role="tooltip"
            style={{ left: tip.left, top: tip.top }}
          >
            {tip.text}
          </div>,
          document.body,
        )}
    </div>
  );
}
