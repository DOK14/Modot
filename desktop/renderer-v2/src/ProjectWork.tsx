// 管理当前会话的草稿、独立的临时产物和已写回的版本。
import { useState } from "react";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { ConversationFileLink } from "./ResourceLinks";
import { useUiLanguage } from "./UiLanguage";
import { api } from "./client";
import { RetainedDialog } from "./RetainedDialog";
import { Badge, Button, InlineAlert, UiIcon } from "./ui";

type Change = {
  id: string; taskId: string; projectPath: string; branch?: string; paths: string[];
  pathCount: number; active: boolean; uncertain: boolean; reverted?: boolean; updated: number;
};
type Output = {
  id: string; taskId: string; directory: string; names: string[]; hasMore: boolean; updated: number;
};
type ProjectFiles = { drafts: Change[]; rollbacks: Change[]; outputs: Output[] };
type Action = { kind: keyof ProjectFiles; id: string; action: "writeback" | "discard" | "rollback" | "clear" };

const actionLabels = { writeback: "写回草稿", discard: "丢弃草稿", rollback: "回滚改动", clear: "清理临时产物" };
const confirmation = {
  writeback: "将这批草稿写回项目。写回前会保留可回滚的原版。",
  discard: "丢弃这批未写回的草稿？项目原文件不受影响。",
  rollback: "把这批改动恢复到写回前的版本？",
  clear: "清理这个任务的临时产物？已写回的文件和草稿不受影响。",
};
const done = { writeback: "已写回，可回滚。", discard: "草稿已丢弃。", rollback: "已回滚这批改动。", clear: "临时产物已清理。" };

type FileScope = { conversationId:string; scopeRevision?:string; runId?:string; active?:boolean };
type FilePage = {files:{resourceId:string;resourceName:string;path:string;runId:string;updated:number;changeId:string;fileIndex:number}[];hasMore:boolean};

// 只在打开面板时按页取文件。变更记录不属于临时产物，不提供清理动作。
function ConversationFiles({conversationId,scopeRevision,runId,active,url,onOpened}:FileScope & {url:string;onOpened:()=>void}) {
  const {t}=useUiLanguage();
  const query=useInfiniteQuery({
    queryKey:[url,scopeRevision,runId,active],
    initialPageParam:0,
    queryFn:({pageParam})=>api<FilePage>(url+"?offset="+pageParam),
    getNextPageParam:(last,_pages,offset)=>last.hasMore?offset+last.files.length:undefined,
    retry:false, gcTime:0,
  });
  const files=query.data?.pages.flatMap(page=>page.files)??[];
  const multiple=new Set(files.map(f=>f.resourceId)).size>1;
  return <section aria-label={t("会话文件")}><h3>{t("会话文件")}</h3>
    {query.error && <InlineAlert tone="danger" title={query.error.message}/>}
    {files.length>0 ? <ul>{files.map(file=><li key={file.resourceId+":"+file.path}>
      <ConversationFileLink conversationId={conversationId} resourceId={file.resourceId} path={file.path} onOpened={onOpened}
        review={{conversationId,resourceId:file.resourceId,changeId:file.changeId,fileIndex:file.fileIndex,runId:file.runId}}>
        <span>{multiple && <small>{file.resourceName} / </small>}{file.path}</span>
      </ConversationFileLink>
    </li>)}</ul> : !query.error && <p className="project-panel-muted">{t(query.isPending?"正在读取…":"暂无会话文件")}</p>}
    {query.hasNextPage && <Button size="sm" loading={query.isFetchingNextPage} onClick={()=>void query.fetchNextPage()}>{t("更多文件")}</Button>}
  </section>;
}

export function ProjectWork({ conversationId, open: controlledOpen, onOpenChange, scopeRevision, runId, active }: FileScope & {
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
}) {
  const [localOpen, setLocalOpen] = useState(false);
  const client=useQueryClient();
  const open = controlledOpen ?? localOpen;
  const setOpen = (next: boolean) => {
    if (onOpenChange) onOpenChange(next);
    else setLocalOpen(next);
  };
  const [choice, setChoice] = useState<Action>();
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [failure, setFailure] = useState("");
  const path = "/api/v2/conversations/threads/" + encodeURIComponent(conversationId) + "/project-work";
  const query = useQuery({
    queryKey: [path], queryFn: () => api<ProjectFiles>(path),
    enabled: open, refetchInterval: open ? 3500 : false, retry: false,
  });

  async function execute(action: Action) {
    setBusy(true);
    setFailure("");
    setNotice("");
    try {
      await api(path + "/" + action.kind + "/" + action.id, {
        action: action.action, confirm: true,
      }, true);
      setNotice(done[action.action]);
    } catch (error) {
      setFailure((error as Error).message);
    } finally {
      setChoice(undefined);
      setBusy(false);
      void query.refetch();
      void client.invalidateQueries({queryKey:[path+"/files"]});
    }
  }

  async function openOutput(id: string) {
    setFailure("");
    try {
      await window.workbench.openProjectOutput({ conversationId, id });
    } catch (error) {
      setFailure((error as Error).message);
    }
  }

  function change(row: Change, kind: "drafts" | "rollbacks") {
    const details = row.branch ? row.projectPath + " · " + row.branch : row.projectPath;
    const disabled = busy || row.active || row.uncertain;
    return <li key={row.id}>
      <div className="project-work-head">
        <div className="project-work-location" title={details}>{details}</div>
        {row.active && <Badge tone="accent">运行中</Badge>}
        {row.uncertain && <Badge tone="warning">写回状态待核对</Badge>}
        {kind === "rollbacks" && row.reverted && <Badge tone="neutral">已回滚</Badge>}
      </div>
      <small>任务 {row.taskId.slice(0, 8)} · {new Date(row.updated * 1000).toLocaleString()}</small>
      <details><summary>{row.pathCount} 个文件或目录</summary>
        <ul>{row.paths.map(name => <li key={name}>{name}</li>)}</ul>
        {row.pathCount > row.paths.length && <small>还有 {row.pathCount - row.paths.length} 项</small>}
      </details>
      <div className="project-work-actions">
        {kind === "drafts" ? <>
          <Button variant="primary" size="sm" disabled={disabled} onClick={() => setChoice({kind, id: row.id, action: "writeback"})}>写回</Button>
          <Button variant="danger" size="sm" disabled={disabled} onClick={() => setChoice({kind, id: row.id, action: "discard"})}>丢弃草稿</Button>
        </> : row.reverted ? null :
          <Button variant="secondary" size="sm" disabled={disabled} onClick={() => setChoice({kind, id: row.id, action: "rollback"})}>回滚</Button>}
      </div>
    </li>;
  }

  return <>
    <button type="button" className="project-activity-trigger" aria-pressed={open} onClick={() => {
      if (open) { setOpen(false); setChoice(undefined); return; }
      setOpen(true); setFailure(""); setNotice("");
    }}>
      <UiIcon name="folder" size="sm" />
      <span>草稿与产物</span>
    </button>
    <RetainedDialog open={open} docked label="草稿与产物" onClose={() => { setOpen(false); setChoice(undefined); }}>
      <div className="project-work">
        {query.isPending && <p className="project-panel-muted" role="status">正在读取</p>}
        {(failure || query.error) && <InlineAlert tone="danger" title={failure || query.error?.message || ""} />}
        {notice && <InlineAlert tone="success" title={notice} />}
        {choice && <div className="project-work-confirm">
          <p>{confirmation[choice.action]}</p>
          <div className="project-work-actions">
            <Button variant="secondary" size="sm" disabled={busy} onClick={() => setChoice(undefined)}>取消</Button>
            <Button
              variant={choice.action === "discard" || choice.action === "clear" ? "danger" : "primary"}
              size="sm"
              disabled={busy}
              loading={busy}
              onClick={() => void execute(choice)}
            >
              {actionLabels[choice.action]}
            </Button>
          </div>
        </div>}
        {open && <ConversationFiles conversationId={conversationId} url={path+"/files"}
          scopeRevision={scopeRevision} runId={runId} active={active} onOpened={()=>{setOpen(false);setChoice(undefined);}}/>}
        {query.data && <>
          <section aria-label="未写回的草稿"><h3>未写回的草稿</h3>
            {query.data.drafts.length ? <ul>{query.data.drafts.map(row => change(row, "drafts"))}</ul> : <p className="project-panel-muted">暂无草稿</p>}
          </section>
          <section aria-label="临时产物"><h3>临时产物</h3>
            {query.data.outputs.length ? <ul>{query.data.outputs.map(row => <li key={row.id}>
              <div className="project-work-location" title={row.directory}>{row.directory}</div>
              <small>任务 {row.taskId.slice(0, 8)} · {new Date(row.updated * 1000).toLocaleString()}</small>
              <details><summary>文件与目录</summary><ul>{row.names.map(name => <li key={name}>{name}</li>)}</ul>
                {row.hasMore && <small>打开文件夹查看其余项目</small>}
              </details>
              <div className="project-work-actions">
                <Button variant="secondary" size="sm" disabled={busy} onClick={() => void openOutput(row.id)}>打开文件夹</Button>
                <Button variant="danger" size="sm" disabled={busy} onClick={() => setChoice({kind: "outputs", id: row.id, action: "clear"})}>清理</Button>
              </div>
            </li>)}</ul> : <p className="project-panel-muted">暂无临时产物</p>}
          </section>
          <section aria-label="已写回的改动"><h3>已写回的改动</h3>
            {query.data.rollbacks.length ? <ul>{query.data.rollbacks.map(row => change(row, "rollbacks"))}</ul> : <p className="project-panel-muted">暂无可回滚的改动</p>}
          </section>
        </>}
      </div>
    </RetainedDialog>
  </>;
}
