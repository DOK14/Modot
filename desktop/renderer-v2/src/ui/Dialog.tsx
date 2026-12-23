import { useEffect, useId, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { Button } from "./Button";

export function UiDialog({
  open,
  title,
  ariaLabel,
  size = "md",
  closeDisabled = false,
  onClose,
  footer,
  children,
}: {
  open: boolean;
  title: string;
  ariaLabel?: string;
  size?: "md" | "lg";
  closeDisabled?: boolean;
  onClose: () => void;
  footer?: ReactNode;
  children: ReactNode;
}) {
  const titleId = useId();
  const dialogRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const focusTarget = dialogRef.current?.querySelector<HTMLElement>(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    );
    (focusTarget ?? dialogRef.current)?.focus({ preventScroll: true });
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        if (closeDisabled) {
          e.preventDefault();
          return;
        }
        e.preventDefault();
        onClose();
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      if (opener?.isConnected) opener.focus({ preventScroll: true });
    };
  }, [open, onClose, closeDisabled]);

  if (!open) return null;

  const content = (
    <div
      className="ui-dialog-backdrop"
      onMouseDown={e => {
        if (e.target === e.currentTarget && !closeDisabled) onClose();
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={ariaLabel ?? title}
        aria-labelledby={ariaLabel ? undefined : titleId}
        tabIndex={-1}
        className="ui-dialog"
        data-size={size}
      >
        <header className="ui-dialog-header">
          <h3 id={titleId}>{title}</h3>
          <Button
            variant="icon"
            size="sm"
            icon="close"
            aria-label="关闭"
            disabled={closeDisabled}
            onClick={onClose}
          />
        </header>
        <div className="ui-dialog-body">{children}</div>
        {footer && <footer className="ui-dialog-footer">{footer}</footer>}
      </div>
    </div>
  );

  return typeof document !== "undefined" ? createPortal(content, document.body) : content;
}
