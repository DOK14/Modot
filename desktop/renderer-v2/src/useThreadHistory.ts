// 读取会话事件并按会话保存历史页，区分当前增量与可定位的保留记录。
// 主要引用方包括 `ConversationSideTabs.tsx` 和 `HistoryControls.tsx`。

import { useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, queryString } from "./client";
import type { EventRow } from "./domain";

// 后端返回的事件窗。
// `generation` 标识当前日志源，`next_offset` 是同源字节游标，`catchingUp` 表示投影仍在追赶原日志。
export type HistoryPage = {
  events: EventRow[];
  total: number;
  generation: string;
  next_offset: number;
  has_more: boolean;
  gap?: boolean;
  historyNotice?: string;
  catchingUp?: boolean;
};
type HistoryWindow = HistoryPage & {
  sourceChanged?: boolean;
  backlog?: boolean;
  cacheBytes?: number;
  hasOlder?: boolean;
};
// Shared by the live tail and the scrolling window. Unchanged event objects cost one encoding.
const byteLengths = new WeakMap<EventRow, number>();
const encoder = new TextEncoder();
export const historyEventLimit = 25000;
export const historyByteLimit = 24 * 1024 * 1024;
const initialTurnTarget = 4;
const initialEventBudget = 2500;

export function eventBytes(event: EventRow) {
  const cached = byteLengths.get(event);
  if (cached !== undefined) return cached;
  const bytes = encoder.encode(JSON.stringify(event)).length;
  byteLengths.set(event, bytes);
  return bytes;
}

// 缓存保留宽裕的连续窗口，支持整条长会话无限上滑追加而绝不裁断活跃尾部；仅极端超长日志才裁剪最旧前缀。
function boundEvents(events: EventRow[]) {
  let bytes = 0;
  const kept: EventRow[] = [];
  for (const event of events.slice(-historyEventLimit).reverse()) {
    const size = eventBytes(event);
    if (kept.length && bytes + size > historyByteLimit) break;
    kept.push(event);
    bytes += size;
  }
  const trimmed = kept.length < events.length;
  return { events: kept.reverse(), cacheBytes: bytes, trimmed };
}
// 处理当前事件增量、较旧分页和会话切换；按会话及数据代次保存历史游标。
export function useThreadHistory(
  base: string,
  threadId: string,
  running: boolean,
  visible = true,
) {
  const [pointers, setPointers] = useState(new Map<string, { before: number; generation?: string }>());
  const historyCache = useRef(new Map<string, HistoryWindow>());
  const cacheVersions = useRef(new Map<string, number>());
  const resetVersions = useRef(new Map<string, number>());
  const versionSeq = useRef(0);
  const currentThreadIdRef = useRef(threadId);
  currentThreadIdRef.current = threadId;
  const currentBaseRef = useRef(base);
  currentBaseRef.current = base;
  const bumpCacheVersion = (key: string) => {
    const next = ++versionSeq.current;
    cacheVersions.current.set(key, next);
    return next;
  };
  const cacheKey = threadId ? `${base}\0${threadId}` : "";
  const cachedHistory = cacheKey ? historyCache.current.get(cacheKey) : undefined;
  const client = useQueryClient();
  const history = useQuery<HistoryWindow>({
    queryKey: ["history", base, threadId],
    enabled: visible && !!base && !!threadId,
    gcTime: 0,
    // 切换回已读过的会话时同步直出内存快照，避免切回瞬间退回空数组导致光学眼重置闪屏；
    // initialDataUpdatedAt: 0 保证切回后立刻在后台增量追平 ?after_offset。
    initialData: cachedHistory,
    initialDataUpdatedAt: 0,
    refetchIntervalInBackground: true,
    queryFn: async () => {
      const endpoint = base + "/threads/" + queryString(threadId) + "/events";
      const key = `${base}\0${threadId}`;
      const startVersion = cacheVersions.current.get(key) ?? 0;
      let old = historyCache.current.get(key);
      let page = await api<HistoryPage>(endpoint + (old && old.next_offset >= 0
        ? "?after_offset=" + old.next_offset + "&limit=500"
        : "?tail=1&limit=500"));
      const retained=historyCache.current.get(key);
      if (retained && retained.generation===old?.generation && retained.next_offset===old.next_offset) old=retained;
      // 若在途请求期间发生了显式缓存重置（例如撤回/撤销撤回），放弃旧偏移并立即以干净尾部重新加载。
      const resetVersionNow = resetVersions.current.get(key) ?? 0;
      const wasExplicitlyReset = resetVersionNow > startVersion;
      if (wasExplicitlyReset) {
        old = undefined;
        page = await api<HistoryPage>(endpoint + "?tail=1&limit=500");
      }
      // generation 改变或日志字节长度收缩说明日志源已重建，先丢弃旧窗口并重新取尾页，不能拼接两个来源的字节游标。
      const shrunk = !!old && typeof page.next_offset === "number" && page.next_offset < old.next_offset;
      const changed = !wasExplicitlyReset && !!old && (old.generation !== page.generation || shrunk);
      if (changed) page = await api<HistoryPage>(endpoint + "?tail=1&limit=500");
      if (old && !changed && !page.events.length && old.catchingUp===page.catchingUp &&
          old.total===page.total && old.gap===page.gap && old.historyNotice===page.historyNotice && !old.sourceChanged && !old.backlog) {
        const latest = historyCache.current.get(key);
        if (latest && latest.generation === old.generation && latest.next_offset >= old.next_offset) return latest;
        return old;
      }
      let events = old && !changed ? [...old.events, ...page.events] : page.events;
      let hasOlder = old && !changed ? (old.hasOlder ?? ((old.events[0]?.sourceOffset ?? 0) > 0)) : page.has_more;
      // 首次进入或日志源重建时，至少向前回补最近几轮完整对话，避免只截出半轮思考而反复翻页。
      if (!old || changed) {
        const latestRun = [...events].reverse().find(e => e.run_id)?.run_id;
        let userTurns = events.reduce((count, e) => count + (e.act === "user" ? 1 : 0), 0);
        while (
          hasOlder &&
          events.length < historyEventLimit &&
          ((latestRun && !events.some(e => e.act === "user" && e.run_id === latestRun)) ||
            (userTurns < initialTurnTarget && events.length < initialEventBudget))
        ) {
          const first = events[0]?.sourceOffset;
          if (typeof first !== "number" || first <= 0) {
            hasOlder = false;
            break;
          }
          const older = await api<HistoryPage>(endpoint + "?tail=1&limit=500&before_offset=" +
            first + "&generation=" + queryString(page.generation));
          if (!older.events.length) {
            hasOlder = false;
            break;
          }
          events = [...older.events, ...events];
          userTurns += older.events.reduce((count, e) => count + (e.act === "user" ? 1 : 0), 0);
          hasOlder = older.has_more;
        }
      }
      const bounded = boundEvents(events);
      const value: HistoryWindow = {
        ...page,
        events: bounded.events,
        cacheBytes: bounded.cacheBytes,
        has_more: hasOlder || bounded.trimmed,
        hasOlder: hasOlder || bounded.trimmed,
        sourceChanged: changed,
        backlog: !!old && !changed && page.has_more,
        historyNotice: changed
          ? "日志源已重建，已重新载入当前对话；旧游标不能证明完整性。" +
            (page.historyNotice || "")
          : page.historyNotice,
      };
      // 并发请求竞态保护：若在 await 期间已有较新版本推进了 generation 或 next_offset，或发生显式重置，绝不回写旧游标。
      const latest = historyCache.current.get(key);
      const latestVersion = cacheVersions.current.get(key) ?? 0;
      const latestResetVersion = resetVersions.current.get(key) ?? 0;
      if (latestResetVersion > resetVersionNow) {
        return latest ?? value;
      }
      if (latest && latestVersion !== startVersion) {
        if (!changed && latest.generation !== value.generation) {
          return latest;
        }
        if (latest.generation === value.generation) {
          if (latest.next_offset > value.next_offset) {
            return latest;
          }
          const latestFirst = latest.events[0]?.sourceOffset;
          const valueFirst = value.events[0]?.sourceOffset;
          if (
            typeof latestFirst === "number" &&
            typeof valueFirst === "number" &&
            latestFirst < valueFirst
          ) {
            const prefix = latest.events.filter(
              row => typeof row.sourceOffset === "number" && row.sourceOffset < valueFirst,
            );
            if (prefix.length) {
              const merged = boundEvents([...prefix, ...value.events]);
              value.events = merged.events;
              value.cacheBytes = merged.cacheBytes;
              const nextHasOlder = Boolean(latest.hasOlder || value.hasOlder || merged.trimmed);
              value.has_more = nextHasOlder;
              value.hasOlder = nextHasOlder;
            }
          }
          if (latest.next_offset === value.next_offset && value.events.length <= latest.events.length) {
            return latest;
          }
        }
      }
      bumpCacheVersion(key);
      historyCache.current.delete(key);
      historyCache.current.set(key, value);
      while (
        historyCache.current.size > 16 ||
        (historyCache.current.size > 1 &&
          [...historyCache.current.values()].reduce(
            (sum, item) => sum + (item.cacheBytes || 0),
            0,
          ) >
            32 * 1024 * 1024)
      )
        historyCache.current.delete(historyCache.current.keys().next().value!);
      return value;
    },
    refetchInterval: (query) =>
      !visible ? false : query.state.data?.backlog ? 100 : running || query.state.data?.catchingUp ? document.hidden ? 750 : 120 : 4000,
  });
  const generation = history.data?.generation;
  const pointer = pointers.get(threadId);
  // 轮次定位也绑定来源代次；旧来源的返回位置不再适用于新日志，回到最新窗口重新定位。
  const historyBefore=pointer?.generation===generation ? pointer?.before??0 : 0;
  function setHistoryBefore(before:number) {
    setPointers(previous=>{
      const next=new Map(previous);
      next.delete(threadId);
      if(before>0)next.set(threadId,{before,generation});
      while(next.size>32)next.delete(next.keys().next().value!);
      return next;
    });
  }
  const past = useQuery<HistoryPage>({
    queryKey: ["past", base, threadId, historyBefore, history.data?.generation],
    gcTime: 0,
    queryFn: async ({signal}) => {
      const live = history.data!;
      const endpoint = base + "/threads/" + queryString(threadId) + "/events?generation=" + queryString(live.generation);
      const page = await api<HistoryPage>(endpoint + "&tail=1&limit=200&before_offset=" + historyBefore);
      // 有些轮次的定位记录是问题本身。从同一代日志补上本轮后文，别把下一轮挤到跳转位置。
      const target = page.events.at(-1);
      if (target?.act !== "user" || !target.run_id || target.sourceOffset === undefined) return page;
      const at = live.events.findIndex(row => row.sourceOffset === target.sourceOffset);
      const following: EventRow[] = [];
      let cursor = target.sourceOffset;
      let bytes = eventBytes(target);
      // 一轮的思考流可能超过一次 500 条读取。沿物理游标读到本轮答复，沿用阅读窗的容量。
      readTurn: while (!signal.aborted) {
        const chunk = at >= 0 && at + 1 < live.events.length && cursor === target.sourceOffset
          ? { events: live.events.slice(at + 1), has_more: true }
          : await api<HistoryPage>(endpoint + "&limit=500&after_offset=" + cursor);
        let answered = false;
        for (const row of chunk.events) {
          if (row.run_id && row.run_id !== target.run_id) break readTurn;
          bytes += eventBytes(row);
          if (following.length + 1 >= historyEventLimit || bytes > historyByteLimit) break readTurn;
          following.push(row);
          if (row.act === "say" && !row.toolPrelude && !row.toolPreludeFallback) answered = true;
        }
        const last = chunk.events.at(-1)?.sourceOffset;
        if (answered || !chunk.has_more || last === undefined || last <= cursor) break;
        cursor = last;
      }
      return { ...page, events: page.events.concat(following) };
    },
    enabled:
      visible && !!base && !!threadId && !!historyBefore && !!history.data?.generation,
  });
  const liveHistory = history.data ?? cachedHistory;
  const visibleHistory = historyBefore ? past.data : liveHistory;
  function retainTailPrefix(rows:EventRow[], source:string, olderHasMore?:boolean) {
    const live = cacheKey ? historyCache.current.get(cacheKey) : undefined;
    if(!live || live.generation!==source || !live.events.length)return false;
    const firstLiveOffset = live.events[0].sourceOffset;
    const prefix = typeof firstLiveOffset === "number"
      ? rows.filter(row => typeof row.sourceOffset === "number" && row.sourceOffset < firstLiveOffset)
      : [];
    if (!prefix.length) {
      if (olderHasMore === false && live.hasOlder) {
        const updated: HistoryWindow = { ...live, has_more: false, hasOlder: false };
        bumpCacheVersion(cacheKey);
        historyCache.current.set(cacheKey, updated);
        client.setQueryData(["history", base, threadId], updated);
      }
      return true;
    }
    const merged = [...prefix, ...live.events];
    const bounded = boundEvents(merged);
    // 若超长会话已触达内存硬上限并把刚追加的旧前缀裁回去了，改由调用方回退到有界阅读切片。
    if (bounded.trimmed && bounded.events[0]?.sourceOffset === firstLiveOffset) return false;
    const hasOlder = (olderHasMore ?? ((bounded.events[0]?.sourceOffset ?? 0) > 0)) || bounded.trimmed;
    const next: HistoryWindow = {
      ...live,
      events: bounded.events,
      cacheBytes: bounded.cacheBytes,
      has_more: hasOlder,
      hasOlder,
    };
    bumpCacheVersion(cacheKey);
    historyCache.current.set(cacheKey, next);
    client.setQueryData(["history",base,threadId],next);
    return true;
  }
  async function resetHistoryCache(targetId = currentThreadIdRef.current) {
    const activeBase = currentBaseRef.current;
    if (!activeBase || !targetId) return;
    const key = `${activeBase}\0${targetId}`;
    const nextVersion = bumpCacheVersion(key);
    resetVersions.current.set(key, nextVersion);
    historyCache.current.delete(key);
    await client.cancelQueries({ queryKey: ["history", activeBase, targetId] });
    setPointers(previous => {
      if (!previous.has(targetId)) return previous;
      const next = new Map(previous);
      next.delete(targetId);
      return next;
    });
    client.removeQueries({ queryKey: ["past", activeBase, targetId] });
    if (targetId !== currentThreadIdRef.current) {
      client.removeQueries({ queryKey: ["history", activeBase, targetId] });
    }
  }
  return {
    history,
    past,
    historyBefore,
    setHistoryBefore,
    retainTailPrefix,
    resetHistoryCache,
    visibleHistory,
  };
}
