// 将 Ctrl/Cmd+A 与非可编辑区右键「全选」限定在当前文档/源码/对话容器内，
// 避免误选侧边栏、标题栏、输入框与无关标签页。
import { EditorView as CodeView } from "@codemirror/view";

const SCOPE_SELECTOR = "[data-select-scope]";
const MODAL_SELECTOR = '[role="dialog"], dialog:modal, [aria-modal="true"], .context-popover';

let lastInteractedScope: HTMLElement | null = null;
let lastContextMenuScope: HTMLElement | null = null;

function isTextInput(el: Element | null): el is HTMLInputElement | HTMLTextAreaElement {
  if (!el) return false;
  if (el instanceof HTMLTextAreaElement) return true;
  if (el instanceof HTMLInputElement) {
    const type = (el.type || "text").toLowerCase();
    return !["button", "submit", "reset", "checkbox", "radio", "range", "color", "file", "hidden", "image"].includes(type);
  }
  return false;
}

function isUsableScope(el: Element | null): el is HTMLElement {
  if (!(el instanceof HTMLElement) || !el.isConnected) return false;
  if (el.closest("[inert],[hidden]")) return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
}

function closestScope(node: Node | null): HTMLElement | null {
  if (!node) return null;
  const el = node instanceof Element ? node : node.parentElement;
  if (!el) return null;
  const found = el.closest<HTMLElement>(SCOPE_SELECTOR);
  return isUsableScope(found) ? found : null;
}

function activeModalContainer(target?: Element | null): HTMLElement | null {
  const probe = target || document.activeElement;
  if (!(probe instanceof Element)) return null;
  const modal = probe.closest<HTMLElement>(MODAL_SELECTOR);
  if (modal && modal.isConnected && !modal.closest("[inert],[hidden]")) return modal;
  return null;
}

function selectCodeMirrorInside(container: HTMLElement): boolean {
  const cmRoot = container.classList.contains("cm-editor")
    ? container
    : container.querySelector<HTMLElement>(".cm-editor");
  if (!cmRoot) return false;
  const view = CodeView.findFromDOM(cmRoot);
  if (!view) return false;
  view.dispatch({
    selection: { anchor: 0, head: view.state.doc.length },
    userEvent: "select",
  });
  view.focus();
  return true;
}

function resolveScope(options?: { preferContextMenu?: boolean; target?: Element | null }): HTMLElement | null {
  const preferContext = Boolean(options?.preferContextMenu);
  if (preferContext && isUsableScope(lastContextMenuScope)) {
    return lastContextMenuScope;
  }

  // 若当前焦点/事件处于打开的弹窗或气泡内，禁止回落到背后的会话正文或侧栏标签页。
  const modal = activeModalContainer(options?.target);
  if (modal) {
    const fromTarget = closestScope(options?.target ?? null);
    if (fromTarget && modal.contains(fromTarget)) return fromTarget;
    const fromActive = closestScope(document.activeElement);
    if (fromActive && modal.contains(fromActive)) return fromActive;
    const inner = modal.querySelector<HTMLElement>(SCOPE_SELECTOR);
    return isUsableScope(inner) ? inner : null;
  }

  const active = document.activeElement;
  const fromActive = closestScope(active);
  if (fromActive) return fromActive;

  const sel = window.getSelection();
  if (sel && sel.anchorNode) {
    const fromSelection = closestScope(sel.anchorNode);
    if (fromSelection) return fromSelection;
  }

  if (isUsableScope(lastInteractedScope)) return lastInteractedScope;

  // 遍历所有可见右侧标签页容器（多个标签页可同时挂载并用 hidden 切换），取第一个可见作用域。
  for (const candidate of document.querySelectorAll<HTMLElement>(`.side-tab-body:not([hidden]) ${SCOPE_SELECTOR}`)) {
    if (isUsableScope(candidate)) return candidate;
  }

  return null;
}

export function performScopedSelectAll(options?: { preferContextMenu?: boolean; target?: Element | null }): boolean {
  const preferContext = Boolean(options?.preferContextMenu);
  if (!preferContext) {
    const active = document.activeElement;
    if (isTextInput(active)) {
      active.select();
      return true;
    }

    // 若焦点已在 CodeMirror 内，直接选全文档（含虚拟滚动未渲染行）。
    if (active instanceof HTMLElement) {
      const cm = active.closest<HTMLElement>(".cm-editor");
      if (cm && selectCodeMirrorInside(cm)) return true;
      if (active.isContentEditable) return false;
    }
  }

  const scope = resolveScope(options);
  if (!scope) return false;

  if (scope.dataset.selectScope === "editor" && selectCodeMirrorInside(scope)) {
    return true;
  }

  const sel = window.getSelection();
  if (!sel) return false;
  const range = document.createRange();
  range.selectNodeContents(scope);
  sel.removeAllRanges();
  sel.addRange(range);
  return true;
}

export function installScopedSelectAll(): () => void {
  const extractScope = (target: Node | null): HTMLElement | null => {
    const scope = closestScope(target);
    if (scope) return scope;
    if (target instanceof Element) {
      const sideHost = target.closest(".side-tab-body, .linked-file-review");
      if (sideHost) {
        const inner = sideHost.querySelector<HTMLElement>(SCOPE_SELECTOR);
        if (isUsableScope(inner)) return inner;
      }
    }
    return null;
  };

  const rememberPointer = (event: Event) => {
    const scope = extractScope(event.target as Node | null);
    if (scope) lastInteractedScope = scope;
  };

  const rememberContextMenu = (event: Event) => {
    const scope = extractScope(event.target as Node | null);
    lastContextMenuScope = scope;
    if (scope) lastInteractedScope = scope;
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return;
    if (event.key.toLowerCase() !== "a") return;

    const target = event.target instanceof Element ? event.target : document.activeElement;
    if (isTextInput(target)) return;
    if (target instanceof HTMLElement && target.isContentEditable && !target.closest(".cm-editor")) return;

    if (performScopedSelectAll({ target })) {
      event.preventDefault();
      event.stopPropagation();
    }
  };

  document.addEventListener("pointerdown", rememberPointer, true);
  document.addEventListener("contextmenu", rememberContextMenu, true);
  document.addEventListener("keydown", onKeyDown, true);

  return () => {
    document.removeEventListener("pointerdown", rememberPointer, true);
    document.removeEventListener("contextmenu", rememberContextMenu, true);
    document.removeEventListener("keydown", onKeyDown, true);
  };
}
