// 呈现消息或证据中的代码块，统一处理吸顶复制、换行和语法着色。
// 主要引用方包括 `Message.tsx`、`CodeActivity.tsx` 和 `ContextResultEvidence.tsx`。
import {memo,useCallback,useEffect,useRef,useState} from "react";
import {colorSource, MAX_SYNTAX_CHARS} from "./useSourceSyntax";
import {SyntaxText} from "./SyntaxText";
import type {SyntaxLines} from "./syntaxEngine";
import {CopyActionButton} from "./CopyActionButton";
import {useUiLanguage} from "./UiLanguage";
import "./message-reading.css";

export const CodeBlockBody=memo(function CodeBlockBody({
  text,
  language="",
  streaming=false,
  wrap=false,
}:{
  text:string;
  language?:string;
  streaming?:boolean;
  wrap?:boolean;
}) {
  const {t} = useUiLanguage();
  const [syntax,setSyntax]=useState<{language:string;tokens:SyntaxLines}>();
  const viewport=useRef<HTMLDivElement>(null);
  const follow=useRef(true);
  const latestText=useRef(text);
  latestText.current=text;
  const canColor=!!language && text.length>0 && text.length<=MAX_SYNTAX_CHARS;
  const finalText=streaming?undefined:text;
  useEffect(()=>{
    if(streaming&&follow.current&&viewport.current)viewport.current.scrollTop=viewport.current.scrollHeight;
  },[streaming,text]);
  useEffect(()=>{
    if(!canColor)return;
    let cancelled=false;
    let timer:number;
    let requested:string|undefined;
    async function update() {
      const source=finalText??latestText.current;
      if(source!==requested) {
        requested=source;
        const tokens=await colorSource(source,"",language);
        if(!cancelled)setSyntax(tokens?{language,tokens}:undefined);
      }
      if(streaming&&!cancelled)timer=window.setTimeout(update,200);
    }
    timer=window.setTimeout(update,streaming?200:0);
    return()=>{cancelled=true;window.clearTimeout(timer);};
  },[canColor,language,finalText,streaming]);
  return <div ref={viewport} className={`message-code-scroll ${wrap?"wrap":""}`} role="region" aria-label={t("代码内容")} tabIndex={0}
    onScroll={event=>{const view=event.currentTarget;follow.current=view.scrollHeight-view.scrollTop-view.clientHeight<16;}}>
    <pre><code>{canColor&&syntax?.language===language?text.split("\n").map((line,index)=><span key={index}>
      {index>0?"\n":""}<SyntaxText text={line} tokens={syntax.tokens[index]}/>
    </span>):text}</code></pre>
  </div>;
});

export const CodeBlock=memo(function CodeBlock({
  text,
  language="",
  label,
  streaming=false,
  hideToolbar=false,
  wrap:controlledWrap,
}:{
  text:string;
  language?:string;
  label?:string;
  streaming?:boolean;
  hideToolbar?:boolean;
  wrap?:boolean;
}) {
  const {t} = useUiLanguage();
  const [innerWrap,setInnerWrap]=useState(false);
  const wrap=controlledWrap ?? innerWrap;
  const latestText=useRef(text);
  latestText.current=text;
  const getLatestText=useCallback(()=>latestText.current,[]);
  if (hideToolbar) {
    return <CodeBlockBody text={text} language={language} streaming={streaming} wrap={wrap}/>;
  }
  return <div className="message-code-block" data-code-language={language}>
    <div className="message-code-toolbar">
      <span className="message-code-lang">{label||language||t("纯文本")}</span>
      <div className="message-code-actions">
        <button type="button" className="message-code-wrap-btn" aria-pressed={wrap} onClick={()=>setInnerWrap(value=>!value)}>{t("换行")}</button>
        <CopyActionButton
          text={getLatestText}
          label={t("复制代码")}
          toastTitle={t("已复制代码")}
          toastId="copy-code"
          className="message-code-copy-btn"
        />
      </div>
    </div>
    <CodeBlockBody text={text} language={language} streaming={streaming} wrap={wrap}/>
  </div>;
});
