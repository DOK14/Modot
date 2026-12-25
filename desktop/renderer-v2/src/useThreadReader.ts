import { useLayoutEffect, useRef, useState, useTransition, type RefObject } from "react";
import { api, queryString } from "./client";
import { scrollingThought } from "./useConversationScroll";
import type { EventRow } from "./domain";
import { eventBytes, historyByteLimit, historyEventLimit, useThreadHistory, type HistoryPage } from "./useThreadHistory";

type Direction = "older" | "newer";
type Slice = {
  page: HistoryPage; older: boolean; newer: boolean;
  // 一次读取可能够排好几屏，后续同向滚动接着消费这页，避免反复请求同一批事件。
  remaining?: { direction: Direction; page: HistoryPage };
};
type Anchor = { owner: string; firstOffset?: number; rows: {id:string; offset?:string; top:number}[] };
const messagesPerPage = 120;
const continuousTurnBatch = 3;
const continuousEventBatch = 1600;

function readingRows(row: EventRow) {
  if (row.act === "user") return 1;
  if (row.act !== "say" || row.toolPreludeFallback === true) return 0;
  // A published progress message can also split out a visible process header.
  return row.toolPrelude ? 2 : 1;
}

// 长正文有多行排版成本；折叠态下的思考流占 0 行高度，不计入可见行数上限以免误裁正文。
const lineCounts = new WeakMap<EventRow, number>();
function extraLines(row: EventRow, folded = false) {
  if (!row.text || (!readingRows(row) && (folded || row.act !== "agent_thought_chunk"))) return 0;
  const saved = lineCounts.get(row);
  if (saved !== undefined) return saved;
  let lines = 0;
  for (let i = 0; i < row.text.length; i++) if (row.text[i] === "\n") lines++;
  lineCounts.set(row, lines);
  return lines;
}

function bounded(rows: EventRow[], keepStart: boolean, additionBudget?: number, folded = false) {
  const blockBudget = additionBudget ?? 1800;
  let bytes = 0, messages = 0, blocks = 0, count = 0, slots = 0;
  let run: string | undefined;
  let previous: EventRow | undefined;
  let crossedTurn = false;
  for (let i = 0; i < rows.length; i++) {
    const row = rows[keepStart ? i : rows.length - 1 - i];
    const thought = folded && row.act === "agent_thought_chunk";
    const continuation = thought && previous?.act === row.act && previous.run_id === row.run_id &&
      previous.turn === row.turn && previous.role === row.role &&
      previous.agent_id === row.agent_id && previous.childId === row.childId;
    if (!continuation && ++slots > historyEventLimit) break;
    previous = row;
    if (row.run_id && run && row.run_id !== run) {
      if (blocks >= blockBudget && (additionBudget !== undefined || crossedTurn)) break;
      crossedTurn = true;
    }
    const n = eventBytes(row);
    if (count && (bytes + n > historyByteLimit || messages >= 1200)) break;
    bytes += n;
    count++;
    run = row.run_id ?? run;
    const weight = readingRows(row);
    messages += weight;
    blocks += weight + extraLines(row, folded);
  }
  if (count === rows.length) return rows;
  return keepStart ? rows.slice(0, count) : rows.slice(-count);
}

export function useThreadReader(
  base: string, id: string, running: boolean, feed: RefObject<HTMLElement | null>, visible = true,
) {
  const state = useThreadHistory(base, id, running, visible);
  const seed = state.visibleHistory;
  const tail = state.history.data;
  // 连续实时窗口保留当前已加载的全部对话历史与活跃尾部，绝不在用户轻微上滑时把尾部硬切成翻页快照。
  const liveWindow = tail;
  const initial = seed === tail ? liveWindow : seed;

  const owner = JSON.stringify([base, id, tail?.generation, state.historyBefore]);
  const [windows, setWindows] = useState(() => new Map<string, Slice>());
  const [paging, turnPage] = useTransition();
  const [failure, setFailure] = useState<{ owner: string; direction: Direction; message: string }>();
  const active = useRef<symbol | null>(null);
  const readingDirection = useRef<Direction | undefined>(undefined);
  const recheckEdge = useRef<(() => void) | null>(null);
  const anchor = useRef<Anchor | null>(null);
  const current = useRef(owner);
  current.current = owner;
  const currentIdRef = useRef(id);
  currentIdRef.current = id;
  const currentBaseRef = useRef(base);
  currentBaseRef.current = base;

  function ownerBelongsTo(key: string, targetBase: string, targetId: string) {
    try {
      const parsed = JSON.parse(key);
      return Array.isArray(parsed) && parsed[0] === targetBase && parsed[1] === targetId;
    } catch {
      return false;
    }
  }

  function setSlice(slice: Slice | undefined) {
    setWindows(previous => {
      const next = new Map(previous);
      next.delete(owner);
      if (slice) next.set(owner, slice);
      while (next.size > 2) next.delete(next.keys().next().value!);
      return next;
    });
  }

  const read: Slice | undefined = windows.get(owner);
  const visibleHistory = read?.page ?? initial;
  const first = visibleHistory?.events[0]?.sourceOffset;
  const last = visibleHistory?.events.at(-1)?.sourceOffset;
  const liveLast = tail?.events.at(-1)?.sourceOffset;
  const canReadOlder = read
    ? read.older
    : (visibleHistory?.has_more ?? (typeof first === "number" && first > 0));
  const canReadNewer = read
    ? read.newer || (liveLast !== undefined && last !== undefined && liveLast > last)
    : !!state.historyBefore;

  function resumeTail() {
    setSlice(undefined);
    if (state.historyBefore) state.setHistoryBefore(0);
  }

  useLayoutEffect(() => {
    active.current = null;
    readingDirection.current = undefined;
    if (anchor.current?.owner !== id) anchor.current = null;
    setFailure(undefined);
  }, [owner, id]);

  function saveAnchor(node: HTMLElement, firstOffset?: number) {
    const viewport = node.getBoundingClientRect();
    const rows: Anchor["rows"] = [];
    for (const item of node.querySelectorAll<HTMLElement>("[data-conversation-item-id]")) {
      if (!item.checkVisibility()) continue;
      const bounds = item.getBoundingClientRect();
      if (bounds.top >= viewport.bottom) break;
      if (bounds.bottom <= viewport.top + 2) continue;
      rows.push({id:item.dataset.conversationItemId!,offset:item.dataset.historyOffset,top:bounds.top-viewport.top});
      if (rows.length===4) break;
    }
    anchor.current = rows.length ? {owner:id, firstOffset, rows} : null;
  }

  useLayoutEffect(() => {
    const node = feed.current, saved = anchor.current;
    if (!node || saved?.owner !== id || !visibleHistory) return;
    const currentFirst = visibleHistory.events[0]?.sourceOffset;
    // 仅在顶部前缀真正发生变化（前置拼接或切片切换）时才恢复滚动锚点；
    // 底部 120ms 实时轮询只追加尾事件，不应误触发顶部 scrollTop 重算导致画面跳动。
    if (saved.firstOffset !== undefined && currentFirst === saved.firstOffset) return;
    anchor.current = null;
    for (const item of saved.rows) {
      let row = node.querySelector<HTMLElement>('[data-conversation-item-id="' + CSS.escape(item.id) + '"]');
      if (!row?.checkVisibility() && item.offset) {
        row = node.querySelector<HTMLElement>('[data-history-offset="' + CSS.escape(item.offset) + '"]');
      }
      if (!row?.checkVisibility()) continue;
      // 上翻后恢复锚点也会触发 scroll。折叠思考有时只占几行，
      // 仍在预读区内，不能用同一次上翻继续挤掉刚刚在读的回答。
      if (readingDirection.current === "older") readingDirection.current = undefined;
      node.scrollTop += row.getBoundingClientRect().top - node.getBoundingClientRect().top - item.top;
      break;
    }
  }, [visibleHistory, owner, feed]);

  async function load(direction: Direction) {
    const older = direction === "older";
    const cursor = older ? first : last;
    const node = feed.current;
    if (!node || !visibleHistory || cursor === undefined || active.current || paging) return;
    if (!older && read && !canReadNewer && cursor === liveLast) {
      saveAnchor(node, first);
      resumeTail();
      return;
    }
    if (!(older ? canReadOlder : canReadNewer)) return;
    const ticket = Symbol();
    active.current = ticket;
    setFailure(undefined);
    try {
      // A page full of streaming deltas can represent less than one visible
      // round. Use the existing API limit to avoid repeated reads at that edge.
      const rowsInView = visibleHistory.events;
      const messages = rowsInView.reduce((total, row) => total + readingRows(row), 0);
      const size = Math.min(500,Math.max(messagesPerPage,Math.ceil(messagesPerPage*rowsInView.length/Math.max(1,messages))));
      const params = new URLSearchParams({ generation: visibleHistory.generation, limit: String(size) });
      if (older) params.set("tail", "1");
      const foldedSteps = () => !!node.querySelector(".conversation-reading:is(.think-collapse,.think-hide)") &&
        !node.querySelector(".conversation-process[open],.thought-block");
      // 一次滚动可能跨越多页收起的思考。沿同一游标读到可见消息再一起
      // 排版，避免读者反复滚动却只看到同一条「执行过程」。
      const continuousLive = older && !state.historyBefore && !read;
      let page: HistoryPage;
      let boundary = cursor, bytes = 0, loadedTurns = 0;
      let available: EventRow[] = [];
      do {
        params.set(older ? "before_offset" : "after_offset", String(boundary));
        const seam = older && tail?.generation === visibleHistory.generation
          ? tail.events.findIndex(row => row.sourceOffset === boundary) : -1;
        if (boundary === cursor && read?.remaining?.direction === direction) {
          page = read.remaining.page;
        } else if (tail && seam > 0) {
          const events = tail.events.slice(Math.max(0, seam - size), seam);
          page = { ...tail, events, has_more: (events[0].sourceOffset ?? 0) > 0 };
        } else {
          page = await api<HistoryPage>(base + "/threads/" + queryString(id) + "/events?" + params);
          if (!page.events.length && page.catchingUp) {
            // 大日志刚触发后台前缀核验时短等后复查一次，避免把暂态空页误判为历史起点。
            await new Promise(resolve => window.setTimeout(resolve, 140));
            if (current.current !== owner || active.current !== ticket) return;
            page = await api<HistoryPage>(base + "/threads/" + queryString(id) + "/events?" + params);
          }
        }
        if (current.current !== owner || active.current !== ticket) return;
        if (readingDirection.current && readingDirection.current!==direction) {
          recheckEdge.current?.();
          return;
        }
        if (page.generation !== visibleHistory.generation) {
          void state.history.refetch();
          return;
        }
        const chunk = page.events.filter(e => typeof e.sourceOffset === "number" &&
          (older ? e.sourceOffset < boundary : e.sourceOffset > boundary));
        available = older ? chunk.concat(available) : available.concat(chunk);
        loadedTurns += chunk.reduce((count, row) => count + (row.act === "user" ? 1 : 0), 0);
        const next = chunk.at(older ? 0 : -1)?.sourceOffset;
        if (next === undefined || !page.has_more) break;
        if (continuousLive) {
          if (loadedTurns >= continuousTurnBatch || available.length >= continuousEventBatch) break;
        } else {
          const partialTurn = older && available.length < size && !available.some(row => row.act === "user");
          if (!partialTurn && (chunk.some(readingRows) || !foldedSteps())) break;
        }
        boundary = next;
        for (const event of chunk) bytes += eventBytes(event);
      } while (bytes < historyByteLimit);

      // 正常会话向上翻阅时，直接把更早几轮完整对话前置拼接进连续实时流：
      // 绝不裁断底部的活跃运行舞台、MOSS 光学眼与实时流式输出，彻底消除硬翻页割裂感。
      if (continuousLive) {
        if (!available.length && page.catchingUp) return;
        saveAnchor(node, first);
        const prepended = state.retainTailPrefix(available, visibleHistory.generation, page.has_more);
        if (prepended) {
          if (!available.length) anchor.current = null;
          return;
        }
      }

      let additionBudget = messagesPerPage;
      if (older) {
        const line = parseFloat(getComputedStyle(node).lineHeight);
        if (line > 0 && node.clientHeight) additionBudget = Math.min(messagesPerPage, Math.ceil(node.clientHeight / line));
      }
      const folded = foldedSteps();
      const added = bounded(available, !older, additionBudget, folded);
      const remaining = added.length < available.length ? {direction, page: {...page, events:available}} : undefined;
      const hasMore = page.has_more || !!remaining;
      const rows = older ? [...added, ...visibleHistory.events] : [...visibleHistory.events, ...added];
      saveAnchor(node, first);
      const windowFor = (source: EventRow[], start: boolean) => bounded(source, start, undefined, folded);
      let events = windowFor(rows, older);
      const pinned = Number(anchor.current?.rows[0]?.offset);
      if (Number.isFinite(pinned) && events.length < rows.length &&
          (older ? events.at(-1)!.sourceOffset! < pinned : events[0].sourceOffset! > pinned)) {
        const at = rows.findIndex(row=>row.sourceOffset!>=pinned);
        if (at>=0) {
          const anchored = older ? windowFor(rows.slice(0,at+1),false) : windowFor(rows.slice(Math.max(0,at-1)),true);
          if (older ? anchored[0].sourceOffset! < cursor : anchored.at(-1)!.sourceOffset! > cursor) events=anchored;
        }
      }
      const clippedStart=events[0]!==rows[0], clippedEnd=events.at(-1)!==rows.at(-1);
      const liveStart = tail?.events[0]?.sourceOffset;
      if (!older && !clippedEnd && !hasMore && !(liveStart !== undefined && pinned < liveStart) &&
          tail?.events.some(e => e.sourceOffset === events.at(-1)?.sourceOffset)) {
        state.retainTailPrefix(events,visibleHistory.generation, clippedStart || canReadOlder);
        resumeTail();
      } else {
        turnPage(() => setSlice({
          page: { ...page, events }, remaining,
          older: clippedStart || (older ? hasMore : canReadOlder),
          newer: clippedEnd || (older ? canReadNewer : hasMore),
        }));
      }
    } catch (error) {
      if (current.current === owner && active.current === ticket)
        setFailure({ owner, direction, message: (error as Error).message });
    } finally {
      if (active.current === ticket) active.current = null;
    }
  }

  const handler = useRef(load);
  useLayoutEffect(() => { handler.current = load; });
  useLayoutEffect(() => {
    const node = feed.current;
    if (!node || !visible || !id) return;
    let previous = node.scrollTop;
    let frame = 0, dragging = false;
    const edge = () => {
      frame = 0;
      const topPrefetch = Math.max(720, node.clientHeight * 1.4);
      if (readingDirection.current === "older" && node.scrollTop < topPrefetch) {
        void handler.current("older");
      } else if (readingDirection.current === "newer" && node.scrollHeight - node.scrollTop - node.clientHeight < Math.max(420, node.clientHeight * 0.75)) {
        void handler.current("newer");
      }
    };
    const check = () => { if (!frame) frame = requestAnimationFrame(edge); };
    recheckEdge.current = check;
    const wheel = (event: WheelEvent) => {
      if (!event.deltaY || scrollingThought(event)) return;
      readingDirection.current = event.deltaY < 0 ? "older" : "newer";
      check();
    };
    const key = (event: KeyboardEvent) => {
      if (["ArrowUp", "PageUp", "Home"].includes(event.key)) readingDirection.current = "older";
      else if (["ArrowDown", "PageDown", "End", " "].includes(event.key)) readingDirection.current = "newer";
      else return;
      check();
    };
    const down = () => { dragging = true; readingDirection.current = undefined; };
    const up = () => { dragging = false; };
    const onScroll = () => {
      if (anchor.current?.owner === id) saveAnchor(node, anchor.current.firstOffset);
      if (dragging && node.scrollTop !== previous) readingDirection.current = node.scrollTop < previous ? "older" : "newer";
      previous = node.scrollTop;
      check();
    };
    node.addEventListener("scroll", onScroll, { passive: true });
    node.addEventListener("wheel", wheel, { passive: true });
    node.addEventListener("keydown", key);
    node.addEventListener("pointerdown", down);
    window.addEventListener("pointerup", up);
    node.addEventListener("touchstart", down, { passive: true });
    node.addEventListener("touchend", up, { passive: true });
    return () => {
      recheckEdge.current = null;
      cancelAnimationFrame(frame);
      node.removeEventListener("scroll", onScroll);
      node.removeEventListener("wheel", wheel);
      node.removeEventListener("keydown", key);
      node.removeEventListener("pointerdown", down);
      window.removeEventListener("pointerup", up);
      node.removeEventListener("touchstart", down);
      node.removeEventListener("touchend", up);
    };
  }, [feed, id, visible, owner]);

  function setHistoryBefore(value: number) {
    active.current = null;
    anchor.current = null;
    setSlice(undefined);
    setFailure(undefined);
    state.setHistoryBefore(value);
  }
  async function resetHistory(targetId = currentIdRef.current) {
    const targetBase = currentBaseRef.current;
    if (targetId === currentIdRef.current) {
      active.current = null;
      anchor.current = null;
      readingDirection.current = undefined;
    }
    setWindows(previous => {
      let changed = false;
      const next = new Map(previous);
      for (const key of previous.keys()) {
        if (ownerBelongsTo(key, targetBase, targetId)) {
          next.delete(key);
          changed = true;
        }
      }
      return changed ? next : previous;
    });
    setFailure(previous =>
      previous && (targetId === currentIdRef.current || ownerBelongsTo(previous.owner, targetBase, targetId))
        ? undefined
        : previous,
    );
    await state.resetHistoryCache(targetId);
  }
  return {
    ...state, liveWindow, visibleHistory,
    historyBefore: state.historyBefore || (read ? -1 : 0),
    setHistoryBefore,
    resetHistory,
    readFailure: failure?.owner === owner ? failure : undefined,
    retryRead: () => { if (failure) void load(failure.direction); },
  };
}
