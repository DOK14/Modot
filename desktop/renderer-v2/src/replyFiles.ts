import {documentLanguage} from "./editorSnippets";
import {parseResourceLink, type ResourceLink} from "./resourceOpeners";
import type {ReviewLocation} from "./InlineCodeChanges";

export type ReplyFile = {resourceId:string;path:string;review?:ReviewLocation};
type Lookup = Map<string, ReplyFile | null>;
export type ReplyFileIndex = {paths:Lookup; names:Lookup};

const key = (path:string) => path.replace(/\\/g,"/").replace(/^\.\//,"").toLowerCase();

// A bare name is useful only if it identifies one file across all roots in this turn.
export function indexReplyFiles(files:readonly ReplyFile[]):ReplyFileIndex {
  const paths:Lookup=new Map(), names:Lookup=new Map();
  function add(index:Lookup, alias:string, file:ReplyFile) {
    const previous=index.get(alias);
    if(previous===undefined)index.set(alias,file);
    else if(previous && (previous.path!==file.path||previous.resourceId!==file.resourceId))
      index.set(alias,null);
  }
  for(const file of files){
    const path=key(file.path);
    add(paths,path,file);
    add(names,path.slice(path.lastIndexOf("/")+1),file);
  }
  return {paths,names};
}

export function resolveReplyLink(link:ResourceLink | undefined, files?:ReplyFileIndex) {
  if(!files || link?.kind!=="file")return link;
  const file=files.paths.get(key(link.path));
  return file ? {...link,...file} : link;
}

/** An explicit Markdown destination never passes through this basename lookup. */
export function replyFileHref(value:string, files:ReplyFileIndex, inline=false) {
  if(!value || /#(?!L[1-9]\d*$)/i.test(value))return;
  const link=parseResourceLink(value);
  if(link?.kind!=="file")return;
  const path=link.path;
  const qualified=path.includes("/");
  const known=(qualified ? files.paths : files.names).get(key(path));
  if(known===null)return;
  if(known && !qualified){
    const location=value.match(/(?:#L\d+|:\d+(?::\d+)?)$/i)?.[0]??"";
    return known.path.replace(/\\/g,"/")+location;
  }
  const href=value.replace(/\\/g,"/");
  if(known)return href;
  if(!/^(?:[a-z]:)?[\p{L}\p{N}._+@/ -]+\.[a-z][a-z\d_]*$/iu.test(path))return;
  if(path.includes(" ")&&!/^(?:[a-z]:)?\//i.test(path))return;
  if(qualified){
    // Host names without a scheme (including www...) aren't workspace folders.
    return /^[^./]+\.[^/]+\//.test(path) ? undefined : href;
  }
  if(path.includes("@") || /^www\./i.test(path))return;
  if((inline || link.line) && documentLanguage(path)!=="plaintext")return href;
  if(/\.(?:html?|md|txt|csv|json|pdf|docx?|xlsx?|pptx?|png|jpe?g|gif|svg|webp|mp[34]|wav|zip)$/i.test(path))
    return href;
}
