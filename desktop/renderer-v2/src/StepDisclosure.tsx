import {useLayoutEffect,useRef,useState,type ReactNode} from "react";
import {useApplicationSettings} from "./ApplicationSettings";

/** Keep the native disclosure open just long enough to paint its exit. */
export function StepDisclosure({open,onOpen,summary,children,className,live,foldOnMount=false,interactive=true}:{
  open:boolean;onOpen:(open:boolean)=>void;summary:ReactNode;children:(present:boolean)=>ReactNode;
  className:string;live?:boolean;foldOnMount?:boolean;interactive?:boolean;
}) {
  const {reducedMotion:systemReducedMotion,preferences}=useApplicationSettings();
  const reducedMotion=systemReducedMotion||preferences.interfaceMode==="minimal";
  const [retained,setRetained]=useState(interactive&&(open||foldOnMount&&!reducedMotion));
  const root=useRef<HTMLDetailsElement>(null);
  const previous=useRef(retained);
  const motion=useRef<Animation[]>([]);
  const motionTimeout=useRef<number|undefined>(undefined);
  function cancelMotion() {
    window.clearTimeout(motionTimeout.current);
    motionTimeout.current=undefined;
    for(const animation of motion.current)animation.cancel();
    motion.current=[];
  }
  const effectiveOpen=interactive&&open;
  const present=interactive&&(open||retained);
  useLayoutEffect(()=>{
    const el=root.current;
    if(!el)return;
    if(!interactive){
      cancelMotion();
      delete el.dataset.folding;
      el.open=false;
      previous.current=false;
      setRetained(false);
      return;
    }
    if(previous.current===effectiveOpen&&!motion.current.length)return;
    previous.current=effectiveOpen;
    const label=el.firstElementChild as HTMLElement;
    const content=label.nextElementSibling as HTMLElement | null;
    if(!content){
      setRetained(effectiveOpen);
      return;
    }
    // 直接使用原生展开状态，不为取消掉的动画读取两次布局。
    if(reducedMotion||matchMedia("(prefers-reduced-motion: reduce)").matches){
      cancelMotion();
      content.inert=!effectiveOpen;
      delete el.dataset.folding;
      setRetained(effectiveOpen);
      return;
    }
    const reversing=motion.current.length>0;
    const closed=label.offsetHeight;
    const from=effectiveOpen&&!reversing?closed:el.getBoundingClientRect().height;
    const opacity=reversing?Number(getComputedStyle(content).opacity):effectiveOpen?0:1;
    cancelMotion();
    content.inert=!effectiveOpen;
    const to=effectiveOpen?el.getBoundingClientRect().height:closed;
    el.dataset.folding="";
    setRetained(true);
    const duration = foldOnMount && !effectiveOpen ? 260 : 200;
    const size=el.animate([{height:from+"px"},{height:to+"px"}],
      {duration,easing:"cubic-bezier(0.22, 1, 0.36, 1)",fill:"both"});
    const fade=content.animate([{opacity},{opacity:effectiveOpen?1:0}],{duration:Math.round(duration * 0.8),easing:"ease-out",fill:"both"});
    motion.current=[size,fade];
    const settle=()=>{
      if(motion.current[0]!==size)return;
      // Close natively before clearing the animated height to avoid a one-frame rebound.
      el.open=effectiveOpen;
      if (!effectiveOpen) {
        const feed = el.closest("#feed") as HTMLElement | null;
        if (feed) feed.dataset.modotStageCollapsedAt = String(performance.now());
      }
      delete el.dataset.folding;
      cancelMotion();setRetained(effectiveOpen);
    };
    // Electron can stop advancing the animation when the window is occluded.
    motionTimeout.current=window.setTimeout(settle,duration+90);
    void size.finished.then(settle,()=>{});
  },[effectiveOpen,interactive,reducedMotion]);
  useLayoutEffect(()=>cancelMotion,[]);
  return <details className={className} ref={root} open={present} data-expanded={effectiveOpen}
    data-static-anchor={!interactive||undefined}
    data-live-step={live||undefined} onClick={e=>{
      const target=e.target as Element;
      if(target.closest("summary")!==root.current?.firstElementChild||target.closest("button,a,input,select"))return;
      e.preventDefault();
      if(interactive)onOpen(!effectiveOpen);
    }} onToggle={e=>{
      if(e.target===e.currentTarget&&interactive&&e.currentTarget.open!==present)onOpen(e.currentTarget.open);
    }}>
    {summary}{children(present)}
  </details>;
}
