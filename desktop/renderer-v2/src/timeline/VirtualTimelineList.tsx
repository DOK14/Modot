// 动态高度虚拟时间线列表（零第三方依赖，React 19 + ResizeObserver，SSR/Node 测试安全降级）。
import {
  Fragment,
  forwardRef,
  memo,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
  type ForwardedRef,
  type ReactElement,
  type ReactNode,
  type RefObject,
} from "react";

export const DEFAULT_VIRTUALIZE_THRESHOLD = 40;
export const DEFAULT_ESTIMATED_ITEM_HEIGHT = 140;
export const DEFAULT_OVERSCAN = 4;
export const DEFAULT_VIEWPORT_HEIGHT = 800;
const STICKY_BOTTOM_THRESHOLD_PX = 48;

export interface VisibleRange {
  startIndex: number;
  endIndex: number;
  topSpacerHeight: number;
  bottomSpacerHeight: number;
  totalHeight: number;
  offsets: number[];
}

export interface VirtualTimelineListHandle {
  scrollToIndex: (
    index: number,
    options?: { align?: "start" | "center" | "end"; behavior?: ScrollBehavior },
  ) => number;
  scrollToBottom: (behavior?: ScrollBehavior) => void;
  getVisibleRange: () => VisibleRange;
  getMeasuredCount: () => number;
}

export interface VirtualTimelineListProps<T> {
  items: readonly T[];
  getItemKey: (item: T, index: number) => string;
  renderItem: (item: T, index: number) => ReactNode;
  conversationId?: string;
  virtualizeThreshold?: number;
  estimatedItemHeight?: number;
  overscan?: number;
  defaultViewportHeight?: number;
  initialAnchor?: "bottom" | "top";
  initialScrollTop?: number;
  scrollTop?: number;
  viewportHeight?: number;
  stickyToBottom?: boolean;
  streaming?: boolean;
  scrollContainerRef?: RefObject<HTMLElement | null>;
  onVisibleRangeChange?: (range: VisibleRange) => void;
  className?: string;
}

/**
 * 纯窗口计算函数：根据每项高度数组、当前 scrollTop、视口高度和缓冲区条目数，
 * 以 O(log N) 二分查找定位可见窗口 `[startIndex, endIndex)` 并精确保留总滚动高度。
 */
export function computeVisibleRange(
  heights: readonly number[],
  scrollTop: number,
  viewportHeight: number,
  overscan = DEFAULT_OVERSCAN,
): VisibleRange {
  const count = heights.length;
  if (count === 0) {
    return {
      startIndex: 0,
      endIndex: 0,
      topSpacerHeight: 0,
      bottomSpacerHeight: 0,
      totalHeight: 0,
      offsets: [],
    };
  }

  const normalizedHeights = new Array<number>(count);
  const offsets = new Array<number>(count);
  let totalHeight = 0;
  for (let i = 0; i < count; i++) {
    const raw = heights[i];
    const h = Number.isFinite(raw) && raw > 0 ? raw : DEFAULT_ESTIMATED_ITEM_HEIGHT;
    normalizedHeights[i] = h;
    offsets[i] = totalHeight;
    totalHeight += h;
  }

  const safeScrollTop = Math.max(0, Number.isFinite(scrollTop) ? scrollTop : 0);
  const safeViewport = Math.max(0, Number.isFinite(viewportHeight) ? viewportHeight : 0);
  const safeOverscan = Math.max(0, Math.floor(Number.isFinite(overscan) ? overscan : 0));

  // 二分查找第一条底边大于 scrollTop 的条目
  let lo = 0;
  let hi = count - 1;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (offsets[mid] + normalizedHeights[mid] <= safeScrollTop) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  const firstVisible = lo;

  // 二分查找第一条顶边 >= scrollTop + viewportHeight 的条目（至少保留 1 条可见项）
  const viewportBottom = safeScrollTop + safeViewport;
  let endLo = firstVisible + 1;
  let endHi = count;
  while (endLo < endHi) {
    const mid = (endLo + endHi) >>> 1;
    if (offsets[mid] < viewportBottom) {
      endLo = mid + 1;
    } else {
      endHi = mid;
    }
  }
  const lastVisibleExclusive = Math.min(count, Math.max(firstVisible + 1, endLo));

  const startIndex = Math.max(0, firstVisible - safeOverscan);
  const endIndex = Math.min(count, lastVisibleExclusive + safeOverscan);
  const topSpacerHeight = offsets[startIndex] ?? 0;
  const renderedBottom = endIndex < count ? offsets[endIndex] : totalHeight;
  const bottomSpacerHeight = Math.max(0, totalHeight - renderedBottom);

  return {
    startIndex,
    endIndex,
    topSpacerHeight,
    bottomSpacerHeight,
    totalHeight,
    offsets,
  };
}

function findScrollContainer(node: HTMLElement | null): HTMLElement | null {
  if (!node || typeof window === "undefined") return null;
  let cur: HTMLElement | null = node.parentElement;
  while (cur) {
    if (cur.id === "feed") return cur;
    if (typeof window.getComputedStyle === "function") {
      try {
        const overflowY = window.getComputedStyle(cur).overflowY;
        if (overflowY === "auto" || overflowY === "scroll" || overflowY === "overlay") {
          return cur;
        }
      } catch {
        // Headless/MiniDOM environments may not implement getComputedStyle fully.
      }
    }
    cur = cur.parentElement;
  }
  return typeof document !== "undefined" ? document.getElementById("feed") : null;
}

function computeListOffsetInContainer(listEl: HTMLElement | null, container: HTMLElement | null): number {
  if (!listEl || !container || listEl === container) return 0;
  if (typeof listEl.getBoundingClientRect === "function" && typeof container.getBoundingClientRect === "function") {
    try {
      const listRect = listEl.getBoundingClientRect();
      const containerRect = container.getBoundingClientRect();
      if (
        Number.isFinite(listRect.top) &&
        Number.isFinite(containerRect.top) &&
        (listRect.height > 0 || containerRect.height > 0 || listRect.top !== 0 || containerRect.top !== 0)
      ) {
        return Math.max(0, listRect.top - containerRect.top + container.scrollTop);
      }
    } catch {
      // Fallback to zero offset in headless test environments.
    }
  }
  return 0;
}

function measureElementHeight(el: HTMLElement): number {
  if (typeof el.getBoundingClientRect === "function") {
    try {
      const h = el.getBoundingClientRect().height;
      if (Number.isFinite(h) && h > 0) return Math.round(h);
    } catch {
      // Ignore in MiniDOM.
    }
  }
  const offsetH = (el as { offsetHeight?: number }).offsetHeight;
  return typeof offsetH === "number" && Number.isFinite(offsetH) && offsetH > 0 ? Math.round(offsetH) : 0;
}

const VirtualMeasuredItem = memo(function VirtualMeasuredItem({
  itemKey,
  index,
  onRegisterNode,
  children,
}: {
  itemKey: string;
  index: number;
  onRegisterNode: (itemKey: string, index: number, node: HTMLDivElement | null) => void;
  children: ReactNode;
}) {
  const refCallback = useCallback(
    (node: HTMLDivElement | null) => {
      onRegisterNode(itemKey, index, node);
    },
    [itemKey, index, onRegisterNode],
  );
  return (
    <div ref={refCallback} className="virtual-timeline-item" data-virtual-index={index} data-virtual-key={itemKey}>
      {children}
    </div>
  );
});

const useIsomorphicLayoutEffect = typeof window !== "undefined" ? useLayoutEffect : useEffect;

function VirtualTimelineListInner<T>(
  {
    items,
    getItemKey,
    renderItem,
    conversationId,
    virtualizeThreshold = DEFAULT_VIRTUALIZE_THRESHOLD,
    estimatedItemHeight = DEFAULT_ESTIMATED_ITEM_HEIGHT,
    overscan = DEFAULT_OVERSCAN,
    defaultViewportHeight = DEFAULT_VIEWPORT_HEIGHT,
    initialAnchor = "bottom",
    initialScrollTop,
    scrollTop: controlledScrollTop,
    viewportHeight: controlledViewportHeight,
    stickyToBottom = true,
    streaming = false,
    scrollContainerRef,
    onVisibleRangeChange,
    className,
  }: VirtualTimelineListProps<T>,
  ref: ForwardedRef<VirtualTimelineListHandle>,
) {
  const shouldVirtualize = items.length >= virtualizeThreshold;
  const rootRef = useRef<HTMLDivElement | null>(null);
  const measuredHeightsRef = useRef<Map<string, number>>(new Map());
  const observedNodesRef = useRef<Map<HTMLElement, { key: string; index: number }>>(new Map());
  const resizeObserverRef = useRef<ResizeObserver | null>(null);
  const prevConversationIdRef = useRef<string | undefined>(conversationId);
  const stickyBottomRef = useRef<boolean>(initialAnchor === "bottom" && initialScrollTop === undefined);
  const localScrollTopRef = useRef<number>(initialScrollTop ?? 0);
  const viewportHeightRef = useRef<number>(defaultViewportHeight);
  const lastRangeRef = useRef<VisibleRange | null>(null);
  const prevItemCountRef = useRef<number>(items.length);

  const [, setRenderTick] = useState(0);
  const bumpRender = useCallback(() => setRenderTick(n => n + 1), []);

  // 会话切换时同步重置高度缓存与滚动锚点，零闪帧直接进入目标会话窗口。
  if (prevConversationIdRef.current !== conversationId) {
    prevConversationIdRef.current = conversationId;
    measuredHeightsRef.current.clear();
    observedNodesRef.current.clear();
    stickyBottomRef.current = initialAnchor === "bottom" && initialScrollTop === undefined;
    localScrollTopRef.current = initialScrollTop ?? 0;
    viewportHeightRef.current = controlledViewportHeight ?? defaultViewportHeight;
    prevItemCountRef.current = items.length;
  }

  const effectiveViewport =
    typeof controlledViewportHeight === "number" && controlledViewportHeight > 0
      ? controlledViewportHeight
      : viewportHeightRef.current > 0
        ? viewportHeightRef.current
        : defaultViewportHeight;

  const keys = new Array<string>(items.length);
  const heights = new Array<number>(items.length);
  let totalEstimatedHeight = 0;
  for (let i = 0; i < items.length; i++) {
    const key = getItemKey(items[i], i);
    keys[i] = key;
    const h = measuredHeightsRef.current.get(key) ?? estimatedItemHeight;
    heights[i] = h;
    totalEstimatedHeight += h;
  }

  const effectiveScrollTop =
    typeof controlledScrollTop === "number"
      ? Math.max(0, controlledScrollTop)
      : stickyBottomRef.current && initialAnchor === "bottom"
        ? Math.max(0, totalEstimatedHeight - effectiveViewport)
        : Math.max(0, localScrollTopRef.current);

  const range: VisibleRange = shouldVirtualize
    ? computeVisibleRange(heights, effectiveScrollTop, effectiveViewport, overscan)
    : {
        startIndex: 0,
        endIndex: items.length,
        topSpacerHeight: 0,
        bottomSpacerHeight: 0,
        totalHeight: totalEstimatedHeight,
        offsets: [],
      };
  lastRangeRef.current = range;

  const getScrollContainer = useCallback(
    () => scrollContainerRef?.current ?? findScrollContainer(rootRef.current),
    [scrollContainerRef],
  );

  const applyMeasuredHeight = useCallback(
    (key: string, index: number, rawHeight: number) => {
      if (!Number.isFinite(rawHeight) || rawHeight <= 0) return;
      const nextHeight = Math.round(rawHeight);
      const prevHeight = measuredHeightsRef.current.get(key);
      if (prevHeight !== undefined && Math.abs(prevHeight - nextHeight) < 1) return;
      const delta = nextHeight - (prevHeight ?? estimatedItemHeight);
      measuredHeightsRef.current.set(key, nextHeight);

      // 非贴底阅读时，如果视口上方的条目高度发生变化，同步补偿 scrollTop 防止阅读位置跳动。
      if (!stickyBottomRef.current && lastRangeRef.current && index < lastRangeRef.current.startIndex && delta !== 0) {
        const container = getScrollContainer();
        if (container) {
          container.scrollTop = Math.max(0, container.scrollTop + delta);
        }
        localScrollTopRef.current = Math.max(0, localScrollTopRef.current + delta);
      }
      bumpRender();
    },
    [bumpRender, estimatedItemHeight, getScrollContainer],
  );

  // 初始化共享 ResizeObserver（在无 ResizeObserver 的 SSR/Node 测试环境中安全降级）。
  useIsomorphicLayoutEffect(() => {
    const RO =
      typeof ResizeObserver !== "undefined"
        ? ResizeObserver
        : typeof window !== "undefined"
          ? window.ResizeObserver
          : undefined;
    if (!shouldVirtualize || typeof RO !== "function") {
      resizeObserverRef.current = null;
      return;
    }
    const observer = new RO(entries => {
      let changed = false;
      for (const entry of entries) {
        const target = entry.target as HTMLElement;
        const meta = observedNodesRef.current.get(target);
        if (!meta) continue;
        const nextH =
          entry.borderBoxSize?.[0]?.blockSize ??
          entry.contentRect?.height ??
          measureElementHeight(target);
        if (Number.isFinite(nextH) && nextH > 0) {
          const rounded = Math.round(nextH);
          const prev = measuredHeightsRef.current.get(meta.key);
          if (prev === undefined || Math.abs(prev - rounded) >= 1) {
            const delta = rounded - (prev ?? estimatedItemHeight);
            measuredHeightsRef.current.set(meta.key, rounded);
            if (!stickyBottomRef.current && lastRangeRef.current && meta.index < lastRangeRef.current.startIndex && delta !== 0) {
              const container = getScrollContainer();
              if (container) container.scrollTop = Math.max(0, container.scrollTop + delta);
              localScrollTopRef.current = Math.max(0, localScrollTopRef.current + delta);
            }
            changed = true;
          }
        }
      }
      if (changed) bumpRender();
    });
    resizeObserverRef.current = observer;
    for (const node of observedNodesRef.current.keys()) {
      observer.observe(node);
    }
    return () => {
      observer.disconnect();
      if (resizeObserverRef.current === observer) resizeObserverRef.current = null;
    };
  }, [shouldVirtualize, estimatedItemHeight, getScrollContainer, bumpRender]);

  const registerNode = useCallback(
    (itemKey: string, index: number, node: HTMLDivElement | null) => {
      if (!node) {
        for (const [el, meta] of observedNodesRef.current.entries()) {
          if (meta.key === itemKey) {
            resizeObserverRef.current?.unobserve(el);
            observedNodesRef.current.delete(el);
          }
        }
        return;
      }
      observedNodesRef.current.set(node, { key: itemKey, index });
      resizeObserverRef.current?.observe(node);
      const measured = measureElementHeight(node);
      if (measured > 0) {
        applyMeasuredHeight(itemKey, index, measured);
      }
    },
    [applyMeasuredHeight],
  );

  // 监听滚动容器 scroll 与尺寸变化，仅在可见窗口真正变化时触发重渲染。
  useIsomorphicLayoutEffect(() => {
    if (!shouldVirtualize || typeof controlledScrollTop === "number") return;
    const container = getScrollContainer();
    if (!container) return;

    const syncFromContainer = () => {
      const nextViewport =
        container.clientHeight > 0 ? container.clientHeight : defaultViewportHeight;
      const listOffset = computeListOffsetInContainer(rootRef.current, container);
      const nextLocalTop = Math.max(0, container.scrollTop - listOffset);
      const distanceToBottom = Math.max(
        0,
        container.scrollHeight - container.clientHeight - container.scrollTop,
      );
      if (stickyToBottom) {
        stickyBottomRef.current =
          container.scrollHeight > container.clientHeight
            ? distanceToBottom <= STICKY_BOTTOM_THRESHOLD_PX
            : initialAnchor === "bottom";
      } else {
        stickyBottomRef.current = false;
      }
      const prevRange = lastRangeRef.current;
      const prevViewport = viewportHeightRef.current;
      viewportHeightRef.current = nextViewport;
      localScrollTopRef.current = nextLocalTop;

      const curHeights = new Array<number>(items.length);
      for (let i = 0; i < items.length; i++) {
        curHeights[i] = measuredHeightsRef.current.get(keys[i]) ?? estimatedItemHeight;
      }
      const candidate = computeVisibleRange(curHeights, nextLocalTop, nextViewport, overscan);
      if (
        !prevRange ||
        candidate.startIndex !== prevRange.startIndex ||
        candidate.endIndex !== prevRange.endIndex ||
        nextViewport !== prevViewport
      ) {
        bumpRender();
      }
    };

    if (container.clientHeight > 0 && container.clientHeight !== viewportHeightRef.current) {
      viewportHeightRef.current = container.clientHeight;
      bumpRender();
    }
    container.addEventListener("scroll", syncFromContainer, { passive: true });
    let containerObserver: ResizeObserver | null = null;
    const RO =
      typeof ResizeObserver !== "undefined"
        ? ResizeObserver
        : typeof window !== "undefined"
          ? window.ResizeObserver
          : undefined;
    if (typeof RO === "function") {
      containerObserver = new RO(syncFromContainer);
      containerObserver.observe(container);
    }
    return () => {
      container.removeEventListener("scroll", syncFromContainer);
      containerObserver?.disconnect();
    };
  }, [
    shouldVirtualize,
    controlledScrollTop,
    conversationId,
    defaultViewportHeight,
    estimatedItemHeight,
    getScrollContainer,
    initialAnchor,
    items.length,
    overscan,
    stickyToBottom,
    bumpRender,
  ]);

  // 流式新增或末尾追加条目时，如果读者贴底，保持自动贴底跟随。
  useIsomorphicLayoutEffect(() => {
    const grew = items.length > prevItemCountRef.current;
    prevItemCountRef.current = items.length;
    if (!shouldVirtualize || !stickyToBottom || !stickyBottomRef.current) return;
    if (!grew && !streaming) return;
    const container = getScrollContainer();
    if (container && container.scrollHeight > container.clientHeight) {
      const targetBottom = Math.max(0, container.scrollHeight - container.clientHeight);
      if (targetBottom - container.scrollTop > 1) {
        container.scrollTop = targetBottom;
      }
    }
  }, [items.length, streaming, shouldVirtualize, stickyToBottom, getScrollContainer]);

  useEffect(() => {
    if (onVisibleRangeChange && lastRangeRef.current) {
      onVisibleRangeChange(lastRangeRef.current);
    }
  }, [range.startIndex, range.endIndex, range.totalHeight, onVisibleRangeChange]);

  const scrollToIndex = useCallback(
    (index: number, options?: { align?: "start" | "center" | "end"; behavior?: ScrollBehavior }): number => {
      if (items.length === 0) return 0;
      const clamped = Math.max(0, Math.min(items.length - 1, Math.floor(index)));
      const curHeights = new Array<number>(items.length);
      let total = 0;
      let itemTop = 0;
      for (let i = 0; i < items.length; i++) {
        const key = getItemKey(items[i], i);
        const h = measuredHeightsRef.current.get(key) ?? estimatedItemHeight;
        curHeights[i] = h;
        if (i < clamped) itemTop += h;
        total += h;
      }
      const itemHeight = curHeights[clamped] ?? estimatedItemHeight;
      const vp = viewportHeightRef.current > 0 ? viewportHeightRef.current : defaultViewportHeight;
      const align = options?.align ?? "center";
      let targetLocalTop = itemTop;
      if (align === "center") {
        targetLocalTop = itemTop - Math.max(0, (vp - itemHeight) / 2);
      } else if (align === "end") {
        targetLocalTop = itemTop + itemHeight - vp;
      }
      const maxScroll = Math.max(0, total - vp);
      targetLocalTop = Math.max(0, Math.min(maxScroll, Math.round(targetLocalTop)));

      stickyBottomRef.current = stickyToBottom && targetLocalTop >= maxScroll - STICKY_BOTTOM_THRESHOLD_PX;
      localScrollTopRef.current = targetLocalTop;

      const container = getScrollContainer();
      if (container) {
        const listOffset = computeListOffsetInContainer(rootRef.current, container);
        const absoluteTop = targetLocalTop + listOffset;
        if (typeof container.scrollTo === "function") {
          container.scrollTo({ top: absoluteTop, behavior: options?.behavior ?? "smooth" });
        } else {
          container.scrollTop = absoluteTop;
        }
      }
      bumpRender();
      return targetLocalTop;
    },
    [items, getItemKey, estimatedItemHeight, defaultViewportHeight, stickyToBottom, getScrollContainer, bumpRender],
  );

  const scrollToBottom = useCallback(
    (behavior?: ScrollBehavior) => {
      stickyBottomRef.current = true;
      const target = Math.max(0, totalEstimatedHeight - effectiveViewport);
      localScrollTopRef.current = target;
      const container = getScrollContainer();
      if (container) {
        const dest = Math.max(0, container.scrollHeight - container.clientHeight);
        if (typeof container.scrollTo === "function") {
          container.scrollTo({ top: dest, behavior: behavior ?? "smooth" });
        } else {
          container.scrollTop = dest;
        }
      }
      bumpRender();
    },
    [totalEstimatedHeight, effectiveViewport, getScrollContainer, bumpRender],
  );

  useImperativeHandle(
    ref,
    () => ({
      scrollToIndex,
      scrollToBottom,
      getVisibleRange: () => lastRangeRef.current ?? range,
      getMeasuredCount: () => measuredHeightsRef.current.size,
    }),
    [scrollToIndex, scrollToBottom, range],
  );

  // 小会话（< virtualizeThreshold）零包裹直出，保持 100% 原始 DOM 结构。
  if (!shouldVirtualize) {
    return (
      <>
        {items.map((item, index) => (
          <Fragment key={keys[index]}>{renderItem(item, index)}</Fragment>
        ))}
      </>
    );
  }

  const visibleNodes: ReactNode[] = [];
  for (let i = range.startIndex; i < range.endIndex; i++) {
    const key = keys[i];
    visibleNodes.push(
      <VirtualMeasuredItem key={key} itemKey={key} index={i} onRegisterNode={registerNode}>
        {renderItem(items[i], i)}
      </VirtualMeasuredItem>,
    );
  }

  return (
    <div
      ref={rootRef}
      className={className ? `virtual-timeline-list ${className}` : "virtual-timeline-list"}
      data-virtualized="true"
      data-virtual-total={items.length}
      data-virtual-start={range.startIndex}
      data-virtual-end={range.endIndex}
      data-virtual-rendered={range.endIndex - range.startIndex}
      data-conversation-id={conversationId || undefined}
    >
      {range.topSpacerHeight > 0 && (
        <div
          className="virtual-timeline-spacer"
          data-virtual-spacer="top"
          aria-hidden="true"
          style={{ height: `${range.topSpacerHeight}px`, flexShrink: 0 }}
        />
      )}
      {visibleNodes}
      {range.bottomSpacerHeight > 0 && (
        <div
          className="virtual-timeline-spacer"
          data-virtual-spacer="bottom"
          aria-hidden="true"
          style={{ height: `${range.bottomSpacerHeight}px`, flexShrink: 0 }}
        />
      )}
    </div>
  );
}

export const VirtualTimelineList = forwardRef(VirtualTimelineListInner) as <T>(
  props: VirtualTimelineListProps<T> & { ref?: ForwardedRef<VirtualTimelineListHandle> },
) => ReactElement;
