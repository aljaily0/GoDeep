"use client";
import type { ReactNode } from "react";
import { Button } from "./Button";
import { Dialog } from "./Dialog";

export interface ConfirmDialogProps {
  open: boolean;
  title: string;
  children: ReactNode;
  confirmLabel: string;
  cancelLabel: string;
  onConfirm: () => void;
  onCancel: () => void;
  /** danger = destructive/irreversible (red); primary = a recorded decision. */
  tone?: "danger" | "primary";
  busy?: boolean;
}

/**
 * Confirmation for decisions and destructive actions. Built on Dialog (focus trap, Esc = cancel, focus restored).
 * Cancel comes first in DOM order, so initial focus lands on the SAFE choice, never on the confirm button.
 */
export function ConfirmDialog({ open, title, children, confirmLabel, cancelLabel, onConfirm, onCancel, tone = "primary", busy }: ConfirmDialogProps) {
  return (
    <Dialog open={open} onClose={onCancel} title={title}
      actions={<>
        <Button variant="secondary" onClick={onCancel} disabled={busy}>{cancelLabel}</Button>
        <Button variant={tone === "danger" ? "danger" : "primary"} loading={busy} onClick={onConfirm}>{confirmLabel}</Button>
      </>}>
      {children}
    </Dialog>
  );
}
