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

const ABSOLUTE_WIN_PATH = /^[a-z]:\/[^\r\n<>|?*":]+$/i;
const ABSOLUTE_POSIX_DIR = /^\/(?:Users|home|Volumes|mnt|tmp|var|opt|private|srv|data|media|workspace)\/[^\r\n<>|?*":]+$/;
const FILE_EXT_RE = /\.(?=[a-z\d_]*[a-z])[a-z\d][a-z\d_]*$/i;
// Exclude `.log` (too often method calls like console.log / Math.log) and video extensions
// (prevent fake inline `▶ 播放` buttons on bare unmatched names like demo.mp4 / output.webm).
const COMMON_BARE_EXT_RE = /\.(?:html?|md|markdown|txt|csv|tsv|json|xml|ya?ml|toml|ini|cfg|conf|pdf|rtf|docx?|xlsx?|pptx?|odt|ods|odp|epub|png|jpe?g|gif|svg|webp|bmp|ico|tiff?|avif|mp3|wav|flac|ogg|m4a|aac|zip|rar|7z|tar|gz|tgz|bz2|xz|sha256|sha1|md5|exe|msi|dmg|pkg|iso|srt|ass|vtt)$/i;
const SHELL_ARG_RE = /\s(?:-[a-z]|--|\|\||&&|[|;>])/i;
// Host names without a scheme (localhost/..., 127.0.0.1/..., example.com/..., www.../...) aren't workspace folders.
const PSEUDO_HOST_PREFIX_RE = /^(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|[^./]+\.[^/]+)\//i;

/** Returns true only when the path has an explicit local drive, recognized POSIX root, or `./`/`../` prefix. */
export function isExplicitLocalPath(rawPath: string): boolean {
  const path = rawPath.replace(/\\/g, "/");
  if (!path || PSEUDO_HOST_PREFIX_RE.test(path)) return false;
  return (
    ABSOLUTE_WIN_PATH.test(path) ||
    ABSOLUTE_POSIX_DIR.test(path) ||
    /^\.\.?\//.test(path)
  );
}

/** Inline local video controls only render for declared turn files or explicit local paths. */
export function isInlineVideoLinkEligible(link: { path: string; resourceId?: string }): boolean {
  if (link.resourceId) return true;
  return isExplicitLocalPath(link.path);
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
  const isAbsWin=ABSOLUTE_WIN_PATH.test(path);
  const isAbsPosix=path.startsWith("/") && !path.startsWith("//");
  if(isAbsWin || isAbsPosix){
    if(SHELL_ARG_RE.test(path))return;
    const trimmed=path.length>3?path.replace(/\/+$/,""):path;
    if(isAbsWin){
      if(FILE_EXT_RE.test(trimmed) || trimmed.length>3)return href;
      return;
    }
    if(ABSOLUTE_POSIX_DIR.test(trimmed)){
      if(FILE_EXT_RE.test(trimmed) || inline)return href;
    }
    return;
  }
  if(!/^[\p{L}\p{N}._+@/ -]+\.(?=[a-z\d_]*[a-z])[a-z\d][a-z\d_]*$/iu.test(path))return;
  if(path.includes(" "))return;
  if(qualified){
    return PSEUDO_HOST_PREFIX_RE.test(path) ? undefined : href;
  }
  if(path.includes("@") || /^www\./i.test(path))return;
  // Unmatched bare names in inline code (e.g. `Node.js`, `Vue.js`, `item.go`, `foo.c`, `demo.mp4`)
  // keep inline-code styling unless an explicit source line anchor (e.g. `App.tsx:42`) is given.
  if(inline){
    return link.line && documentLanguage(path)!=="plaintext" ? href : undefined;
  }
  if(link.line && documentLanguage(path)!=="plaintext")return href;
  if(COMMON_BARE_EXT_RE.test(path))
    return href;
}
