// 把正在生成的消息按显示帧节奏平滑显现为可读正文，防高速流卡顿且收尾不跳动。
// 主要引用方包括 `ConversationTimeline.tsx`。

import {memo,useEffect,useLayoutEffect,useMemo,useRef,useState} from "react";
import {Message} from "./Panels";
import {useApplicationSettings} from "./ApplicationSettings";
import {draftMarkdownPrefix,planDraftMarkdown} from "./streamingMarkdown";
import {proseFadeDuration} from "./draftFade";

const graphemes = new Intl.Segmenter();

function advanceByGraphemes(source: string, from: number, limit: number, count: number): number {
  if (from >= limit) return limit;
  // Back up slightly to stay aligned with any extended grapheme cluster boundary.
  const back = Math.max(0, from - 16);
  const sampleEnd = Math.min(limit, from + Math.max(count * 8, 64));
  const slice = source.slice(back, sampleEnd);
  let target = from;
  let steps = 0;
  for (const part of graphemes.segment(slice)) {
    const end = back + part.index + part.segment.length;
    if (end <= from) continue;
    target = end;
    steps += 1;
    if (steps >= count || target >= limit) break;
  }
  return Math.min(limit, Math.max(target, from + 1));
}

// Original display preference: reveal received text smoothly, or paint each
// received block directly. Neither option hides a live response until final.
export const StreamingMessage = memo(function StreamingMessage({text,streaming,reveal=false,reasoning=false,immediate=false,settle=false,visibleUntil,onEvidence,onRevealed}:{text:string;streaming:boolean;reveal?:boolean;reasoning?:boolean;immediate?:boolean;settle?:boolean;visibleUntil?:number;onEvidence?:(id:string)=>void;onRevealed?:()=>void}){
  const {display,reducedMotion,preferences}=useApplicationSettings();
  const minimal=preferences.interfaceMode==="minimal";
  const typeOutput=!reducedMotion&&(reasoning||display.output==='type');
  const wasStreaming=useRef(streaming);
  if(streaming)wasStreaming.current=true;
  const [through,setThrough]=useState(()=>!immediate&&(streaming||reveal)&&typeOutput?0:text.length);
  const cursor=useRef(through);
  const typed=useRef(false);
  // A final say event can arrive before the previous chunk has finished
  // revealing. Keep the same message animating through its final text.
  const animate=!immediate&&typeOutput&&(streaming||reveal||(wasStreaming.current&&through<text.length));
  if(animate)typed.current=true;
  const clipped = visibleUntil !== undefined && visibleUntil < text.length;
  const complete = !clipped && (!animate || through >= text.length);
  const reportsReveal = !!onRevealed;
  const pending = streaming || !complete || (animate && reportsReveal);
  const markdown = useMemo(() => pending ? planDraftMarkdown(text, streaming) : undefined, [pending, streaming, text]);
  const available = Math.min(markdown?.available ?? text.length, visibleUntil ?? text.length);

  const textRef = useRef(text);
  const availableRef = useRef(available);
  const settleRef = useRef(settle);
  const animateRef = useRef(animate);
  const reasoningRef = useRef(reasoning);
  const minimalRef = useRef(minimal);
  const carryRef = useRef(0);
  const runningLoop = useRef(false);
  const frameHandle = useRef<number | null>(null);
  const timerHandle = useRef<number | null>(null);
  const lastFrameAt = useRef(0);

  textRef.current = text;
  availableRef.current = available;
  settleRef.current = settle;
  animateRef.current = animate;
  reasoningRef.current = reasoning;
  minimalRef.current = minimal;

  const revealCallback = useRef(onRevealed);
  useLayoutEffect(() => { revealCallback.current = onRevealed; }, [onRevealed]);

  useEffect(() => {
    // Wait for a closed source and the last glyph fade. Incoming events in
    // neighbouring rows can refresh the callback while the fade is running.
    if (!complete || streaming || !reportsReveal) return;
    const notify = revealCallback.current;
    if (!animate || minimal) { notify?.(); return; }
    const fade = window.setTimeout(() => notify?.(), proseFadeDuration + 5);
    return () => window.clearTimeout(fade);
  }, [complete, animate, streaming, reportsReveal, text, minimal]);

  // Continuous frame-paced loop: incoming chunks update refs without restarting timers.
  useEffect(() => {
    if (!animate || complete || cursor.current >= available) return;
    if (runningLoop.current) return;
    runningLoop.current = true;
    lastFrameAt.current = performance.now();

    function stop() {
      runningLoop.current = false;
      if (frameHandle.current !== null) {
        window.cancelAnimationFrame(frameHandle.current);
        frameHandle.current = null;
      }
      if (timerHandle.current !== null) {
        window.clearTimeout(timerHandle.current);
        timerHandle.current = null;
      }
    }

    function schedule() {
      if (!runningLoop.current) return;
      // 极简仍按用户选择逐字或整段显示。合并相邻帧的字形推进，
      // 保持按实际时间追赶积压，避免为每个字重排 Markdown。
      if (document.hidden || minimal) {
        timerHandle.current = window.setTimeout(() => {
          timerHandle.current = null;
          tick(performance.now());
        }, minimal ? 50 : 32);
      } else {
        frameHandle.current = window.requestAnimationFrame(now => {
          frameHandle.current = null;
          tick(now);
        });
      }
    }

    function tick(now: number) {
      if (!runningLoop.current) return;
      if (!animateRef.current) {
        stop();
        return;
      }
      const limit = availableRef.current;
      const src = textRef.current;
      if (cursor.current >= limit) {
        stop();
        return;
      }
      const dt = Math.max(8, Math.min(250, now - lastFrameAt.current || 16));
      lastFrameAt.current = now;
      const backlog = limit - cursor.current;
      let step: number;
      if (!reasoningRef.current && !minimalRef.current && !document.hidden && src.length <= 4000 && backlog <= 600) {
        // 正式正文采用从容的阅读流速（正常 ~20-30 字/秒起步，常规答复 3-5 秒平滑流完），
        // 给用户反应与浅读空间；遇到数千字超大块重放或巨型文本时切回快速收敛，避免重排拖慢体验。
        const ratePerSec = settleRef.current
          ? 24 + backlog * 0.4
          : 20 + backlog * 0.3;
        carryRef.current += (ratePerSec * dt) / 1000;
        const whole = Math.floor(carryRef.current);
        if (whole < 1) {
          schedule();
          return;
        }
        carryRef.current -= whole;
        step = whole;
      } else {
        carryRef.current = 0;
        step = Math.max(1, Math.ceil((backlog / (settleRef.current ? 14 : 22)) * (dt / 16)));
      }
      const next = advanceByGraphemes(src, cursor.current, limit, step);
      cursor.current = next;
      setThrough(next);
      if (next >= limit) {
        carryRef.current = 0;
        stop();
      } else {
        schedule();
      }
    }

    schedule();
  }, [animate, available, complete]);

  useEffect(() => () => {
    runningLoop.current = false;
    if (frameHandle.current !== null) window.cancelAnimationFrame(frameHandle.current);
    if (timerHandle.current !== null) window.clearTimeout(timerHandle.current);
  }, []);

  useEffect(()=>{
    if(!animate){
      carryRef.current=0;
      cursor.current=available;
      setThrough(available);
    }
  },[animate,available]);
  const fade=!minimal&&typeOutput&&typed.current&&(streaming||animate);
  const draft=markdown?draftMarkdownPrefix(text,animate?Math.min(through,available):available,markdown):{text,suffix:""};
  const showCaret = !reasoning && (streaming || (animate && through < available));
  return <Message text={draft.text} markdownSuffix={draft.suffix} streaming={pending} fade={fade} liveCaret={showCaret} onEvidence={onEvidence}/>;
});
