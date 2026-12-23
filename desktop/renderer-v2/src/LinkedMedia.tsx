import {useQuery} from "@tanstack/react-query";
import {api} from "./client";
import type {WorkspaceBytePage, WorkspaceImagePreview, WorkspaceTextPage} from "./generated";
import {fileQuery, useResourceLinks, type LinkedFileTarget} from "./ResourceLinks";
import {useUiLanguage} from "./UiLanguage";
import {FileTypeIcon} from "./FileTypeIcon";

export function LinkedMedia({target,visible}:{target:LinkedFileTarget;visible:boolean}) {
  const {file}=target;
  const {t}=useUiLanguage();
  const actions=useResourceLinks();
  const image=file.mimeType.startsWith("image/") || /\.(png|jpe?g|gif|webp|bmp|ico|tiff?)$/i.test(file.path);
  const params=fileQuery(file.conversationId,file.path,file,file.absolutePath);
  const page=useQuery({
    queryKey:["linked-image",params],enabled:visible&&image,retry:false,gcTime:0,
    queryFn:()=>api<WorkspaceImagePreview|WorkspaceBytePage|WorkspaceTextPage>("/api/v2/workroom/linked-file/image?"+params),
  });
  if(image && page.isPending)return <p role="status">{t("正在读取文件…")}</p>;
  if(!page.error && page.data && "png" in page.data) {
    const data=page.data;
    return <>
      <div className="linked-image-preview"><img alt={file.path} src={"data:image/png;base64,"+data.png}/></div>
      <footer className="linked-file-paging">{data.format} · {data.width} × {data.height}{data.firstFrame && " · "+t("首帧")}</footer>
    </>;
  }
  return <div className="linked-binary">
    <FileTypeIcon path={file.path} filled/>
    {page.error && <p role="alert">{page.error.message}</p>}
    <span>{t("此文件可用本机应用打开")}</span>
    <code className="linked-binary-path">{file.absolutePath}</code>
    <div className="linked-binary-actions">
      <button type="button" className="linked-binary-primary"
        onClick={event=>actions?.nativeFile(event,target,file.defaultOpen?"open":"choose")}>
        {t(file.defaultOpen?"使用默认应用打开":"选择应用打开…")}
      </button>
      <button type="button" onClick={event=>actions?.nativeFile(event,target,"reveal")}>
        {t("在资源管理器中定位")}
      </button>
      {file.defaultOpen && <button type="button" onClick={event=>actions?.nativeFile(event,target,"choose")}>
        {t("选择应用打开…")}
      </button>}
    </div>
  </div>;
}
