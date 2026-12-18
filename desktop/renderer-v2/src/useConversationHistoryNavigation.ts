import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "./client";
import { roundRoute, type HistoryRound, type RoundPage } from "./ConversationHistoryRail";
import type { EventRow } from "./domain";
import type { useConversationScroll } from "./useConversationScroll";
import type { useThreadReader } from "./useThreadReader";

type RoundJump = { owner: string; id: string; round?: HistoryRound; instant?: boolean };

export function useConversationHistoryNavigation(
  selected: string,
  feed: RefObject<HTMLElement | null>,
  reader: ReturnType<typeof useThreadReader>,
  scroll: Pick<ReturnType<typeof useConversationScroll>, "jumpTo" | "toLatest">,
  showError: (message: string) => void,
) {
  const { history, visibleHistory, historyBefore } = reader;
  const [roundJump, setRoundJump] = useState<RoundJump>();
  const [menuOwner, setMenuOwner] = useState("");
  const landed = useRef<{ node: HTMLElement; timer: number }>(undefined);
  const latestRequested = useRef(false);

  function clearLanding() {
    const current = landed.current;
    if (!current) return;
    clearTimeout(current.timer);
    delete current.node.dataset.historyLanded;
    landed.current = undefined;
  }

  useEffect(() => clearLanding, [selected]);
  useLayoutEffect(() => {
    if (!historyBefore && latestRequested.current) {
      latestRequested.current = false;
      scroll.toLatest();
    }
  }, [historyBefore]);

  // A jump can be queued for another conversation before its history is ready.
  const request = roundJump?.owner === selected ? roundJump : undefined;
  const lookup = useQuery({
    queryKey: ["history-round", selected, request?.id],
    queryFn: () => api<RoundPage>(roundRoute(selected) + "?run=" + encodeURIComponent(request!.id)),
    enabled: !!request && !request.round,
    retry: (count, error) => "status" in error && error.status === 425 && count < 4,
  });
  const round = request?.round ?? lookup.data?.rounds[0];
  useEffect(() => {
    if (!request || !round || !history.data || !visibleHistory) return;
    const node = feed.current;
    if (!node) return;
    const matches = (event: EventRow) => event.run_id === round.id
      && (round.active || round.offset == null || event.sourceOffset === round.offset);
    const visible = visibleHistory.events.some(matches);
    if (historyBefore && (round.active || (!visible && reader.liveWindow?.events.some(matches)))) {
      setRoundJump({ ...request, instant: true });
      reader.setHistoryBefore(0);
      return;
    }
    if (!visible && round.before && historyBefore !== round.before) {
      setRoundJump({ ...request, instant: true });
      reader.setHistoryBefore(round.before);
      return;
    }
    const frame = requestAnimationFrame(() => {
      const items = [...node.querySelectorAll<HTMLElement>('[data-history-run="' + CSS.escape(round.id) + '"]')]
        .filter(item => item.getClientRects().length);
      const anchor = round.active
        ? items.at(-1)
        : (round.offset != null ? items.find(item => item.dataset.historyOffset === String(round.offset)) : undefined)
          ?? items.at(-1);
      if (anchor) {
        const distance = anchor.getBoundingClientRect().top - node.getBoundingClientRect().top - 22;
        const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
        const minimal = document.documentElement.dataset.interfaceMode === "minimal";
        scroll.jumpTo(node.scrollTop + distance, !minimal && !reduced && !request.instant && Math.abs(distance) < node.clientHeight);
        clearLanding();
        if (!reduced) {
          anchor.dataset.historyLanded = "true";
          landed.current = {
            node: anchor,
            timer: window.setTimeout(() => {
              delete anchor.dataset.historyLanded;
              landed.current = undefined;
            }, 700),
          };
        }
      } else if (round.active) {
        scroll.toLatest(true);
      } else {
        showError("此轮尚未记录可定位正文。");
      }
      setRoundJump(undefined);
    });
    return () => cancelAnimationFrame(frame);
  }, [request, round, history.data, visibleHistory, historyBefore]);
  useEffect(() => {
    if (request && lookup.error) {
      showError(lookup.error.message);
      setRoundJump(undefined);
    }
  }, [request, lookup.error]);
  useEffect(() => {
    if (request && round?.before === historyBefore && reader.past.error) {
      showError(reader.past.error.message);
      setRoundJump(undefined);
    }
  }, [request, round, historyBefore, reader.past.error]);

  function toLatest(cancelJump = false, smooth = false) {
    if (cancelJump) setRoundJump(undefined);
    if (historyBefore) {
      latestRequested.current = true;
      reader.setHistoryBefore(0);
    } else {
      scroll.toLatest(smooth);
    }
  }

  return {
    menuOpen: menuOwner === selected,
    openMenu: () => setMenuOwner(selected),
    closeMenu: () => setMenuOwner(""),
    reset: () => {
      setMenuOwner("");
      setRoundJump(undefined);
      latestRequested.current = false;
    },
    jumpToRound: (owner: string, id: string, round?: HistoryRound) => setRoundJump({ owner, id, round }),
    toLatest,
  };
}
