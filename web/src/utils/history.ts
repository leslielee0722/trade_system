// Browser history only contains a page and a numeric index. This view state is volatile.
export interface PagePosition {
  y: number;
  focus?: string;
  expanded: string[];
}

const keyOf = (element: Element) =>
  element.id || element.getAttribute("aria-label") || element.textContent?.trim().slice(0, 120) || "";

export function rememberPosition(): PagePosition {
  const main = document.querySelector("main");
  const active = document.activeElement;
  return {
    y: window.scrollY,
    focus: active && main?.contains(active) ? keyOf(active) : undefined,
    expanded: Array.from(main?.querySelectorAll("details[open] > summary") ?? [], keyOf),
  };
}

export function restorePosition(saved?: PagePosition) {
  let stopped = false;
  let frame = 0;
  const until = performance.now() + 2400;
  const stop = () => {
    stopped = true;
    cancelAnimationFrame(frame);
    for (const event of ["pointerdown", "keydown", "wheel", "touchstart"])
      window.removeEventListener(event, stop, true);
  };
  const align = () => {
    if (stopped) return;
    const main = document.querySelector("main");
    const wait = performance.now() < until;
    if (wait && (!main || main.querySelector(".loading-panel"))) {
      frame = requestAnimationFrame(align);
      return;
    }
    if (main && saved?.expanded.length) {
      for (const item of main.querySelectorAll("details:not([open]) > summary")) {
        if (saved.expanded.includes(keyOf(item))) (item.parentElement as HTMLDetailsElement).open = true;
      }
    }
    const button =
      saved?.focus && main
        ? Array.from(
            main.querySelectorAll<HTMLElement>(
              'button,summary,[href],input:not([type="password"]),select,[tabindex="0"]',
            ),
          ).find((el) => keyOf(el) === saved.focus && el.getClientRects().length)
        : null;
    const y = saved?.y ?? 0;
    window.scrollTo({ top: y, behavior: "instant" });
    if (wait && (window.scrollY < y - 1 || (saved?.focus && !button))) {
      frame = requestAnimationFrame(align);
      return;
    }
    // A freshly mounted form or a specific target row can already own focus.
    if (
      !document.querySelector('[aria-modal="true"]') &&
      (!main?.contains(document.activeElement) || document.activeElement === document.getElementById("page-title"))
    ) {
      (button || document.getElementById("page-title"))?.focus({ preventScroll: true });
    }
    stop();
  };
  for (const event of ["pointerdown", "keydown", "wheel", "touchstart"])
    window.addEventListener(event, stop, true);
  frame = requestAnimationFrame(align);
  return stop;
}

// An in-app sheet owns Back for exactly as long as it is visible. Never restore
// an order or a live ticket from Forward, even after a page reload.
let currentSheet: symbol | undefined;
export function ownBack(dismiss: () => void, locked: () => boolean) {
  const id = Symbol();
  currentSheet = id;
  const arm = () => {
    try {
      if (!window.history.state?.terminalSheet) {
        window.history.pushState({ ...window.history.state, terminalSheet: true }, "", window.location.href);
      }
    } catch {
      /* Embedded browsers can disable history writes. */
    }
  };
  arm();
  const onBack = (event: PopStateEvent) => {
    if (currentSheet !== id || event.state?.terminalSheet) return;
    event.stopImmediatePropagation();
    if (locked()) arm();
    else dismiss();
  };
  window.addEventListener("popstate", onBack, true);
  return () => {
    window.removeEventListener("popstate", onBack, true);
    if (currentSheet !== id) return;
    currentSheet = undefined;
    queueMicrotask(() => {
      if (!currentSheet && window.history.state?.terminalSheet) window.history.back();
    });
  };
}
