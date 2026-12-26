import { useLayoutEffect, useRef, type ReactNode, type RefObject } from "react";
import { ownBack } from "../utils/history";
import { createPortal } from "react-dom";

interface Props {
  label: string;
  children: ReactNode;
  onDismiss: () => void;
  busy?: boolean;
  variant?: "drawer" | "modal" | "search";
  closeOnBackdrop?: boolean;
}

// Shares focus containment across portalled forms and charts enlarged in place.
export function useModalFocus(
  panel: RefObject<HTMLElement>,
  active: boolean,
  onDismiss: () => void,
  busy = false,
) {
  const dismissal = useRef({ busy, onDismiss });
  useLayoutEffect(() => {
    dismissal.current = { busy, onDismiss };
  });

  useLayoutEffect(() => {
    const node = panel.current;
    if (!active || !node) return;
    const trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const hidden = new Map<HTMLElement, string | null>();
    for (let item = node; item.parentElement && item !== document.body; item = item.parentElement) {
      for (const sibling of Array.from(item.parentElement.children)) {
        if (sibling !== item && sibling instanceof HTMLElement && !sibling.inert) {
          sibling.inert = true;
          hidden.set(sibling, sibling.getAttribute("aria-hidden"));
        }
      }
    }
    const releaseBack = ownBack(
      () => dismissal.current.onDismiss(),
      () => dismissal.current.busy,
    );
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const initial = node.querySelector<HTMLElement>("[data-dialog-focus]") ?? node;
    initial.focus({ preventScroll: true });
    for (const item of hidden.keys()) item.setAttribute("aria-hidden", "true");

    const handleKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || node.closest("[inert]")) return;
      if (event.key === "Escape") {
        event.preventDefault();
        if (!dismissal.current.busy) dismissal.current.onDismiss();
        return;
      }
      if (event.key !== "Tab" || event.ctrlKey || event.metaKey) return;
      // WebKit may skip buttons by default, so checking only the first and last
      // controls can let Tab leave the panel midway through an order.
      event.preventDefault();
      const targets = Array.from(
        node.querySelectorAll<HTMLElement>(
          'button:enabled, input:enabled, select:enabled, textarea:enabled, a[href], summary, [tabindex="0"]',
        ),
      ).filter(
        (el) =>
          el.tabIndex >= 0 &&
          !el.matches(":disabled") &&
          !el.closest("[inert]") &&
          el.getClientRects().length &&
          getComputedStyle(el).visibility === "visible",
      );
      if (event.shiftKey) targets.reverse();
      const current = document.activeElement;
      const direction = event.shiftKey ? Node.DOCUMENT_POSITION_PRECEDING : Node.DOCUMENT_POSITION_FOLLOWING;
      // A newly rendered preview starts at a reading position with tabIndex -1.
      const next =
        current && node.contains(current)
          ? targets.find((target) => current.compareDocumentPosition(target) & direction)
          : undefined;
      (next ?? targets[0] ?? node).focus();
    };
    document.addEventListener("keydown", handleKey);
    return () => {
      releaseBack();
      document.removeEventListener("keydown", handleKey);
      document.body.style.overflow = overflow;
      for (const [item, previous] of hidden) {
        if (previous === null) item.removeAttribute("aria-hidden");
        else item.setAttribute("aria-hidden", previous);
        item.inert = false;
      }
      if (trigger?.isConnected) trigger.focus({ preventScroll: true });
    };
  }, [active, panel]);
}

export function Dialog({
  label,
  children,
  onDismiss,
  busy = false,
  variant = "modal",
  closeOnBackdrop = true,
}: Props) {
  const panel = useRef<HTMLDivElement>(null);
  const startedOutside = useRef(false);
  useModalFocus(panel, true, onDismiss, busy);
  return createPortal(
    <div
      className={"drawer-overlay dialog-" + variant}
      onPointerDown={(e) => {
        startedOutside.current = e.target === e.currentTarget;
      }}
      onClick={(e) => {
        if (closeOnBackdrop && !busy && startedOutside.current && e.target === e.currentTarget) onDismiss();
        startedOutside.current = false;
      }}
    >
      <div
        ref={panel}
        role="dialog"
        aria-label={label}
        aria-modal="true"
        aria-busy={busy}
        className={variant === "drawer" ? "drawer-panel" : "card modal-window"}
        tabIndex={-1}
      >
        {children}
      </div>
    </div>,
    document.body,
  );
}
