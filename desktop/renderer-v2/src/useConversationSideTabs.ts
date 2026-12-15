// 按会话管理右侧页签，临时链接页只在当前窗口生命周期内保留。
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { loadJSON, saveJSON } from "./client";
import { emptySideState, type SideState, type SideTab } from "./ConversationSideTabs";
import type { ResourceSidePage } from "./ResourceLinks";

const storageKey = "conversation-side-tabs";

export function useConversationSideTabs(
  selected: string,
  linkPages: readonly ResourceSidePage[],
  onCloseLinkPage: (id: string) => void,
) {
  const [sideStates, setSideStates] = useState<Record<string, SideState>>(() => loadJSON(storageKey, {}));
  const openedLinkPages = useRef(new Map<string,ResourceSidePage>());
  const side = (selected ? sideStates[selected] : undefined) ?? emptySideState;
  const visibleTab = side.collapsed ? undefined : side.active;

  useEffect(() => {
    saveJSON(storageKey, Object.fromEntries(Object.entries(sideStates).map(([owner, state]) => {
      const tabs = state.tabs.filter(tab => !tab.startsWith("link:"));
      return [owner, { ...state, tabs, active: state.active?.startsWith("link:") ? tabs.at(-1) : state.active }];
    })));
  }, [sideStates]);

  useLayoutEffect(() => {
    const added = linkPages.filter(page => openedLinkPages.current.get(page.id)!==page);
    openedLinkPages.current = new Map(linkPages.map(page => [page.id,page]));
    if (!added.length) return;
    setSideStates(old => {
      const next = { ...old };
      for (const page of added) {
        const state = next[page.owner] ?? emptySideState;
        const tab: SideTab = `link:${page.id}`;
        const tabs = [...state.tabs.filter(item => item !== "start" && item !== tab), tab];
        next[page.owner] = { tabs, active: tab, collapsed: false };
      }
      return next;
    });
  }, [linkPages]);

  function updateSide(update: (state: SideState) => SideState) {
    if (!selected) return;
    setSideStates(old => ({ ...old, [selected]: update(old[selected] ?? emptySideState) }));
  }

  const showTabFor = useCallback((owner: string, tab: SideTab) => {
    if (!owner) return;
    setSideStates(old => {
      const state = old[owner] ?? emptySideState;
      const tabs = tab === "start" ? state.tabs : state.tabs.filter(item => item !== "start");
      return { ...old, [owner]: { tabs: tabs.includes(tab) ? tabs : [...tabs, tab], active: tab, collapsed: false } };
    });
  }, []);

  function showTab(tab: SideTab) {
    showTabFor(selected, tab);
  }

  function closeSideTab(tab: SideTab) {
    if (tab.startsWith("link:")) onCloseLinkPage(tab.slice(5));
    updateSide(state => {
      const tabs = state.tabs.filter(item => item !== tab);
      if (!tabs.length && tab !== "start") return { tabs: ["start"], active: "start", collapsed: false };
      return { ...state, tabs, active: state.active === tab ? tabs.at(-1) : state.active };
    });
  }

  function toggleCollapsed() {
    updateSide(state => ({ ...state, collapsed: !state.collapsed }));
  }

  return { sideStates, side, visibleTab, updateSide, showTab, showTabFor, closeSideTab, toggleCollapsed };
}
