// 组合会话侧栏、正文、输入栏和右侧区域，保留工作间借用的挂载位置。
// 主要引用方是 AgentHome.tsx。
import {useLayoutEffect, useRef, useState, type CSSProperties, type HTMLAttributes, type ReactNode, type RefObject} from "react";
import {createPortal} from "react-dom";
import {loadJSON, saveJSON} from "./client";
import type {ConversationDock} from "./ConversationDock";
import {wrapDialogTab} from "./useDialogFocus";
import {useUiLanguage} from "./UiLanguage";

type ConversationSlots = Record<"bar" | "sidebar" | "caption" | "feed" | "composer", ReactNode>;
type MovingSlots = Record<"sidebar" | "feed" | "composer", HTMLDivElement>;
type ResizeDimension = "width" | "rightWidth" | "height";
type Drag = {id: number; start: number; size: number};

const MIN_SIDEBAR_WIDTH = 180;
const MAX_SIDEBAR_WIDTH = 520;
const MIN_RIGHT_WIDTH = 300;
const MAX_RIGHT_WIDTH = 960;
const SIDEBAR_WIDTH_KEY = "legacy-left-width-v2";
const RIGHT_WIDTH_KEY = "legacy-right-width-v1";
const COMPOSER_HEIGHT_KEY = "legacy-composer-height";

function savedSize(key: string, low: number, high: number, fallback: number) {
  try {
    const value = Number(localStorage.getItem(key));
    return value >= low && value <= high ? value : fallback;
  } catch {
    return fallback;
  }
}

function initialSidebarWidth() {
  const legacyWidth = loadJSON("legacy-left-width",
    savedSize("harness.leftw", MIN_SIDEBAR_WIDTH, MAX_SIDEBAR_WIDTH, MIN_SIDEBAR_WIDTH));
  // 旧版首次挂载时会保存默认宽度，即使用户没有拖过侧栏。
  const migrated = legacyWidth === 252 ? MIN_SIDEBAR_WIDTH : legacyWidth;
  return loadJSON(SIDEBAR_WIDTH_KEY, migrated);
}

function clampSidebar(width: number) {
  return Math.max(MIN_SIDEBAR_WIDTH, Math.min(MAX_SIDEBAR_WIDTH, width));
}

function clampRightWidth(width: number) {
  const viewportCap = typeof window !== "undefined" ? Math.max(MIN_RIGHT_WIDTH, Math.floor(window.innerWidth * 0.72)) : MAX_RIGHT_WIDTH;
  return Math.max(MIN_RIGHT_WIDTH, Math.min(MAX_RIGHT_WIDTH, viewportCap, Math.round(width)));
}

function initialRightWidth(): number | null {
  const value = loadJSON<unknown>(RIGHT_WIDTH_KEY, null);
  return typeof value === "number" && Number.isFinite(value) && value >= MIN_RIGHT_WIDTH && value <= MAX_RIGHT_WIDTH
    ? value
    : null;
}

function clampComposer(height: number) {
  return Math.max(54, Math.min(520, height));
}

export function useNarrowConversationSidebar() {
  const query = "(max-width: 780px)";
  const [narrow, setNarrow] = useState(() => matchMedia(query).matches);
  useLayoutEffect(() => {
    const media = matchMedia(query);
    const update = () => setNarrow(media.matches);
    update();
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  return narrow;
}

export function ConversationLayout({
  slots, feedRef, conversationDock, onFeedMoved, children, theme, fontSize, reviewOpen, review,
  history, sidebarOpen, sidebarDrawerOpen, onHideSidebar, chatSetup, compact = false, dockedPanelOpen = false,
}: {
  slots: ConversationSlots;
  feedRef: RefObject<HTMLElement | null>;
  conversationDock: ConversationDock | null;
  onFeedMoved: () => void;
  children?: ReactNode;
  theme: string;
  fontSize: number;
  reviewOpen: boolean;
  review?: ReactNode;
  compact?: boolean;
  dockedPanelOpen?: boolean;
  history?: ReactNode;
  sidebarOpen: boolean;
  sidebarDrawerOpen: boolean;
  onHideSidebar: () => void;
  chatSetup: boolean;
}) {
  const {t} = useUiLanguage();
  const host = useRef<HTMLDivElement>(null);
  const sidebarDock = useRef<HTMLDivElement>(null);
  const reading = useRef<HTMLDivElement>(null);
  const dialogue = useRef<HTMLDivElement>(null);
  const reviewSlot = useRef<HTMLDivElement>(null);
  const drawerRef = useRef<HTMLDialogElement>(null);
  const drawerComposing = useRef(false);
  const drag = useRef<Partial<Record<ResizeDimension, Drag>>>({});
  const [mounted, setMounted] = useState<MovingSlots>();
  const [resizing, setResizing] = useState(false);
  const [left, setLeft] = useState(initialSidebarWidth);
  const [rightWidth, setRightWidth] = useState<number | null>(initialRightWidth);
  const [height, setHeight] = useState(() => loadJSON(COMPOSER_HEIGHT_KEY, savedSize("harness.inputh", 56, 520, 86)));

  // 只有会移动的三个容器需要独立挂载。保留它们可复用输入、焦点和滚动节点。
  useLayoutEffect(() => {
    const sidebar = document.createElement("div");
    sidebar.id = "conversation-sidebar";
    sidebar.className = "conversation-sidebar-content agent-sidebar";
    sidebarDock.current!.append(sidebar);

    const feed = document.createElement("div");
    feed.id = "feed";
    feed.className = "feed agent-messages";
    feed.setAttribute("role", "region");
    feed.tabIndex = 0;
    reading.current!.append(feed);
    feedRef.current = feed;

    const composer = document.createElement("div");
    composer.className = "composer legacy-composer";
    dialogue.current!.append(composer);

    setMounted({sidebar, feed, composer});
    return () => {
      feedRef.current = null;
      sidebar.remove();
      feed.remove();
      composer.remove();
    };
  }, [feedRef]);

  const dockFeed = conversationDock?.feed, dockComposer = conversationDock?.composer;
  // 工作间借用同一批容器，归还后通知对话滚动逻辑还原阅读位置。
  useLayoutEffect(() => {
    if (!mounted || !dockFeed || !dockComposer) return;
    const restore = (["feed", "composer"] as const).map(key => {
      const node = mounted[key], home = document.createComment("main conversation " + key);
      node.before(home);
      (key === "feed" ? dockFeed : dockComposer).append(node);
      return () => {
        if (node.parentNode) home.replaceWith(node);
        else home.remove();
      };
    });
    onFeedMoved();
    return () => {
      restore.forEach(moveHome => moveHome());
      onFeedMoved();
    };
  }, [mounted, dockFeed, dockComposer, onFeedMoved]);

  useLayoutEffect(() => {
    saveJSON(SIDEBAR_WIDTH_KEY, left);
    saveJSON(RIGHT_WIDTH_KEY, rightWidth);
    saveJSON(COMPOSER_HEIGHT_KEY, height);
  }, [left, rightWidth, height]);
  useLayoutEffect(() => {
    mounted?.feed.setAttribute("aria-label", t(chatSetup ? "新聊天" : "对话记录"));
  }, [mounted, chatSetup, t]);

  useLayoutEffect(() => {
    const drawer = drawerRef.current;
    const dock = sidebarDock.current;
    const panel = mounted?.sidebar;
    if (!drawer || !dock || !panel) return;
    const focused = document.activeElement;
    const previousControl = focused instanceof HTMLElement && panel.contains(focused) ? focused : null;
    const nav = panel.querySelector("nav");
    const scrollTop = nav?.scrollTop;
    if (sidebarDrawerOpen) {
      if (drawer.open) return;
      drawerComposing.current = false;
      drawer.append(panel);
      drawer.showModal();
      if (nav && scrollTop !== undefined) nav.scrollTop = scrollTop;
      const current = panel.querySelector<HTMLButtonElement>('button[aria-current="page"]:not(:disabled)');
      const target = previousControl ?? (current?.getClientRects().length ? current : panel.querySelector<HTMLButtonElement>(".sidebar-drawer-close"));
      target?.focus();
    } else if (drawer.open) {
      drawer.close();
      dock.append(panel);
      drawerComposing.current = false;
      if (!sidebarOpen) {
        host.current?.closest(".application-shell")?.querySelector<HTMLButtonElement>(".conversation-sidebar-toggle")?.focus({preventScroll: true});
      } else if (previousControl?.getClientRects().length && !panel.closest("[inert]")) {
        if (nav && scrollTop !== undefined) nav.scrollTop = scrollTop;
        previousControl.focus({preventScroll: true});
      }
    }
  }, [mounted, sidebarDrawerOpen, sidebarOpen]);

  function measureRightWidth() {
    const child = reviewSlot.current?.firstElementChild as HTMLElement | null;
    const measured = child?.getBoundingClientRect().width;
    return measured && Number.isFinite(measured) ? measured : (rightWidth ?? 480);
  }

  function resizeEvents(dimension: ResizeDimension): HTMLAttributes<HTMLDivElement> {
    const sidebar = dimension === "width";
    const right = dimension === "rightWidth";
    const reset = () => {
      if (sidebar) setLeft(MIN_SIDEBAR_WIDTH);
      else if (right) setRightWidth(null);
      else setHeight(86);
    };
    const stopDrag: NonNullable<HTMLAttributes<HTMLDivElement>["onPointerUp"]> = event => {
      if (drag.current[dimension]?.id !== event.pointerId) return;
      delete drag.current[dimension];
      event.currentTarget.classList.remove("dragging");
      if (Object.keys(drag.current).length === 0) setResizing(false);
    };
    return {
      onPointerDown: event => {
        if (event.button !== 0) return;
        const input = mounted?.composer.querySelector("#agent-composer");
        const size = sidebar
          ? sidebarDock.current?.getBoundingClientRect().width
          : right
            ? measureRightWidth()
            : input ? parseFloat(getComputedStyle(input).minHeight) : undefined;
        if (size === undefined || !Number.isFinite(size)) return;
        event.preventDefault();
        event.currentTarget.setPointerCapture(event.pointerId);
        event.currentTarget.classList.add("dragging");
        drag.current[dimension] = {id: event.pointerId, start: sidebar || right ? event.clientX : event.clientY, size};
        setResizing(true);
      },
      onPointerMove: event => {
        const current = drag.current[dimension];
        if (!current || current.id !== event.pointerId) return;
        if (sidebar) setLeft(clampSidebar(current.size + event.clientX - current.start));
        else if (right) setRightWidth(clampRightWidth(current.size + current.start - event.clientX));
        else setHeight(clampComposer(current.size + current.start - event.clientY));
      },
      onPointerUp: stopDrag,
      onPointerCancel: stopDrag,
      onLostPointerCapture: stopDrag,
      onDoubleClick: reset,
      onKeyDown: event => {
        if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home"].includes(event.key)) return;
        event.preventDefault();
        if (event.key === "Home") reset();
        else if (sidebar) setLeft(value => clampSidebar(value + (event.key === "ArrowRight" ? 12 : -12)));
        else if (right) setRightWidth(value => clampRightWidth((value ?? measureRightWidth()) + (event.key === "ArrowLeft" ? 16 : -16)));
        else setHeight(value => clampComposer(value + (event.key === "ArrowUp" ? 12 : -12)));
      },
    };
  }

  return <div className={"legacy-conversation restored-legacy agent-home theme-" + theme} data-theme={theme}
    data-sidebar-hidden={!sidebarOpen} data-history-rail={!!history} data-chat-setup={chatSetup} data-density={compact ? "compact" : "normal"}
    data-docked-panel={dockedPanelOpen || undefined}
    onKeyDown={event => {
      const drawer = drawerRef.current;
      if (drawer?.open && drawer.contains(event.target as Node) && !drawerComposing.current) wrapDialogTab(event.nativeEvent, drawer);
    }}
    onCompositionStartCapture={event => {if (drawerRef.current?.contains(event.target as Node)) drawerComposing.current = true;}}
    onCompositionEndCapture={() => {drawerComposing.current = false;}}
    style={{
      fontSize,
      "--fs": fontSize + "px",
      "--leftw": left + "px",
      ...(rightWidth !== null ? {"--rightw": rightWidth + "px"} : {}),
      "--composer-height": height + "px",
    } as CSSProperties}>
    <div ref={host} className="legacy-original-page">
      <div className="app">
        <div className={"shell agent-body" + (reviewOpen ? " has-code-review" : "")} data-resizing={resizing ? "true" : undefined}>
          <div className="col agent-sidebar" ref={sidebarDock}
            aria-hidden={(!sidebarOpen && !sidebarDrawerOpen) || undefined}
            inert={!sidebarOpen && !sidebarDrawerOpen}/>
          <div className="splitter" id="splitter" role="separator" tabIndex={sidebarOpen ? 0 : -1}
            aria-hidden={!sidebarOpen || undefined} aria-orientation="vertical"
            aria-label={t("调整会话侧栏宽度")} title={t("拖我调宽度 · 双击复位")} {...resizeEvents("width")}/>
          <div className="col agent-dialogue" ref={dialogue}>
            <header className="conversation-header">
              <div className="flowtabs" id="feedcap">{mounted && slots.caption}</div>
              <div className="bar">{mounted && slots.bar}</div>
            </header>
            <div className="dialogue-reading" ref={reading}>
              <div className="dialogue-history-slot">{mounted && history}</div>
            </div>
            <div className="cresize" id="cresize" role="separator" tabIndex={0} aria-orientation="horizontal"
              aria-label={t("调整输入框高度")} title={t("拖我调输入框高度 · 双击复位")} {...resizeEvents("height")}/>
          </div>
          <div className="splitter right-splitter" id="right-splitter" role="separator" tabIndex={reviewOpen ? 0 : -1}
            aria-hidden={!reviewOpen || undefined} aria-orientation="vertical"
            aria-label={t("调整右侧标签页宽度")} title={t("拖我调右侧宽度 · 双击复位")} {...resizeEvents("rightWidth")}/>
          <div className="legacy-review-slot" ref={reviewSlot}>{mounted && review}</div>
        </div>
      </div>
      <div className="legacy-overlays">{mounted && children}</div>
    </div>
    <dialog ref={drawerRef} className="conversation-sidebar-drawer" aria-label={t("会话侧栏")}
      onCancel={event => {event.preventDefault(); if (!drawerComposing.current) onHideSidebar();}}
      onClick={event => {
        if (event.target !== event.currentTarget) return;
        const rect = event.currentTarget.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) onHideSidebar();
      }}/>
    {mounted && createPortal(slots.sidebar, mounted.sidebar, "sidebar")}
    {mounted && createPortal(slots.feed, mounted.feed, "feed")}
    {mounted && createPortal(slots.composer, mounted.composer, "composer")}
  </div>;
}
