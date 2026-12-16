// 维护会话历史的有界阅读窗口，按滚动方向加载记录并保留阅读锚点。
// 主要引用方包括 `AgentHome.tsx` 和 `ConversationSideTabs.tsx`。
import { useLayoutEffect, useMemo, useRef, useState, useTransition, type RefObject } from "react";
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
type Anchor = { owner: string; rows: {id:string; offset?:string; top:number}[] };
const messagesPerPage = 120;

function readingRows(row: EventRow) {
  if (row.act === "user") return 1;
  if (row.act !== "say" || row.toolPreludeFallback === true) return 0;
  // A published progress message can also split out a visible process header.
  return row.toolPrelude ? 2 : 1;
}

// 长正文和思考有多行排版成本。按已有的阅读预算分批，额外的切分只发生在轮次之间。
const lineCounts = new WeakMap<EventRow, number>();
function extraLines(row: EventRow) {
  if (!row.text || (!readingRows(row) && row.act !== "agent_thought_chunk")) return 0;
  const saved = lineCounts.get(row);
  if (saved !== undefined) return saved;
  let lines = 0;
  for (let i = 0; i < row.text.length; i++) if (row.text[i] === "\n") lines++;
  lineCounts.set(row, lines);
  return lines;
}

function bounded(rows: EventRow[], keepStart: boolean, additionBudget?: number, folded = false) {
  const blockBudget = additionBudget ?? 360;
  let bytes = 0, messages = 0, blocks = 0, count = 0, slots = 0;
  let run: string | undefined;
  let previous: EventRow | undefined;
  let crossedTurn = false;
  for (let i = 0; i < rows.length; i++) {
    const row = rows[keepStart ? i : rows.length - 1 - i];
    // 折叠时同一次思考的连续流片段只占一个展示位置。否则一段思考
    // 就能把前后正文挤出阅读窗口。仍保留每条原始事件、游标和字节计费。
    const thought = folded && row.act === "agent_thought_chunk";
    const continuation = thought && previous?.act === row.act && previous.run_id === row.run_id &&
      previous.turn === row.turn && previous.role === row.role &&
      previous.agent_id === row.agent_id && previous.childId === row.childId;
    if (!continuation && ++slots > historyEventLimit) break;
    previous = row;
    if (row.run_id && run && row.run_id !== run) {
      // 单条超长回答就能用完整页。保留相邻轮次，翻页前后的正文才能重叠。
      if (blocks >= blockBudget && (additionBudget !== undefined || crossedTurn)) break;
      crossedTurn = true;
    }
    const n = eventBytes(row);
    if (count && (bytes + n > historyByteLimit || messages >= 360)) break;
    bytes += n;
    count++;
    run = row.run_id ?? run;
    const weight = readingRows(row);
    messages += weight;
    blocks += weight + extraLines(row);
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
  const liveWindow = useMemo(() => tail && { ...tail, events: bounded(tail.events, false) }, [tail]);
  const initial = useMemo(() => {
    if (seed === tail) return liveWindow;
    return seed && { ...seed, events: bounded(seed.events, false) };
  }, [seed, tail, liveWindow]);

  const owner = JSON.stringify([base, id, tail?.generation, state.historyBefore]);
  const [windows, setWindows] = useState(() => new Map<string, Slice>());
  const [reading, setReading] = useState<{ owner: string; page: HistoryPage }>();
  const [paging, turnPage] = useTransition();
  const [failure, setFailure] = useState<{ owner: string; direction: Direction; message: string }>();
  const active = useRef<symbol | null>(null);
  const readingDirection = useRef<Direction | undefined>(undefined);
  const recheckEdge = useRef<(() => void) | null>(null);
  const anchor = useRef<Anchor | null>(null);
  const current = useRef(owner);
  current.current = owner;

  function setSlice(slice: Slice | undefined) {
    setReading(undefined);
    setWindows(previous => {
      const next = new Map(previous);
      next.delete(owner);
      if (slice) next.set(owner, slice);
      // The live tail has its own cache. Only the two most recent reading windows are retained.
      while (next.size > 2) next.delete(next.keys().next().value!);
      return next;
    });
  }

  // 尾页仍可增量更新。只有新一批事件将裁掉正在阅读的页首，才把这页当作历史页保留。
  const held = reading?.owner === owner ? reading.page : undefined;
  const heldStart = held?.events[0]?.sourceOffset;
  const liveStart = liveWindow?.events[0]?.sourceOffset;
  const read: Slice | undefined = windows.get(owner) ?? (held && heldStart !== undefined && liveStart !== undefined && liveStart > heldStart
    ? { page: held, older: heldStart > 0, newer: true } : undefined);
  const visibleHistory = read?.page ?? initial;
  const first = visibleHistory?.events[0]?.sourceOffset;
  const last = visibleHistory?.events.at(-1)?.sourceOffset;
  const liveLast = tail?.events.at(-1)?.sourceOffset;
  const canReadOlder = read?.older ?? (typeof first === "number" && first > 0);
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
    setReading(undefined);
    if (anchor.current?.owner !== id) anchor.current = null;
    setFailure(undefined);
  }, [owner, id]);

  useLayoutEffect(() => {
    const node = feed.current;
    if (!node || !visible || read || state.historyBefore || !liveWindow) return;
    // 在旧 DOM 仍在时记录阅读窗口。等新页渲染完才测量，浏览器已清掉被移除节点中的选区。
    let selecting = false;
    const remember = (event: Event) => {
      const selection = window.getSelection();
      const selected = !!selection && !selection.isCollapsed && node.contains(selection.anchorNode);
      if (event.type === "selectionchange" && !selected && !selecting) return;
      selecting = selected;
      if (selected || node.scrollHeight - node.scrollTop - node.clientHeight >= 32) {
        setReading(previous => previous?.page === liveWindow ? previous : {owner, page:liveWindow});
      } else {
        setReading(undefined);
      }
    };
    node.addEventListener("scroll", remember, { passive: true });
    document.addEventListener("selectionchange", remember);
    return () => {
      node.removeEventListener("scroll", remember);
      document.removeEventListener("selectionchange", remember);
    };
  }, [feed, visible, read, state.historyBefore, liveWindow, owner]);

  // 追加旧页或调整可见窗口前，记录视区中的稳定行和位置，供布局完成后恢复。
  function saveAnchor(node: HTMLElement) {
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
    anchor.current = rows.length ? {owner:id,rows} : null;
  }

  useLayoutEffect(() => {
    const node = feed.current, saved = anchor.current;
    if (!node || saved?.owner !== id || !visibleHistory) return;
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
      saveAnchor(node);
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
      let page: HistoryPage;
      let boundary = cursor, bytes = 0;
      let available: EventRow[] = [];
      do {
        params.set(older ? "before_offset" : "after_offset", String(boundary));
        // 尾页通常已包含前面几屏。只有同代缓存里能找到本次边界，
        // 才取紧邻它的前一段。has_more 在这里表示是否还可以往前读。
        const seam = older && tail?.generation === visibleHistory.generation
          ? tail.events.findIndex(row => row.sourceOffset === boundary) : -1;
        if (boundary === cursor && read?.remaining?.direction === direction) {
          page = read.remaining.page;
        } else if (tail && seam > 0) {
          const events = tail.events.slice(Math.max(0, seam - size), seam);
          page = { ...tail, events, has_more: (events[0].sourceOffset ?? 0) > 0 };
        } else {
          page = await api<HistoryPage>(base + "/threads/" + queryString(id) + "/events?" + params);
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
        const next = chunk.at(older ? 0 : -1)?.sourceOffset;
        if (next === undefined || !page.has_more) break;
        // 尾页或 remaining 可能从一轮的中间开始，只剩思考和回答。
        // 不足一批且还没读到提问时，沿游标补齐，避免同一轮要翻两次。
        const partialTurn = older && available.length < size && !available.some(row => row.act === "user");
        if (!partialTurn && (chunk.some(readingRows) || !foldedSteps())) break;
        boundary = next;
        for (const event of chunk) bytes += eventBytes(event);
      } while (bytes < historyByteLimit);
      // 上翻时按一屏的行数排入完整轮次，其余留在 remaining。
      // 下翻回实时尾页仍按原批次衔接，避免在中间回复处提前恢复跟随。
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
      saveAnchor(node);
      const windowFor = (source: EventRow[], start: boolean) => bounded(source, start, undefined, folded);
      let events = windowFor(rows, older);
      const pinned = Number(anchor.current?.rows[0]?.offset);
      if (Number.isFinite(pinned) && events.length < rows.length &&
          (older ? events.at(-1)!.sourceOffset! < pinned : events[0].sourceOffset! > pinned)) {
        // A small viewport can span hundreds of collapsed events. Keep its
        // leading visible row and take only as much of the new page as fits.
        const at = rows.findIndex(row=>row.sourceOffset!>=pinned);
        if (at>=0) {
          const anchored = older ? windowFor(rows.slice(0,at+1),false) : windowFor(rows.slice(Math.max(0,at-1)),true);
          if (older ? anchored[0].sourceOffset! < cursor : anchored.at(-1)!.sourceOffset! > cursor) events=anchored;
        }
      }
      const clippedStart=events[0]!==rows[0], clippedEnd=events.at(-1)!==rows.at(-1);
      // 末尾相接时，长思考可能已把当前锚点挤出尾页。先让读者看完中间几轮，再回到实时跟随。
      if (!older && !clippedEnd && !hasMore && !(liveStart !== undefined && pinned < liveStart) &&
          tail?.events.some(e => e.sourceOffset === events.at(-1)?.sourceOffset)) {
        state.retainTailPrefix(events,visibleHistory.generation);
        resumeTail();
      } else {
        // 整页历史的 Markdown 可分帧解析，输入和滚动优先。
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
      if (readingDirection.current === "older" && node.scrollTop < node.clientHeight) {
        void handler.current("older");
      } else if (readingDirection.current === "newer" && node.scrollHeight - node.scrollTop - node.clientHeight < 180) {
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
      if (anchor.current?.owner === id) saveAnchor(node);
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
  return {
    ...state, liveWindow, visibleHistory,
    historyBefore: state.historyBefore || (read ? -1 : 0),
    setHistoryBefore,
    readFailure: failure?.owner === owner ? failure : undefined,
    retryRead: () => { if (failure) void load(failure.direction); },
  };
}
