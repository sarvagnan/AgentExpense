import { useEffect } from "react";
/** Measure the real bars, including wrapping, browser zoom and safe-area padding. */
export function useLiveFocus(view: string) {
  useEffect(() => {
    const root = document.documentElement;
    let frame = 0;
    const reveal = () => {
      const active = document.activeElement as HTMLElement | null;
      if (!active?.closest(".live-page") || active.closest(".add-savebar,.statement-review-action"))
        return;
      const nav = document.querySelector<HTMLElement>(".phone-live-nav"),
        bar = document.querySelector<HTMLElement>(".add-savebar,.statement-review-action"),
        banner = document.querySelector<HTMLElement>(".ledger-check-banner");
      const bottom = Math.min(
        window.visualViewport?.height || innerHeight,
        ...[nav, bar, banner]
          .filter(
            (e): e is HTMLElement =>
              !!e &&
              getComputedStyle(e).display !== "none" &&
              getComputedStyle(e).position === "fixed",
          )
          .map((e) => e.getBoundingClientRect().top),
      );
      const box = active.getBoundingClientRect();
      if (box.bottom > bottom - 12)
        window.scrollBy({ top: box.bottom - bottom + 12, behavior: "instant" });
      else if (box.top < 12) window.scrollBy({ top: box.top - 12, behavior: "instant" });
    };
    const measure = () => {
      const nav = document.querySelector<HTMLElement>(".phone-live-nav");
      const height =
        nav && getComputedStyle(nav).display !== "none" ? nav.getBoundingClientRect().height : 0;
      root.style.setProperty("--live-nav-height", `${height}px`);
      const bar = document.querySelector<HTMLElement>(".add-savebar,.statement-review-action");
      const saveHeight =
        bar && getComputedStyle(bar).position === "fixed" ? bar.getBoundingClientRect().height : 0;
      root.style.setProperty("--live-save-height", `${saveHeight}px`);
      root.style.setProperty(
        "--live-visible-height",
        `${window.visualViewport?.height || innerHeight}px`,
      );
      root.style.setProperty("--live-visible-top", `${window.visualViewport?.offsetTop || 0}px`);
      // The ledger check's banner is fixed above them: keep focus and the page's end clear of it too.
      const banner = document.querySelector<HTMLElement>(".ledger-check-banner"),
        bannerHeight = banner ? banner.getBoundingClientRect().height + 8 : 0;
      root.style.setProperty("--ledger-banner-height", `${bannerHeight}px`);
      root.style.setProperty("--live-bottom-space", `${height + saveHeight + bannerHeight + 24}px`);
    };
    // Background publication may change measured bars without a new focus.
    // Only an explicit focus or viewport resize should reveal the old caret.
    const resize = new ResizeObserver(measure);
    let bars = new Set<Element>();
    const observeBars = () => {
      const next = new Set(
        document.querySelectorAll(
          '.phone-live-nav,.add-savebar,.statement-review-action,.ledger-check-banner,.data-refresh-notice,[role="dialog"]',
        ),
      );
      if (next.size === bars.size && [...next].every((e) => bars.has(e))) return;
      for (const e of bars) if (!next.has(e)) resize.unobserve(e);
      for (const e of next) if (!bars.has(e)) resize.observe(e);
      bars = next;
      measure();
    };
    const changes = new MutationObserver((records) => {
      observeBars();
      // A stylesheet can restore fixed positioning without resizing the same bar.
      if (records.some((record) => record.target === document.head)) measure();
    });
    changes.observe(document.body, { childList: true, subtree: true });
    changes.observe(document.head, { childList: true });
    observeBars();
    // Pressing a control focuses it. Scrolling before the release would move it from
    // under the pointer, and the press would do nothing.
    let pressed = false,
      held = false;
    const focus = () => {
      if (pressed) {
        held = true;
        return;
      }
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(reveal);
    };
    const press = () => {
      pressed = true;
      held = false;
    };
    const release = () => {
      pressed = false;
      if (held) focus();
      held = false;
    };
    const viewport = () => {
      measure();
      focus();
    };
    measure();
    document.addEventListener("focusin", focus);
    window.addEventListener("pointerdown", press, true);
    window.addEventListener("pointerup", release, true);
    window.addEventListener("pointercancel", release, true);
    window.addEventListener("resize", viewport);
    window.visualViewport?.addEventListener("resize", viewport);
    window.visualViewport?.addEventListener("scroll", measure);
    return () => {
      changes.disconnect();
      resize.disconnect();
      cancelAnimationFrame(frame);
      document.removeEventListener("focusin", focus);
      window.removeEventListener("pointerdown", press, true);
      window.removeEventListener("pointerup", release, true);
      window.removeEventListener("pointercancel", release, true);
      window.removeEventListener("resize", viewport);
      window.visualViewport?.removeEventListener("resize", viewport);
      window.visualViewport?.removeEventListener("scroll", measure);
      root.style.removeProperty("--live-bottom-space");
      root.style.removeProperty("--ledger-banner-height");
    };
  }, [view]);
}
