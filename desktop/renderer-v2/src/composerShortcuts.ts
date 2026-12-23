// 对话输入框快捷键处理：Enter 发送，Shift+Enter 原生换行，Alt+Enter（macOS Option+Enter）在光标处插入换行。
import type { KeyboardEvent } from "react";

export type ComposerEnterAction = "ignored" | "native-newline" | "newline" | "send";

export function insertNewlineAtSelection(
  value: string,
  selectionStart?: number | null,
  selectionEnd?: number | null,
): { value: string; caret: number } {
  const start = typeof selectionStart === "number" ? Math.max(0, Math.min(selectionStart, value.length)) : value.length;
  const end = typeof selectionEnd === "number" ? Math.max(start, Math.min(selectionEnd, value.length)) : start;
  return {
    value: value.slice(0, start) + "\n" + value.slice(end),
    caret: start + 1,
  };
}

export function handleComposerEnterKey(
  event: KeyboardEvent<HTMLTextAreaElement>,
  options: {
    value: string;
    composing?: boolean;
    onChange: (next: string) => void;
    onSend: () => void;
  },
): ComposerEnterAction {
  if (event.nativeEvent.isComposing || options.composing || event.keyCode === 229) {
    return "ignored";
  }
  if (event.key !== "Enter") {
    return "ignored";
  }
  if (event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey) {
    return "native-newline";
  }
  if (event.altKey && !event.ctrlKey && !event.metaKey) {
    event.preventDefault();
    const target = event.currentTarget;
    const current = typeof target?.value === "string" ? target.value : options.value;
    const next = insertNewlineAtSelection(current, target?.selectionStart, target?.selectionEnd);
    options.onChange(next.value);
    const restoreCaret = () => {
      if (typeof target?.setSelectionRange === "function") {
        target.setSelectionRange(next.caret, next.caret);
      }
    };
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(restoreCaret);
    } else {
      restoreCaret();
    }
    return "newline";
  }
  event.preventDefault();
  options.onSend();
  return "send";
}
