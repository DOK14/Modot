import {documentLanguage} from './editorSnippets';
import {UiIcon, type UiIconName} from './UiIcon';

const labels:Record<string,string>={
  javascript:'JS',javascriptreact:'JS',typescript:'TS',typescriptreact:'TS',
  python:'Py',markdown:'#',css:'%',scss:'%',less:'%',
  html:'<>',xml:'XML',vue:'Vue',svelte:'Sv',
  rust:'Rs',go:'Go',c:'C',cpp:'C++',csharp:'C#',
  java:'Jv',kotlin:'Kt',shellscript:'Sh',powershell:'PS',
  ruby:'Rb',php:'PHP',sql:'SQL',
};
const linkLabels:Record<string,string>={
  ...labels,
  javascriptreact:'JSX',typescriptreact:'TSX',html:'HTML',
};
const extBadges:Record<string,{label:string;language:string}>={
  pdf:{label:'PDF',language:'pdf'},
  swift:{label:'Sw',language:'swift'},
  dart:{label:'Dt',language:'dart'},
  lua:{label:'Lua',language:'lua'},
  csv:{label:'CSV',language:'csv'},
  tsv:{label:'TSV',language:'csv'},
  zip:{label:'ZIP',language:'archive'},
  tar:{label:'TAR',language:'archive'},
  gz:{label:'GZ',language:'archive'},
  tgz:{label:'TGZ',language:'archive'},
  '7z':{label:'7Z',language:'archive'},
  rar:{label:'RAR',language:'archive'},
};

export function FileTypeIcon({path,filled=false}:{path:string;filled?:boolean}) {
  const name=path.split(/[\\/]/).pop()?.toLowerCase()||'';
  const ext=name.includes('.')?name.split('.').pop()||'':'';
  const isImage=/\.(png|jpe?g|gif|webp|svg|ico|bmp|avif)$/.test(name);
  const isVideo=/\.(mp4|mov|webm|mkv|avi|m4v)$/.test(name);
  const isAudio=/\.(mp3|wav|flac|ogg|m4a|aac)$/.test(name);
  const language=documentLanguage(path);
  const settings=name.startsWith('.')||/^(?:dockerfile|makefile)$|\.config\.[\w]+$/.test(name)||['yaml','toml'].includes(language);
  const extBadge=!settings&&!isImage&&!isVideo&&!isAudio?extBadges[ext]:undefined;
  const effectiveLang=settings?'config':isImage?'image':isVideo?'video':isAudio?'audio':extBadge?.language??language;
  const label=settings||isImage||isVideo||isAudio?undefined:(extBadge?.label??(filled?linkLabels:labels)[language]);
  const icon:UiIconName=settings?'settings':isImage?'image':isVideo?'video':isAudio?'audio':language.startsWith('json')?'braces':language==='plaintext'?'document':'code';
  return <span className={filled?'message-file-icon':'workroom-file-icon'} data-language={effectiveLang}
    data-symbol={filled?label:undefined} aria-hidden="true">
    {label ? (!filled && label) : <UiIcon name={icon}/>}
  </span>;
}
