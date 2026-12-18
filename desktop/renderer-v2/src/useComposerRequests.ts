// 共用发送入口及排队回执，待答问题先核对原轮次再选用提交入口。
import { useQueryClient } from "@tanstack/react-query";
import { useUiLanguage } from "./UiLanguage";
import { api } from "./client";
import type { GitHubPageReference } from "./ConversationDock";
import type { ExecutionConfig, ExecutionView } from "./generated";

const base = "/api/v2/conversations/threads/";

export type RunningSendMode = "steer" | "interrupt_now" | "queued";

type ReplyRequest = {
  owner: string;
  text: string;
  operationId: string;
  scopeRevision?: string;
  attachmentIds: readonly string[];
  githubPage?: Promise<GitHubPageReference | null>;
  answerRunId?: string;
  active?: boolean;
  sendMode?: RunningSendMode;
  execution?: ExecutionView;
  fallback: ExecutionConfig;
};

export function useComposerRequests() {
  const queryClient = useQueryClient();
  const { t } = useUiLanguage();

  async function sendComposerMessage(owner: string, text: string, next: ExecutionConfig,
    scopeRevision?: string, operationId?: string, attachmentIds?: readonly string[],
    githubPage?: GitHubPageReference | null, mode?: RunningSendMode,
  ) {
    const path = base + encodeURIComponent(owner) + "/send";
    const result = await api<{ runId?: string; queued?: boolean; request_id?: string; messageText?: string }>(
      path, {
        text, crew: "l0", expectedExecutionRevision: next.revision, expectedScopeRevision: scopeRevision,
        ...(mode ? { mode } : {}),
        ...(attachmentIds?.length ? { attachmentIds } : {}),
        ...(githubPage ? { githubPage } : {}),
      }, false, operationId,
    );
    if (result.queued && result.request_id) {
      const key = ["followup-receipt", owner, result.request_id];
      queryClient.setQueryData(key, old => old ?? { id: result.request_id, path, state: "queued", response: result });
    }
    return result;
  }

  async function sendExistingReply({
    owner, text, operationId, scopeRevision, attachmentIds, githubPage, answerRunId, active, sendMode, execution, fallback,
  }: ReplyRequest) {
    const route = base + encodeURIComponent(owner);
    // 提问可能先于配置轮询抵达，答复前确认它仍属于同一轮。
    const settings = !answerRunId && active ? execution : await api<ExecutionView>(route + "/execution");
    const answerRun = settings?.current;
    if (answerRunId && (answerRun?.runId !== answerRunId || !answerRun.config && answerRun.state !== "retired"))
      throw Error("待答轮次已变化或无法核对，请刷新后重试。");
    const answerConfig = answerRunId ? answerRun?.config : undefined;
    if (answerConfig?.crew === "l0" && answerConfig.delegationId) {
      if (attachmentIds.length) throw Error(t("请先移除附件，再答复持续委托。"));
      await api(route + "/delegations/" + encodeURIComponent(answerConfig.delegationId) + "/start", {
        confirm: true, answer: text, answerRunId,
      });
      return;
    }
    const result = await sendComposerMessage(
      owner, text, settings?.next ?? fallback, scopeRevision, operationId, attachmentIds, await githubPage,
      active ? sendMode : undefined,
    );
    return { runId: result.runId, queued: result.queued === true, requestId: result.request_id };
  }

  return { sendComposerMessage, sendExistingReply };
}
