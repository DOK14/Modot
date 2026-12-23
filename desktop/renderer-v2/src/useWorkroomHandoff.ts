// 核对会话使用的检出目录，保留交接前的资料快照。
import { useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { EditorView } from "@codemirror/view";
import { api, queryString } from "./client";
import type { Conversation, ConversationScope, WorkroomContext, WorkroomOpened } from "./generated";
import { toolExcerpt, type ToolHandoff } from "./ToolHandoff";
import type { WorkroomFile } from "./WorkroomFileTabs";
import { useWorkspaceState } from "./WorkroomWorkspaceState";

export type WorkroomHandoff = (value: ToolHandoff, newDraft: boolean, stayInWorkroom?: boolean) => void;

type HandoffOptions = {
  binding: WorkroomOpened;
  context: WorkroomContext;
  conversationId: string;
  visible: boolean;
  onHandoff: WorkroomHandoff;
};

export function useWorkroomHandoff({ binding, context, conversationId, visible, onHandoff }: HandoffOptions) {
  const queryClient = useQueryClient();
  const [handoffPreview, setHandoffPreview] = useWorkspaceState<ToolHandoff | undefined>(
    binding.workspaceId, "handoffPreview", undefined,
  );
  const [handoffBusy, setHandoffBusy] = useWorkspaceState(binding.workspaceId, "handoffBusy", false);
  const conversations = useQuery<{ threads: Conversation[] }>({
    queryKey: ["conversations"],
    queryFn: () => api("/api/v2/conversations/threads"),
    enabled: visible,
    staleTime: 5000,
    placeholderData: (prev) => prev,
  });
  const scope = useQuery<ConversationScope>({
    queryKey: ["scope", conversationId],
    queryFn: () => api("/api/v2/conversations/threads/" + queryString(conversationId) + "/scope"),
    enabled: visible && !!conversationId,
    staleTime: 4000,
    placeholderData: (prev) => prev,
  });
  const conversation = conversations.data?.threads.find(item => item.id === conversationId);
  const currentAvailable = !conversations.error && !!conversation && !conversation.archived &&
    !conversation.subtaskOf && !conversation.readonlyEvidence && !scope.error &&
    scope.data?.projectId === binding.projectId && scope.data.resources.some(resource =>
      resource.permission === "read" && resource.id === binding.resourceId && resource.path === binding.path,
    );
  useEffect(() => {
    if (!visible || !conversationId || !scope.data?.revision) return;
    if (scope.data.revision !== binding.scopeRevision) {
      void queryClient.invalidateQueries({ queryKey: ["workroom-context"] });
    }
  }, [visible, conversationId, scope.data?.revision, binding.scopeRevision, queryClient]);
  // 活 scope 已核验同一项目与可读检出目录时，保持会话侧栏挂载不闪退；
  // 若仅因粘贴/增删附件触发 scopeRevision 变化，上方 effect 会立即后台刷新 workroom-context 同步版本。
  const matched = currentAvailable && context.conversationId === conversationId;

  function closeHandoff() {
    setHandoffPreview(undefined);
  }

  function attachToDock(value: ToolHandoff | undefined) {
    if (matched && value) onHandoff(value, false, true);
  }

  return {
    conversation, matched, handoffBusy, setHandoffBusy, setHandoffPreview, closeHandoff, attachToDock,
    dialog: handoffPreview && {
      value: handoffPreview,
      currentAvailable,
      onClose: closeHandoff,
      onApply: (value: ToolHandoff, newDraft: boolean) => {
        closeHandoff();
        onHandoff(value, newDraft);
      },
    },
  };
}

// 内容取自编辑器选区或当前草稿。版本号保留最后读到的磁盘版本。
export function workroomFileReference(active: WorkroomFile | undefined, view: EditorView | undefined) {
  if (!active || active.readOnly) return;
  const range = view?.state.selection.main;
  const selection = view && range && !range.empty ? {
    text: view.state.sliceDoc(range.from, range.to),
    fromLine: view.state.doc.lineAt(range.from).number,
    toLine: view.state.doc.lineAt(Math.max(range.from, range.to - 1)).number,
  } : undefined;
  return toolExcerpt("文件：" + active.path, {
    workspace: active.workspaceId,
    path: active.path,
    ...(selection && { fromLine: selection.fromLine, toLine: selection.toLine }),
    savedRevision: active.revision,
    unsaved: active.draft !== active.text,
  }, selection?.text ?? active.draft);
}
