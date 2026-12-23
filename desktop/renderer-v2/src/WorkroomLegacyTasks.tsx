// 旧任务使用自己的选中项、历史读取窗口和草稿键。
import { useEffect, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, loadJSON, saveJSON } from "./client";
import { parentEvent, projectConversation } from "./conversationProjection";
import type { GitState, ProcessRun, Thread, UIAction, UIState } from "./domain";
import { HistoryControls } from "./HistoryControls";
import { Message } from "./Panels";
import { toolExcerpt, type ToolHandoff } from "./ToolHandoff";
import { useUiLanguage } from "./UiLanguage";
import { useConversationScroll } from "./useConversationScroll";
import { useThreadReader } from "./useThreadReader";
import { useWorkspaceState } from "./WorkroomWorkspaceState";

type LegacyOptions = {
  owner: string;
  workspace?: string;
  base: string;
  visible: boolean;
  ui: UIState;
  draft: string;
  dispatch: (action: UIAction) => void;
  refresh: () => Promise<void>;
  fail: (error: unknown) => void;
};

export function useWorkroomLegacyDraft(owner: string, workspaceId: string, threadId: string) {
  const [drafts] = useWorkspaceState<Record<string, string>>(owner, "drafts", () =>
    loadJSON("workroom-drafts:" + owner, Object.fromEntries(
      Object.entries(loadJSON<Record<string, string>>("drafts", {})).filter(([key]) => key.startsWith(owner + ":")),
    )),
  );
  useEffect(() => {
    saveJSON("workroom-drafts:" + owner, drafts);
  }, [drafts]);
  return drafts[workspaceId + ":" + threadId] || "";
}

export function useWorkroomLegacyTasks({ owner, workspace, base, visible, ui, draft, dispatch, refresh, fail }: LegacyOptions) {
  const [archives, setArchives] = useWorkspaceState(owner, "archives", false);
  const [timeline] = useWorkspaceState(owner, "timeline", false);
  const threadId = ui.threadId;
  const showList = ui.rightVisible || ui.navigation === "tasks" || ui.navigation === "inbox";
  const threads = useQuery<{ threads: Thread[] }>({
    queryKey: ["threads", workspace],
    queryFn: () => api(base + "/threads"),
    enabled: visible && !!workspace && showList,
    refetchInterval: visible && showList ? 2000 : false,
  });
  const thread = threads.data?.threads.find(item => item.id === threadId);
  const feed = useRef<HTMLDivElement>(null);
  const reader = useThreadReader(base, threadId, !!thread?.runtime?.active, feed, visible && ui.rightVisible);
  const { history, historyBefore, visibleHistory } = reader;
  useConversationScroll(feed, threadId + ":" + ui.rightVisible, String(visibleHistory?.events.at(-1)?.sourceOffset),
    !visible || !ui.rightVisible, historyBefore === 0);
  const liveOutput = !historyBefore && thread?.runtime?.active && thread.runtime.run_id
    ? projectConversation((history.data?.events ?? []).filter(event =>
        event.run_id === thread.runtime?.run_id && parentEvent(event)))
      .reverse().find(item => item.kind === "message" && item.streaming)?.text
    : undefined;

  function selectThread(id: string) {
    dispatch({ type: "thread", id });
  }

  function stepThread(currentThread: string, step: number) {
    const list = threads.data?.threads.filter(item => !item.archived) || [];
    const index = list.findIndex(item => item.id === currentThread);
    if (list.length) selectThread(list[(index + step + list.length) % list.length].id);
  }

  function openHistory() {
    dispatch({ type: "navigation", navigation: "tasks" });
    if (!ui.rightVisible) dispatch({ type: "right" });
  }

  function accept(reason: string) {
    if (!thread) return;
    return api<GitState>(base + "/git")
      .then(status => api(base + "/threads/" + thread.id + "/accept", {
        reason,
        expectedRevision: status.revision || "non-git",
      }))
      .then(refresh)
      .catch(fail);
  }

  function archive() {
    if (!thread) return;
    return api(base + "/threads/" + thread.id + "/archive", { archived: !thread.archived })
      .then(refresh)
      .catch(fail);
  }

  return {
    threads, thread, threadId, reader, feed, liveOutput, draft, owner, timeline,
    archives, toggleArchives: () => setArchives(!archives),
    selectThread, stepThread, openHistory, accept, archive,
    openInbox: () => dispatch({ type: "navigation", navigation: "inbox" }),
    stop: () => api(base + "/threads/" + threadId + "/stop", {}).then(refresh).catch(fail),
  };
}

type LegacyTasks = ReturnType<typeof useWorkroomLegacyTasks>;

export function WorkroomLegacyTaskList({ tasks, revision }: { tasks: LegacyTasks; revision?: string | null }) {
  return <>
    <p className="muted">旧任务记录。新要求请在主会话中处理。</p>
    <button onClick={tasks.toggleArchives}>{tasks.archives ? "显示活动任务" : "含归档任务"}</button>
    {tasks.threads.data?.threads.filter(item => tasks.archives || !item.archived).map(item => (
      <button
        className={"task-row " + (tasks.threadId === item.id ? "selected" : "")}
        key={item.id}
        onClick={() => tasks.selectThread(item.id)}
      >
        <strong>{item.title}</strong>
        <small>
          {item.kind === "implementation" ? "可修改" : "只读"} ·{" "}
          {item.acceptedAt
            ? !revision ? "已记录验收" : item.acceptedRevision === revision ? "已验收" : "验收后代码已变"
            : item.runtime?.state || "未开始"}
        </small>
      </button>
    ))}
  </>;
}

const visibleHistoryActions = ["say", "user", "ask_human", "needs_human", "error", "end"];
const evidenceActions = ["action", "needs_human", "end", "contract"];

export function WorkroomLegacyHistory({ tasks, defaultPolicy, onHandoff }: {
  tasks: LegacyTasks;
  defaultPolicy: string;
  onHandoff: (value: ToolHandoff) => void;
}) {
  const { t } = useUiLanguage();
  const { thread, threadId, threads, reader, feed, liveOutput, draft, owner, timeline } = tasks;
  return <aside className="conversation">
    <div className="conversation-heading">
      <span>旧任务记录</span>
      <select aria-label="当前会话" value={threadId} onChange={event => tasks.selectThread(event.target.value)}>
        <option value="">选择任务</option>
        {threads.data?.threads.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
      </select>
    </div>
    <div className="run-state">
      <span>{thread?.kind === "implementation" ? "当前权限：" + (thread.runtime?.policy || defaultPolicy) : "只读讨论"}</span>
      <b>{thread?.runtime?.state || "未开始"}</b>
    </div>
    <div ref={feed} className="conversation-feed">
      <HistoryControls state={reader} />
      {!thread && (
        <div className="empty-chat">
          <h3>让问题保持聚焦</h3>
          <p>这里显示此工作区保存的旧任务及其运行记录。</p>
        </div>
      )}
      {reader.visibleHistory?.events.filter(event => timeline || visibleHistoryActions.includes(event.act)).map(event => (
        <article className={"event " + event.act} key={event.sourceOffset ?? event.seq} data-conversation-item-id={event.sourceOffset ?? event.seq}>
          <small>{event.act === "user" ? t("你") : event.act === "say" ? "Agent" : event.act}{" "}· #{event.seq}</small>
          <Message text={String(event.text || event.question || event.error || event.status ||
            (timeline ? JSON.stringify(event) : ""))} preserveLineBreaks={event.act === "user"} />
          {event.act === "needs_human" && <button onClick={tasks.openInbox}>前往待处理，核对授权范围</button>}
        </article>
      ))}
    </div>
    {liveOutput && <div className="live-output"><small>{t("正在生成")}</small><pre>{liveOutput}</pre></div>}
    {draft && <details className="legacy-unsent-draft">
      <summary>旧任务未发送草稿</summary>
      <pre>{draft}</pre>
      <button type="button" onClick={() => onHandoff(toolExcerpt("旧任务草稿", { workspace: owner, thread: threadId }, draft))}>
        转到主会话草稿
      </button>
    </details>}
    {thread?.runtime?.active && <button type="button" onClick={tasks.stop}>暂停旧任务</button>}
  </aside>;
}

export function WorkroomLegacyEvidence({ tasks, records, revisionLabel, onSelectRun }: {
  tasks: LegacyTasks;
  records: ProcessRun[];
  revisionLabel: (revision: string) => string;
  onSelectRun: (record: ProcessRun) => void;
}) {
  const { thread, threadId, reader } = tasks;
  return <div className="evidence">
    {thread && <>
      <button disabled={thread.runtime?.active} onClick={() => {
        const reason = prompt("本次验收依据（测试、复核与未完成项）");
        if (reason) void tasks.accept(reason);
      }}>
        按当前版本记录人工验收
      </button>
      <button disabled={thread.runtime?.active} onClick={tasks.archive}>{thread.archived ? "恢复任务" : "归档任务"}</button>
    </>}
    <p>Task {thread?.taskId || "未选择"} · Thread{" "}{threadId || "未选择"}</p>
    {records.map(record => <button key={record.id} onClick={() => onSelectRun(record)}>
      {record.state} · {record.argv.join(" ")}
      {record.revision && <> · {revisionLabel(record.revision)}</>}
    </button>)}
    {reader.history.data?.events.filter(event => evidenceActions.includes(event.act)).map(event => (
      <details key={event.seq}>
        <summary>#{event.seq} {event.act} {event.status}</summary>
        <pre>{JSON.stringify(event, null, 2)}</pre>
      </details>
    ))}
  </div>;
}
