// 处理证据图片查看时的滚轮缩放、平移、无边框悬浮大图与视图重置。
// 主要引用方包括 `ConversationImageCard.tsx`、`ImageArtifactTab.tsx`、`MermaidDiagram.tsx` 和 `ComposerInputs.tsx`。
import {useEffect,useLayoutEffect,useRef,useState,type ReactNode} from 'react';
import {UiIcon} from './UiIcon';
import {useUiLanguage} from './UiLanguage';
import {captureDialogReturn} from './useDialogFocus';
import './image-viewer.css';

type ZoomAnchor = { imgX: number; imgY: number; viewX: number; viewY: number };

/** 无边框全视口悬浮图层的原生 top-layer dialog，聚焦恢复、Esc 退出与点击空白区关闭统一在此维护。 */
export function FloatingImageDialog({
  label,
  className,
  onClose,
  children,
}: {
  label: string;
  className?: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const restore = captureDialogReturn();
    if (!dialog.open) dialog.showModal();
    return () => {
      if (dialog.open) dialog.close();
      restore();
    };
  }, []);
  return (
    <dialog
      ref={dialogRef}
      className={className ? `${className} is-floating-viewer` : "image-lightbox-dialog is-floating-viewer"}
      data-image-lightbox
      data-floating-image-viewer
      aria-label={label}
      onCancel={event => { event.stopPropagation(); }}
      onClose={onClose}
      onClick={event => {
        if (event.target === event.currentTarget) event.currentTarget.close();
      }}
    >
      {children}
    </dialog>
  );
}

/** 悬浮查看器在加载中或出错时显示的轻量居中提示与底部关闭浮栏。 */
export function FloatingImageFallback({
  message,
  tone = "status",
  closeLabel,
  extraActions,
  onClose,
}: {
  message: string;
  tone?: "status" | "alert";
  closeLabel?: string;
  extraActions?: ReactNode;
  onClose: () => void;
}) {
  const { t } = useUiLanguage();
  return (
    <section
      className="image-reader is-lightbox is-floating is-fallback"
      aria-label="原图阅读"
      onClick={event => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="image-floating-fallback-body" onClick={event => {
        if (event.target === event.currentTarget) onClose();
      }}>
        <p className="image-floating-message" role={tone}>{message}</p>
      </div>
      <div className="image-floating-dock-shell">
        <div className="image-floating-dock" data-image-floating-dock>
          <div className="image-view-controls" role="group" aria-label="图像阅读控制">
            {extraActions}
            <button type="button" className="image-floating-close" onClick={onClose}>
              <UiIcon name="close" size="sm" />{closeLabel || t("关闭")}
            </button>
          </div>
        </div>
      </div>
    </section>
  );
}

/** Reading controls consume an already-authorized image; they never fetch it. */
export function ImageViewport({
  src,
  name,
  allowPopout = true,
  variant = "inline",
  onClose,
  closeLabel,
  extraActions,
  statusNote,
  onError,
}: {
  src: string;
  name: string;
  allowPopout?: boolean;
  variant?: "inline" | "floating";
  onClose?: () => void;
  closeLabel?: string;
  extraActions?: ReactNode;
  statusNote?: string;
  onError?: () => void;
}) {
  const {t}=useUiLanguage();
  const isFloating = variant === "floating";
  const viewport=useRef<HTMLDivElement>(null);
  const [natural,setNatural]=useState({width:0,height:0}),[box,setBox]=useState({width:0,height:0});
  const [mode,setMode]=useState<'fit'|'manual'>('fit'),[manual,setManual]=useState(1),[failed,setFailed]=useState(false),[dragging,setDragging]=useState(false);
  const [lightboxOpen,setLightboxOpen]=useState(false);
  const drag=useRef<{pointer:number;x:number;y:number;left:number;top:number;moved:boolean}|undefined>(undefined);
  const suppressBackdropClick=useRef(false);
  const anchor=useRef<ZoomAnchor|undefined>(undefined);
  useLayoutEffect(()=>{
    const el=viewport.current!;
    const measure=(width:number,height:number)=>setBox(old=>old.width===width&&old.height===height?old:{width,height});
    measure(el.clientWidth,el.clientHeight);
    // Integer client sizes can round up at browser zoom and create scrollbar loops.
    const observer=new ResizeObserver(([entry])=>measure(entry.contentRect.width,entry.contentRect.height));observer.observe(el);return()=>observer.disconnect();
  },[]);
  useEffect(()=>{
    setFailed(false);
    setNatural({width:0,height:0});
    setMode('fit');
  },[src]);
  const ready=natural.width>0&&natural.height>0&&box.width>0&&box.height>0;
  const fit=ready?Math.min(1,box.width/natural.width,box.height/natural.height):1;
  const minimum=Math.min(.1,fit),scale=mode==='fit'?fit:Math.max(minimum,Math.min(8,manual));
  const width=natural.width*scale,height=natural.height*scale;
  const liveState=useRef({ready,scale,minimum,box,width,height});
  liveState.current={ready,scale,minimum,box,width,height};

  useLayoutEffect(()=>{
    const el=viewport.current!;
    if(mode==='fit'){el.scrollLeft=0;el.scrollTop=0;anchor.current=undefined;}
    else if(anchor.current){
      const nextPadX=Math.max(0,(box.width-width)/2);
      const nextPadY=Math.max(0,(box.height-height)/2);
      el.scrollLeft=anchor.current.imgX*scale+nextPadX-anchor.current.viewX;
      el.scrollTop=anchor.current.imgY*scale+nextPadY-anchor.current.viewY;
      anchor.current=undefined;
    }
  },[scale,mode,box.width,box.height,width,height]);

  function zoom(value:number,viewX?:number,viewY?:number){
    const el=viewport.current!;
    const st=liveState.current;
    if(!st.ready)return;
    const vx=viewX??st.box.width/2;
    const vy=viewY??st.box.height/2;
    const padX=Math.max(0,(st.box.width-st.width)/2);
    const padY=Math.max(0,(st.box.height-st.height)/2);
    anchor.current={
      imgX:(el.scrollLeft+vx-padX)/st.scale,
      imgY:(el.scrollTop+vy-padY)/st.scale,
      viewX:vx,
      viewY:vy,
    };
    setManual(Math.max(st.minimum,Math.min(8,value)));
    setMode('manual');
  }

  // 直接滚轮缩放，按鼠标指针位置锚定缩放中心，同时阻止外层容器误滚动。
  useEffect(()=>{
    const el=viewport.current;
    if(!el)return;
    const onWheel=(event:WheelEvent)=>{
      const st=liveState.current;
      if(!st.ready)return;
      event.preventDefault();
      const delta=event.deltaMode===1?event.deltaY*28:event.deltaMode===2?event.deltaY*320:event.deltaY;
      const factor=Math.max(0.72,Math.min(1.38,Math.exp(-delta*0.0018)));
      const rect=el.getBoundingClientRect();
      zoom(st.scale*factor,event.clientX-rect.left,event.clientY-rect.top);
    };
    el.addEventListener('wheel',onWheel,{passive:false});
    return()=>el.removeEventListener('wheel',onWheel);
  },[]);

  function reset(){anchor.current=undefined;setMode('fit');if(viewport.current){viewport.current.scrollLeft=0;viewport.current.scrollTop=0;}}
  function endDrag(){
    if(drag.current?.moved)suppressBackdropClick.current=true;
    drag.current=undefined;
    setDragging(false);
  }

  const controls = (
    <div className="image-view-controls" role="group" aria-label="图像阅读控制">
      <button type="button" disabled={!ready} aria-pressed={mode==='fit'} onClick={reset}>{t("适应窗口")}</button>
      <button type="button" disabled={!ready} onClick={()=>zoom(1)}>100%</button>
      <button type="button" disabled={!ready||scale>=8} onClick={()=>zoom(scale*1.25)}>{t("放大")}</button>
      <button type="button" disabled={!ready||scale<=minimum} onClick={()=>zoom(scale/1.25)}>{t("缩小")}</button>
      <button type="button" disabled={!ready} onClick={reset}>{t("复位")}</button>
      {!isFloating && allowPopout && (
        <button type="button" className="image-popout-btn" data-image-popout disabled={!ready} onClick={()=>setLightboxOpen(true)}>
          <UiIcon name="open" size="sm"/>{t("浮窗查看")}
        </button>
      )}
      {isFloating && <span className="image-floating-divider" aria-hidden="true" />}
      <span role="status" aria-atomic="true">
        {ready
          ? isFloating
            ? `${(scale*100).toFixed(scale<.1?1:0)}%`
            : `${(scale*100).toFixed(scale<.1?1:0)}% · ${mode==='fit'?t('适应窗口'):t('手动缩放')}`
          : t('正在准备图像…')}
      </span>
      {isFloating && extraActions && <>
        <span className="image-floating-divider" aria-hidden="true" />
        {extraActions}
      </>}
      {isFloating && onClose && <>
        <span className="image-floating-divider" aria-hidden="true" />
        <button type="button" className="image-floating-close" onClick={onClose}>
          <UiIcon name="close" size="sm" />{closeLabel || t("关闭")}
        </button>
      </>}
    </div>
  );

  const stage = (
    <div ref={viewport} className={'image-viewport'+(dragging?' is-dragging':'')} role="region" aria-label="原图阅读区" tabIndex={0}
      onClick={event=>{
        if(!isFloating||!onClose)return;
        if(suppressBackdropClick.current){suppressBackdropClick.current=false;return;}
        if(event.target instanceof HTMLImageElement)return;
        onClose();
      }}
      onDoubleClick={event=>{
        if(!ready)return;
        if(isFloating&&!(event.target instanceof HTMLImageElement))return;
        if(!isFloating&&allowPopout)setLightboxOpen(true);
        else if(mode==='fit')zoom(1);
        else reset();
      }}
      onPointerDown={event=>{
        suppressBackdropClick.current=false;
        const el=event.currentTarget;if(event.button!==0||event.ctrlKey||event.metaKey||(el.scrollWidth<=el.clientWidth&&el.scrollHeight<=el.clientHeight))return;
        event.preventDefault();el.focus({preventScroll:true});el.setPointerCapture(event.pointerId);drag.current={pointer:event.pointerId,x:event.clientX,y:event.clientY,left:el.scrollLeft,top:el.scrollTop,moved:false};setDragging(true);
      }}
      onPointerMove={event=>{
        const start=drag.current;
        if(start?.pointer===event.pointerId){
          const dx=event.clientX-start.x,dy=event.clientY-start.y;
          if(Math.abs(dx)>=4||Math.abs(dy)>=4)start.moved=true;
          event.currentTarget.scrollLeft=start.left-dx;
          event.currentTarget.scrollTop=start.top-dy;
        }
      }}
      onPointerUp={event=>{endDrag();if(event.currentTarget.hasPointerCapture(event.pointerId))event.currentTarget.releasePointerCapture(event.pointerId);}}
      onPointerCancel={endDrag} onLostPointerCapture={endDrag}>
      <div className="image-viewport-stage" style={{width:mode==='fit'?'100%':width,height:mode==='fit'?'100%':height}}>
        <img src={src} alt={name} draggable={false} style={ready?{width,height}:undefined} onLoad={event=>{setFailed(false);setNatural({width:event.currentTarget.naturalWidth,height:event.currentTarget.naturalHeight});}} onError={()=>{setFailed(true);onError?.();}}/>
      </div>
    </div>
  );

  if (isFloating) {
    return (
      <section
        className="image-reader is-lightbox is-floating"
        aria-label="原图阅读"
        onClick={event => {
          if (onClose && event.target === event.currentTarget) onClose();
        }}
      >
        {failed && <p className="image-floating-message" role="alert">{t("无法显示这张图片。请关闭后重新打开。")}</p>}
        {stage}
        <div className="image-floating-dock-shell">
          <div className="image-floating-dock" data-image-floating-dock>
            {controls}
          </div>
          {(ready || statusNote) && (
            <small className="image-reader-hint image-floating-caption" role={statusNote ? "status" : undefined}>
              {statusNote || `${name ? `${name} · ` : ""}${natural.width} × ${natural.height} · ${t("滚轮缩放，放大后可拖动，双击切换 100%，点空白处或按 Esc 关闭")}`}
            </small>
          )}
        </div>
      </section>
    );
  }

  return <section className={'image-reader'+(allowPopout?'':' is-lightbox')} aria-label="原图阅读">
    {controls}
    {failed&&<p role="alert">{t("无法显示这张图片。请关闭后重新打开。")}</p>}
    {stage}
    {ready&&<small className="image-reader-hint">
      {natural.width} × {natural.height} · {allowPopout?t("滚轮缩放，放大后可拖动，双击或点「浮窗查看」查看大图。"):t("滚轮缩放，放大后可拖动，双击切换适应窗口 / 100%。")}
    </small>}
    {allowPopout&&lightboxOpen&&(
      <FloatingImageDialog label={name||t("浮窗查看原图")} onClose={()=>setLightboxOpen(false)}>
        <ImageViewport src={src} name={name} variant="floating" allowPopout={false} onClose={()=>setLightboxOpen(false)}/>
      </FloatingImageDialog>
    )}
  </section>;
}
