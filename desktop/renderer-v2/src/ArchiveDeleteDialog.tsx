// 归档会话永久删除的共享确认对话框与 API 调用封装。
// 主要引用方包括 `ConversationSidebar.tsx` 和 `LocalStorageSettings.tsx`。
import type { QueryClient } from "@tanstack/react-query";
import { api, APIError, queryString } from "./client";
import type { Conversation } from "./generated";
import { Button, InlineAlert, UiDialog } from "./ui";
import { useUiLanguage } from "./UiLanguage";

export function isScheduleActiveRunError(error: unknown): boolean {
  if (error instanceof APIError && error.code === "schedule_active_run") return true;
  const text = typeof error === "string"
    ? error
    : error instanceof Error
      ? error.message
      : "";
  return /schedule_active_run|请先停止后再删除|仍在运行|待派发的任务|active run/i.test(text);
}

export async function deleteArchivedConversation(
  thread: Conversation,
  queryClient: QueryClient,
  onConversationDeleted?: (id: string) => void,
  options?: { forceStop?: boolean },
) {
  if (thread.scheduledPlanId) {
    try {
      const payload: { confirm: true; deleteConversation: true; forceStop?: boolean } = {
        confirm: true,
        deleteConversation: true,
      };
      if (options?.forceStop) payload.forceStop = true;
      await api(
        "/api/v2/scheduled-tasks/" + queryString(thread.scheduledPlanId) + "/delete",
        payload,
        true,
      );
      onConversationDeleted?.(thread.id);
      queryClient.setQueryData<{ threads: Conversation[] }>(["conversations"], old =>
        old
          ? {
              ...old,
              threads: old.threads.filter(item => item.id !== thread.id),
            }
          : old,
      );
      void queryClient.invalidateQueries({ queryKey: ["scheduled-tasks"] });
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["local-storage"] });
      return;
    } catch (error) {
      // 计划已不存在（孤儿定时会话）时，退回到常规归档+删除流程清理会话记录。
      if (!(error instanceof APIError && error.status === 404)) throw error;
      if (!thread.archived) {
        await api(
          "/api/v2/conversations/threads/" + queryString(thread.id) + "/archive",
          { archived: true },
        );
      }
    }
  }
  await api(
    "/api/v2/conversations/threads/" + queryString(thread.id) + "/delete",
    { confirm: true },
    true,
  );
  onConversationDeleted?.(thread.id);
  queryClient.setQueryData<{ threads: Conversation[] }>(["conversations"], old =>
    old
      ? {
          ...old,
          threads: old.threads.filter(item => item.id !== thread.id),
        }
      : old,
  );
  void queryClient.invalidateQueries({ queryKey: ["scheduled-tasks"] });
  void queryClient.invalidateQueries({ queryKey: ["conversations"] });
  void queryClient.invalidateQueries({ queryKey: ["local-storage"] });
}

export function ArchiveDeleteDialog({
  target,
  busy,
  error,
  forceStopAvailable,
  onCancel,
  onConfirm,
  onForceStopConfirm,
}: {
  target: Conversation | undefined;
  busy: boolean;
  error: string;
  forceStopAvailable?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
  onForceStopConfirm?: () => void;
}) {
  const { t } = useUiLanguage();
  if (!target) return null;
  const title = target.title || t("未命名会话");
  const isScheduled = !!target.scheduledPlanId;
  const showForceStop = Boolean(
    isScheduled &&
    onForceStopConfirm &&
    (forceStopAvailable || target.runtime?.active || isScheduleActiveRunError(error)),
  );
  return (
    <UiDialog
      open={true}
      title={t(isScheduled ? "删除定时任务与会话" : "永久删除会话")}
      ariaLabel={t(isScheduled ? "删除定时任务与会话" : "永久删除会话")}
      closeDisabled={busy}
      onClose={onCancel}
      footer={
        <>
          <Button variant="secondary" disabled={busy} onClick={onCancel}>
            {t("取消")}
          </Button>
          {showForceStop ? (
            <Button
              variant="danger"
              className="settings-archive-confirm"
              disabled={busy}
              loading={busy}
              onClick={onForceStopConfirm}
            >
              {busy ? t("正在停止并删除…") : t("停止并删除")}
            </Button>
          ) : (
            <Button
              variant="danger"
              className="settings-archive-confirm"
              disabled={busy}
              loading={busy}
              onClick={onConfirm}
            >
              {busy ? t("删除中…") : t("确认删除")}
            </Button>
          )}
        </>
      }
    >
      <p>
        {isScheduled
          ? t("将永久删除对应的定时任务计划、运行历史以及「{title}」的定时会话记录。", { title })
          : t("将永久删除「{title}」的聊天记录和导入的附件副本。", { title })}
      </p>
      <p>
        {t("不会删除你的项目源码文件夹或托管工作树；删除后无法恢复。")}
      </p>
      {target.deletionPending && (
        <p>{t("上次删除未完全清理磁盘文件，确认后将继续清理剩余记录。")}</p>
      )}
      {showForceStop && !error && (
        <InlineAlert
          tone="warning"
          title={t("检测到该定时任务当前正在运行，点击「停止并删除」将先停止运行再彻底删除。")}
        />
      )}
      {error && <InlineAlert tone="danger" title={error} />}
    </UiDialog>
  );
}
