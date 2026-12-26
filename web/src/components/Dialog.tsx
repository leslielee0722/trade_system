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
      if (event.defaultPrevented || event.isComposing) return;
      if (event.key === "Escape") {
        event.preventDefault();
        if (!dismissal.current.busy) dismissal.current.onDismiss();
        return;
      }
      if (event.key !== "Tab") return;
      const targets = Array.from(
        node.querySelectorAll<HTMLElement>(
          'button:enabled, input:enabled, select:enabled, textarea:enabled, a[href], summary, [tabindex="0"]',
        ),
      ).filter((el) => el.tabIndex >= 0 && el.getClientRects().length && !el.closest("[inert]"));
      const index = targets.findIndex((el) => el === document.activeElement);
      if (index < 0 || (event.shiftKey ? index === 0 : index === targets.length - 1)) {
        event.preventDefault();
        (targets[event.shiftKey ? targets.length - 1 : 0] ?? node).focus();
      }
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
