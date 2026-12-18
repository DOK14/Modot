// 管理会话视口的底部跟随与历史阅读锚点，在流式输出和异步布局中保持阅读位置。
// 主要引用方包括 `AgentHome.tsx`。

import { useCallback, useLayoutEffect, useRef, useState, type RefObject } from "react";

// 两个阅读锚点都按事件顺序排列。折叠的工具步骤没有布局框，不参与定位。
export function firstReadingRow(feed: HTMLElement, selector: string, top: number, previous?: HTMLElement) {
  // 同一长段内滚动时，上一行仍跨过视口顶线就不必重新遍历整页。
  // 翻页、折叠或切换会话后，按当前布局重新找锚点。
  if (previous && feed.contains(previous) && previous.matches(selector)) {
    const bounds = previous.getBoundingClientRect();
    if (bounds.top <= top + 8 && bounds.bottom > top + 8) return previous;
  }
  const rows = feed.querySelectorAll<HTMLElement>(selector);
  let start = 0, end = rows.length;
  let found: HTMLElement | undefined;
  while (start < end) {
    const mid = (start + end) >>> 1;
    let i = mid;
    while (i < end && !rows[i].getClientRects().length) i++;
    if (i === end) {
      end = mid;
    } else if (rows[i].getBoundingClientRect().bottom <= top + 8) {
      start = i + 1;
    } else {
      found = rows[i];
      end = mid;
    }
  }
  return found;
}

// 思考框内还有内容时，不要翻动外层历史或取消正文跟随。
export function scrollingThought(event: WheelEvent) {
  const box = event.target instanceof Element && event.target.closest<HTMLElement>(".thought-block");
  return !!box && (event.deltaY < 0 ? box.scrollTop > 0 : box.scrollTop + box.clientHeight < box.scrollHeight - 1);
}

/** Follow new output only while the reader stays at the bottom. */
export function useConversationScroll(
  element: RefObject<HTMLElement | null>, owner: string, revision: string, paused = false, live = true,
) {
  const positions = useRef(new Map<string, { top: number; following: boolean }>());
  const following = useRef(true);
  const navigating = useRef(false);
  const followedTop = useRef<number | null>(null);
  const viewport = useRef<{ parent: HTMLElement | null; width: number } | null>(null);
  const viewportActions = useRef<{ restore: () => void; rememberPosition: (top: number) => void } | null>(null);
  const pendingRestore = useRef<number | null>(null);
  const ownerChanged=useRef(false);
  const smoothGlide = useRef<{ raf: number; lastAt: number; explicit: boolean } | null>(null);
  const smoothUntil = useRef(0);
  const suspended = useRef(paused);
  suspended.current = paused;
  const liveView = useRef(live);
  liveView.current = live;
  const [hasNew, setHasNew] = useState(false);
  const [awayFromBottom, setAwayFromBottom] = useState(false);

  function syncAway(el: HTMLElement) {
    if (el.offsetParent === null) return;
    if (!liveView.current) {
      setAwayFromBottom(true);
      return;
    }
    if (smoothGlide.current) {
      setAwayFromBottom(false);
      return;
    }
    const distance = Math.max(0, el.scrollHeight - el.clientHeight - el.scrollTop);
    setAwayFromBottom(prev => (prev ? distance > 32 : distance > 96));
  }

  function cancelGlide() {
    if (smoothGlide.current) {
      window.cancelAnimationFrame(smoothGlide.current.raf);
      smoothGlide.current = null;
    }
  }

  function allowSmoothScroll() {
    if (typeof window === "undefined" || typeof document === "undefined") return false;
    if (document.hidden) return false;
    if (document.documentElement.dataset.interfaceMode === "minimal") return false;
    return !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  function glideToBottom(el: HTMLElement, explicit = false) {
    const target = Math.max(0, el.scrollHeight - el.clientHeight);
    const diff = target - el.scrollTop;
    if (!allowSmoothScroll() || diff <= 1.5 || (!explicit && diff > Math.max(420, el.clientHeight * 1.4))) {
      cancelGlide();
      followedTop.current = target;
      el.scrollTop = el.scrollHeight;
      followedTop.current = el.scrollTop;
      setAwayFromBottom(false);
      return;
    }
    followedTop.current = el.scrollTop;
    if (smoothGlide.current) {
      if (explicit) smoothGlide.current.explicit = true;
      return;
    }
    const step = (now: number) => {
      const active = smoothGlide.current;
      if (!active) return;
      if (!following.current || suspended.current || !liveView.current || el.offsetParent === null) {
        cancelGlide();
        syncAway(el);
        return;
      }
      const currentTarget = Math.max(0, el.scrollHeight - el.clientHeight);
      const remaining = currentTarget - el.scrollTop;
      if (remaining <= 1) {
        followedTop.current = currentTarget;
        el.scrollTop = currentTarget;
        followedTop.current = el.scrollTop;
        setAwayFromBottom(false);
        cancelGlide();
        return;
      }
      const rawDt = now - active.lastAt;
      active.lastAt = now;
      if (rawDt >= 250) {
        followedTop.current = currentTarget;
        el.scrollTop = currentTarget;
        followedTop.current = el.scrollTop;
        setAwayFromBottom(false);
        cancelGlide();
        return;
      }
      const dt = Math.max(8, Math.min(250, rawDt));
      const tau = active.explicit ? 55 : 90;
      const alpha = 1 - Math.exp(-dt / tau);
      const nextTop = Math.min(currentTarget, el.scrollTop + Math.max(1.5, remaining * alpha));
      followedTop.current = nextTop;
      el.scrollTop = nextTop;
      followedTop.current = el.scrollTop;
      if (currentTarget - el.scrollTop <= 1) {
        followedTop.current = currentTarget;
        el.scrollTop = currentTarget;
        followedTop.current = el.scrollTop;
        setAwayFromBottom(false);
        cancelGlide();
        return;
      }
      active.raf = window.requestAnimationFrame(step);
    };
    const now = performance.now();
    smoothGlide.current = { raf: window.requestAnimationFrame(step), lastAt: now, explicit };
  }
  // 挂载位置改变时即使视口尺寸相同，浏览器也可能丢弃滚动位置。
  const viewportMoved = useCallback(() => {
    viewport.current = null;
    viewportActions.current?.restore();
  }, []);
  useLayoutEffect(()=>{
    if (!paused) return;
    const node=element.current;
    // 设置打开时视口可能被移回隐藏的对话页，恢复后要重新定位。
    viewport.current = null;
    if (node && node.offsetParent !== null)
      following.current = liveView.current && node.scrollHeight - node.scrollTop - node.clientHeight < 32;
  },[paused,element]);
  function updateViewport(el: HTMLElement) {
    const parent = el.parentElement, width = el.clientWidth;
    if (viewport.current?.parent === parent && viewport.current.width === width) return false;
    viewport.current = { parent, width };
    followedTop.current = null;
    return true;
  }
  // 跟随前先检测用户是否已主动上翻，避免异步渲染把视野拉回底部。
  function followOutput(el:HTMLElement) {
    if (!liveView.current) return;
    // 重新挂载和改变栏宽都可能重置 scrollTop，不能用上个布局的位置判断用户滚动。
    const viewportChanged = updateViewport(el);
    const prior = followedTop.current;
    const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
    const exitingStage =
      !!el.querySelector('[data-modot-run-stage-exiting="true"], [data-interjection-phase], details[data-folding]') ||
      performance.now() - Number(el.dataset.modotStageCollapsedAt || 0) < 260;
    const minorCollapseShift =
      exitingStage && prior !== null && prior - el.scrollTop <= 120;
    // A resize or streaming mutation can run before the next scroll event.
    // Ignore minor height clamps caused by an active SmoothRunStage dissolve directly above live prose.
    if (!minorCollapseShift && prior !== null && el.scrollTop < prior - 2 && maxScroll >= prior - 2) {
      cancelGlide();
      following.current = false;
      viewportActions.current?.rememberPosition(el.scrollTop);
      return;
    }
    const target = maxScroll;
    const diff = target - el.scrollTop;
    const preferSmooth =
      !viewportChanged &&
      !ownerChanged.current &&
      allowSmoothScroll() &&
      diff > 1.5 &&
      (performance.now() < smoothUntil.current || diff <= 360);
    if (preferSmooth) {
      glideToBottom(el);
      return;
    }
    cancelGlide();
    el.scrollTop=el.scrollHeight;
    followedTop.current=el.scrollTop;
  }
  useLayoutEffect(() => {
    const el = element.current;
    if (!el) return;
    const position=positions.current.get(owner);
    following.current=position?.following??true;
    navigating.current=false;
    followedTop.current=null;
    cancelGlide();
    smoothUntil.current = 0;
    pendingRestore.current=position&&!position.following?position.top:null;
    ownerChanged.current=true;setHasNew(false);setAwayFromBottom(false);
    let anchor:{node:HTMLElement; offset:number}|undefined;
    // 保存当前视口第一条有效事件和相对位置，用于内容高度变化后还原。
    function rememberAnchor(){
      const top=el!.getBoundingClientRect().top;
      const node=firstReadingRow(el!,"[data-conversation-item-id]",top,anchor?.node);
      anchor=node?{node,offset:node.getBoundingClientRect().top-top}:undefined;
    }
    function restoreViewport() {
      if (!el || !updateViewport(el) || el.offsetParent === null) return false;
      if (!following.current && pendingRestore.current === null &&
          anchor && el.contains(anchor.node) && anchor.node.getClientRects().length) {
        const bounds = anchor.node.getBoundingClientRect();
        // 重排后至少让锚点留在可读区域内。
        const offset = Math.max(anchor.offset, 9 - bounds.height);
        el.scrollTop += bounds.top - el.getBoundingClientRect().top - offset;
        rememberAnchor();
      }
      return true;
    }
    function rememberPosition(top: number) {
      if (following.current) followedTop.current = top;
      else {
        followedTop.current = null;
        rememberAnchor();
      }
      positions.current.delete(owner);
      positions.current.set(owner, { top, following: following.current });
      while (positions.current.size > 32) positions.current.delete(positions.current.keys().next().value!);
    }
    // 在实际可见且历史页挂载完成后记录阅读位置，暂时的加载布局不覆盖原锚点。
    function onScroll() {
      if (suspended.current) return;
      if (restoreViewport()) { follow(); return; }
      if (!el || el.offsetParent === null) return;
      // Async history may temporarily clamp scrollTop to zero. Preserve the
      // old anchor until that page has actually mounted, rather than saving
      // this loading state as the user's new reading position.
      if(pendingRestore.current!==null)return;
      const top = el.scrollTop;
      const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
      if (following.current && followedTop.current !== null && maxScroll < followedTop.current) {
        // 顶部折叠或光学眼溶出导致内容回缩时，浏览器自动钳制 scrollTop；同步基线，不误判为用户上翻。
        followedTop.current = maxScroll;
      }
      const exitingStage =
        !!el.querySelector('[data-modot-run-stage-exiting="true"], [data-interjection-phase], details[data-folding]') ||
        performance.now() - Number(el.dataset.modotStageCollapsedAt || 0) < 260;
      const minorCollapseShift =
        exitingStage && followedTop.current !== null && followedTop.current - top <= 120;
      if (smoothGlide.current && followedTop.current !== null && top < followedTop.current - 2 && !minorCollapseShift) {
        cancelGlide();
      }
      // A programmatic scroll event can arrive after streamed text has grown again.
      const glidingProgrammatically =
        !!smoothGlide.current && followedTop.current !== null && (Math.abs(top - followedTop.current) <= 4 || minorCollapseShift);
      const stillAtFollowedTop =
        following.current &&
        ((followedTop.current !== null && Math.abs(top - followedTop.current) <= 2) || glidingProgrammatically);
      following.current = liveView.current && !navigating.current && (stillAtFollowedTop || maxScroll - top < 32);
      rememberPosition(top);
      syncAway(el);
      if (following.current) setHasNew(false);
    }
    // 从渲染变更恢复底部跟随或用户阅读锚点。
    const follow = () => {
      if (suspended.current) return;
      restoreViewport();
      if (el.offsetParent === null) return;
      if(pendingRestore.current!==null){
        const top=pendingRestore.current;
        el.scrollTop=top;
        if(el.scrollHeight-el.clientHeight>=top)pendingRestore.current=null;
        return;
      }
      const selected = window.getSelection();
      const readingSelection = !!selected?.toString() && !!selected.anchorNode && el.contains(selected.anchorNode);
      if (following.current && !readingSelection)
        followOutput(el);
      syncAway(el);
    };
    viewportActions.current = { restore: follow, rememberPosition };
    const layout = new ResizeObserver(follow);
    layout.observe(el);
    const resize = new ResizeObserver(follow);
    // 监听对话行高的异步变化，让渐进渲染与阅读位置协调。
    const watchChildren = () => {
      resize.disconnect();
      for (const child of el.children) resize.observe(child);
      follow();
    };
    const mutation = new MutationObserver(watchChildren);
    // The reading column resize already covers text and expanded details.
    // Reattach only if a direct child is replaced.
    mutation.observe(el, { childList: true });
    watchChildren();
    if(!following.current)rememberAnchor();
    const releaseRestore=()=>{cancelGlide();pendingRestore.current=null;navigating.current=false;};
    const onWheel=(event:WheelEvent)=>{
      if(scrollingThought(event))return;
      releaseRestore();
      if(event.deltaY<0){following.current=false;followedTop.current=null;}
    };
    const onKeyDown = (event: KeyboardEvent) => {
      releaseRestore();
      if (["ArrowUp", "PageUp", "Home"].includes(event.key)) {
        following.current = false;
        followedTop.current = null;
      }
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    el.addEventListener('wheel',onWheel,{passive:true});el.addEventListener('touchstart',releaseRestore,{passive:true});el.addEventListener('keydown',onKeyDown);
    el.addEventListener('pointerdown',releaseRestore,{passive:true});
    return () => {
      cancelGlide();
      viewportActions.current = null;
      el.removeEventListener("scroll", onScroll);
      el.removeEventListener('wheel', onWheel);
      el.removeEventListener('touchstart', releaseRestore);
      el.removeEventListener('keydown', onKeyDown);
      el.removeEventListener('pointerdown', releaseRestore);
      layout.disconnect();
      resize.disconnect();
      mutation.disconnect();
    };
  }, [owner, element]);
  useLayoutEffect(() => {
    const el = element.current;
    if (!el || el.offsetParent === null || suspended.current) return;
    if(ownerChanged.current){ownerChanged.current=false;return;}
    if(pendingRestore.current!==null)return;
    const selection = window.getSelection();
    const selecting = !!selection?.toString() && !!selection.anchorNode && el.contains(selection.anchorNode);
    if (following.current && !selecting) followOutput(el);
    if (!following.current || selecting) setHasNew(true);
  }, [owner, revision, element]);
  return { hasNew, awayFromBottom, viewportMoved, jumpTo:(top:number,smooth:boolean)=>{
    cancelGlide();
    pendingRestore.current=null;navigating.current=true;following.current=false;
    element.current?.scrollTo({top,behavior:smooth?"smooth":"instant"});
  // 用户显式返回最新或发送新消息时恢复跟随；正常模式下可平滑滚底，极简/减弱动效则即刻定位。
  }, toLatest: (smooth = false) => {
    const el = element.current;
    pendingRestore.current=null;
    navigating.current=false;
    following.current = true;
    setHasNew(false);
    setAwayFromBottom(false);
    if (!el) return;
    followedTop.current = el.scrollTop;
    if (smooth && allowSmoothScroll()) {
      smoothUntil.current = performance.now() + 480;
      glideToBottom(el, true);
    } else {
      cancelGlide();
      smoothUntil.current = 0;
      followedTop.current = Math.max(0, el.scrollHeight - el.clientHeight);
      el.scrollTop = el.scrollHeight;
      followedTop.current = el.scrollTop;
    }
  }};
}
