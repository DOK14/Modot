// 处理证据图片查看时的滚轮缩放、平移、浮窗大图与视图重置。
// 主要引用方包括 `ConversationImageCard.tsx`、`ImageArtifactTab.tsx` 和 `ComposerInputs.tsx`。
import {useEffect,useLayoutEffect,useRef,useState} from 'react';
import {UiIcon} from './UiIcon';
import {useUiLanguage} from './UiLanguage';
import {captureDialogReturn} from './useDialogFocus';
import './image-viewer.css';

type ZoomAnchor = { imgX: number; imgY: number; viewX: number; viewY: number };

/** Reading controls consume an already-authorized image; they never fetch it. */
export function ImageViewport({src,name,allowPopout=true,onError}:{src:string;name:string;allowPopout?:boolean;onError?:()=>void}){
  const {t}=useUiLanguage();
  const viewport=useRef<HTMLDivElement>(null);
  const lightboxDialog=useRef<HTMLDialogElement>(null);
  const [natural,setNatural]=useState({width:0,height:0}),[box,setBox]=useState({width:0,height:0});
  const [mode,setMode]=useState<'fit'|'manual'>('fit'),[manual,setManual]=useState(1),[failed,setFailed]=useState(false),[dragging,setDragging]=useState(false);
  const [lightboxOpen,setLightboxOpen]=useState(false);
  const drag=useRef<{pointer:number;x:number;y:number;left:number;top:number}|undefined>(undefined);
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

  useLayoutEffect(()=>{
    const dialog=lightboxDialog.current;
    if(!lightboxOpen||!dialog)return;
    const restore=captureDialogReturn();
    if(!dialog.open)dialog.showModal();
    return()=>{if(dialog.open)dialog.close();restore();};
  },[lightboxOpen]);

  function reset(){anchor.current=undefined;setMode('fit');if(viewport.current){viewport.current.scrollLeft=0;viewport.current.scrollTop=0;}}
  function endDrag(){drag.current=undefined;setDragging(false);}
  return <section className={'image-reader'+(allowPopout?'':' is-lightbox')} aria-label="原图阅读">
    <div className="image-view-controls" role="group" aria-label="图像阅读控制">
      <button type="button" disabled={!ready} aria-pressed={mode==='fit'} onClick={reset}>{t("适应窗口")}</button>
      <button type="button" disabled={!ready} onClick={()=>zoom(1)}>100%</button>
      <button type="button" disabled={!ready||scale>=8} onClick={()=>zoom(scale*1.25)}>{t("放大")}</button>
      <button type="button" disabled={!ready||scale<=minimum} onClick={()=>zoom(scale/1.25)}>{t("缩小")}</button>
      <button type="button" disabled={!ready} onClick={reset}>{t("复位")}</button>
      {allowPopout&&<button type="button" className="image-popout-btn" data-image-popout disabled={!ready} onClick={()=>setLightboxOpen(true)}>
        <UiIcon name="open" size="sm"/>{t("浮窗查看")}
      </button>}
      <span role="status" aria-atomic="true">{ready?`${(scale*100).toFixed(scale<.1?1:0)}% · ${mode==='fit'?t('适应窗口'):t('手动缩放')}`:t('正在准备图像…')}</span>
    </div>
    {failed&&<p role="alert">{t("无法显示这张图片。请关闭后重新打开。")}</p>}
    <div ref={viewport} className={'image-viewport'+(dragging?' is-dragging':'')} role="region" aria-label="原图阅读区" tabIndex={0}
      onDoubleClick={()=>{
        if(!ready)return;
        if(allowPopout)setLightboxOpen(true);
        else if(mode==='fit')zoom(1);
        else reset();
      }}
      onPointerDown={event=>{
        const el=event.currentTarget;if(event.button!==0||event.ctrlKey||event.metaKey||(el.scrollWidth<=el.clientWidth&&el.scrollHeight<=el.clientHeight))return;
        event.preventDefault();el.focus({preventScroll:true});el.setPointerCapture(event.pointerId);drag.current={pointer:event.pointerId,x:event.clientX,y:event.clientY,left:el.scrollLeft,top:el.scrollTop};setDragging(true);
      }}
      onPointerMove={event=>{const start=drag.current;if(start?.pointer===event.pointerId){event.currentTarget.scrollLeft=start.left-(event.clientX-start.x);event.currentTarget.scrollTop=start.top-(event.clientY-start.y);}}}
      onPointerUp={event=>{endDrag();if(event.currentTarget.hasPointerCapture(event.pointerId))event.currentTarget.releasePointerCapture(event.pointerId);}}
      onPointerCancel={endDrag} onLostPointerCapture={endDrag}>
      <div className="image-viewport-stage" style={{width:mode==='fit'?'100%':width,height:mode==='fit'?'100%':height}}>
        <img src={src} alt={name} draggable={false} style={ready?{width,height}:undefined} onLoad={event=>{setFailed(false);setNatural({width:event.currentTarget.naturalWidth,height:event.currentTarget.naturalHeight});}} onError={()=>{setFailed(true);onError?.();}}/>
      </div>
    </div>
    {ready&&<small className="image-reader-hint">
      {natural.width} × {natural.height} · {allowPopout?t("滚轮缩放，放大后可拖动，双击或点「浮窗查看」查看大图。"):t("滚轮缩放，放大后可拖动，双击切换适应窗口 / 100%。")}
    </small>}
    {allowPopout&&lightboxOpen&&<dialog ref={lightboxDialog} className="image-lightbox-dialog" data-image-lightbox
      aria-label={name||t("浮窗查看原图")}
      onCancel={event=>{event.stopPropagation();}}
      onClose={()=>setLightboxOpen(false)}
      onClick={event=>{
        if(event.target!==event.currentTarget)return;
        const rect=event.currentTarget.getBoundingClientRect();
        if(event.clientX<rect.left||event.clientX>rect.right||event.clientY<rect.top||event.clientY>rect.bottom)event.currentTarget.close();
      }}>
      <header className="image-lightbox-header">
        <div className="image-lightbox-title">
          <strong>{name||t("原图预览")}</strong>
          {ready&&<small>{natural.width} × {natural.height}</small>}
        </div>
        <button type="button" className="image-lightbox-close" onClick={()=>lightboxDialog.current?.close()}>
          <UiIcon name="close" size="sm"/>{t("关闭")}
        </button>
      </header>
      <div className="image-lightbox-body">
        <ImageViewport src={src} name={name} allowPopout={false}/>
      </div>
    </dialog>}
  </section>;
}
