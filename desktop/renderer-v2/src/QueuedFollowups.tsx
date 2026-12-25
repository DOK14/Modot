// 用操作编号跟踪已接收的输入，直到对应运行出现在正文或原回执说明无法启动。
import {useCallback, useEffect, useRef, useState} from "react";
import {useQuery} from "@tanstack/react-query";
import {api, clearPendingReceipt, followupIds, trackFollowup} from "./client";
import {CopyActionButton} from "./CopyActionButton";
import {parentEvent, type ConversationItem} from "./conversationProjection";
import {UiIcon} from "./UiIcon";
import {useUiLanguage} from "./UiLanguage";

type DispatchReceipt = {
  id: string;
  path: string;
  state: string;
  response?: {messageText?: string; error?: string; out?: {runId?: string; error?: string; code?: string}};
};

export type BlockedFollowupStatus = {
  id: string;
  restorable: boolean;
};

function FollowupRow({
  owner,
  id,
  items,
  suppressedByPending,
  fallbackText,
  onRunId,
  onReleasePending,
  onRestoreToDraft,
  onRewindQueued,
  onFailedChange,
}: {
  owner: string;
  id: string;
  items: readonly ConversationItem[];
  suppressedByPending?: boolean;
  fallbackText?: string;
  onRunId?: (followupId: string, runId: string) => void;
  onReleasePending?: (followupId: string) => void;
  onRestoreToDraft?: (followupId: string, text: string) => void;
  onRewindQueued?: (followupId: string, text: string) => Promise<void> | void;
  onFailedChange?: (followupId: string, failed: boolean, restorable: boolean) => void;
}) {
  const {t} = useUiLanguage();
  const [rewinding, setRewinding] = useState(false);
  const rewindingRef = useRef(false);
  const query = useQuery({
    queryKey: ["followup-receipt", owner, id],
    queryFn: async () => {
      const {operation} = await api<{operation: DispatchReceipt}>("/api/operations/" + encodeURIComponent(id));
      if (operation.id !== id || operation.path !== "/api/v2/conversations/threads/" + encodeURIComponent(owner) + "/send")
        throw Error("Receipt does not match this conversation");
      return operation;
    },
    refetchInterval: query => {
      const state = query.state.data?.state;
      return !state || state === "processing" || state === "queued" ? 750 : false;
    },
    refetchIntervalInBackground: true,
  });
  const op = query.data;
  const run = op?.response?.out?.runId;
  const shown = op?.state === "completed" && !!run && items.some(item =>
    item.role === "user" && parentEvent(item.event) && item.event.run_id === run);
  const rewoundCode = op?.response?.out?.code;
  const rewound =
    op?.state === "not_dispatched" &&
    (rewoundCode === "rewound" || rewoundCode === "rewound_queued");
  const failedOrUnknown =
    !rewound &&
    (query.isError ||
      (!!op && op.state !== "queued" && op.state !== "processing" && op.state !== "completed") ||
      (op?.state === "completed" && !run));
  const archived = op?.response?.out?.code === "archived_conversation";
  const bodyText = op?.response?.messageText || fallbackText || "";
  const canRestore = op?.state === "failed" && !archived && !!bodyText.trim() && !!onRestoreToDraft;
  const blocksResume = !shown && !rewound && failedOrUnknown && !archived;
  // 先上报失败态（含是否可一键恢复到输入框），再释放 pendingMessage，防止 composerPrimaryMode 在两帧之间闪回「继续原任务」。
  const receiptSettled = !!op || query.isError;
  useEffect(() => {
    if (!receiptSettled) return;
    onFailedChange?.(id, blocksResume, blocksResume && canRestore);
  }, [id, receiptSettled, blocksResume, canRestore, onFailedChange]);
  useEffect(() => {
    if (shown || rewound) {
      trackFollowup(owner, id, false);
      clearPendingReceipt(id);
    }
  }, [owner, id, shown, rewound]);
  useEffect(() => {
    if (suppressedByPending && op?.state === "completed" && run) {
      onRunId?.(id, run);
    }
  }, [suppressedByPending, op?.state, run, id, onRunId]);
  useEffect(() => {
    if (suppressedByPending && (failedOrUnknown || rewound)) {
      onReleasePending?.(id);
    }
  }, [suppressedByPending, failedOrUnknown, rewound, id, onReleasePending]);
  if (shown || rewound || (suppressedByPending && !failedOrUnknown)) return null;
  const waiting = !op || op.state === "queued" || op.state === "processing";
  const canRewindQueued = !!op && (op.state === "queued" || op.state === "processing") && !archived && !!onRewindQueued;
  const status = op?.state === "completed" ? t("已启动") :
    op?.state === "unknown" || query.isError ? t("派发结果待核对") :
    !op ? t("正在核对派发回执…") : waiting ? t("已接收，等待派发") : t("未启动");
  const error = op?.response?.out?.error || op?.response?.error;
  const label = archived
    ? t("会话已归档，这条排队消息未启动。")
    : error ? status + " · " + error : status;
  return <article className="conversation-item message" data-role="user" data-followup-receipt={id}
    data-delivery-state={op?.state || "checking"}>
    <div className="msg user">
      {bodyText && <div className="body">{bodyText}</div>}
      <div className="followup-delivery">
        <small role="status">{label}</small>
        {bodyText.trim() && (
          <CopyActionButton
            text={bodyText}
            label={t("复制")}
            toastTitle={t("已复制消息内容")}
            toastId={`copy-queued:${id}`}
            className="followup-copy-btn"
          />
        )}
        {canRewindQueued && (
          <button
            type="button"
            className="followup-rewind-btn"
            disabled={rewinding}
            title={t("撤回这条排队中的消息")}
            aria-label={t(rewinding ? "正在撤回…" : "撤回")}
            onClick={async () => {
              if (rewindingRef.current || rewinding) return;
              rewindingRef.current = true;
              setRewinding(true);
              try {
                await onRewindQueued!(id, bodyText);
              } finally {
                rewindingRef.current = false;
                setRewinding(false);
              }
            }}
          >
            <UiIcon name="undo" size="sm" />
            <span>{t(rewinding ? "正在撤回…" : "撤回")}</span>
          </button>
        )}
        {canRestore && (
          <button
            type="button"
            className="followup-restore-btn"
            onClick={() => onRestoreToDraft!(id, bodyText)}
          >
            {t("恢复到输入框")}
          </button>
        )}
        {!waiting && <button type="button" className="followup-dismiss-btn"
          aria-label={t("收起回执")} title={t("收起回执")}
          onClick={() => {
            trackFollowup(owner, id, false);
            clearPendingReceipt(id);
          }}>×</button>}
      </div>
    </div>
  </article>;
}

export function QueuedFollowups({
  owner,
  items,
  ownedFollowupId,
  ownedFollowupText,
  onFollowupRunId,
  onReleasePending,
  onRestoreToDraft,
  onRewindQueued,
  onFailedFollowupsChange,
}: {
  owner: string;
  items: readonly ConversationItem[];
  ownedFollowupId?: string;
  ownedFollowupText?: string;
  onFollowupRunId?: (followupId: string, runId: string) => void;
  onReleasePending?: (followupId: string) => void;
  onRestoreToDraft?: (followupId: string, text: string) => void;
  onRewindQueued?: (followupId: string, text: string) => Promise<void> | void;
  onFailedFollowupsChange?: (owner: string, failed: BlockedFollowupStatus[]) => void;
}) {
  const [ids, setIds] = useState(() => followupIds(owner));
  const knownTextRef = useRef(new Map<string, string>());
  const failedMapRef = useRef(new Map<string, boolean>());
  const lastReportedRef = useRef<string>("");
  const reportFailedRef = useRef(onFailedFollowupsChange);
  reportFailedRef.current = onFailedFollowupsChange;

  if (ownedFollowupId && ownedFollowupText?.trim()) {
    knownTextRef.current.set(ownedFollowupId, ownedFollowupText);
  }

  const publishFailed = useCallback((targetOwner: string) => {
    const next: BlockedFollowupStatus[] = [...failedMapRef.current.entries()]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([id, restorable]) => ({ id, restorable }));
    const sig = `${targetOwner}\0${next.map(item => `${item.id}:${item.restorable ? 1 : 0}`).join(",")}`;
    if (sig === lastReportedRef.current) return;
    lastReportedRef.current = sig;
    reportFailedRef.current?.(targetOwner, next);
  }, []);

  const handleRowFailedChange = useCallback((followupId: string, failed: boolean, restorable: boolean) => {
    const prev = failedMapRef.current.get(followupId);
    if (!failed) {
      if (prev === undefined) return;
      failedMapRef.current.delete(followupId);
    } else {
      if (prev === restorable) return;
      failedMapRef.current.set(followupId, restorable);
    }
    publishFailed(owner);
  }, [owner, publishFailed]);

  useEffect(() => {
    failedMapRef.current.clear();
    lastReportedRef.current = "";
  }, [owner]);

  useEffect(() => {
    const update = () => {
      const nextIds = followupIds(owner);
      setIds(nextIds);
      const live = new Set(nextIds);
      let pruned = false;
      for (const stale of [...failedMapRef.current.keys()]) {
        if (!live.has(stale)) {
          failedMapRef.current.delete(stale);
          pruned = true;
        }
      }
      for (const stale of [...knownTextRef.current.keys()]) {
        if (!live.has(stale)) knownTextRef.current.delete(stale);
      }
      if (pruned || nextIds.length === 0) publishFailed(owner);
    };
    const receiptChanged = (event: Event) => { if ((event as CustomEvent).detail === owner) update(); };
    const storageChanged = (event: StorageEvent) => {
      if (event.key === "workbench-v2-followup-receipts:" + owner || event.key === null) update();
    };
    window.addEventListener("modot-followup-receipts", receiptChanged);
    window.addEventListener("storage", storageChanged);
    update();
    return () => {
      window.removeEventListener("modot-followup-receipts", receiptChanged);
      window.removeEventListener("storage", storageChanged);
    };
  }, [owner, publishFailed]);

  return <>
    {ids.map(id => (
      <FollowupRow
        key={id}
        owner={owner}
        id={id}
        items={items}
        suppressedByPending={!!ownedFollowupId && ownedFollowupId === id}
        fallbackText={knownTextRef.current.get(id)}
        onRunId={onFollowupRunId}
        onReleasePending={onReleasePending}
        onRestoreToDraft={onRestoreToDraft}
        onRewindQueued={onRewindQueued}
        onFailedChange={handleRowFailedChange}
      />
    ))}
  </>;
}
