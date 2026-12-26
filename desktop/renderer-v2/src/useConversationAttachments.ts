// 按会话保存准备发送的附件，导入和移除的回执只更新发起会话。
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, APIError, loadJSON, saveJSON } from "./client";
import { attachmentImageKey, isAttachmentImage } from "./ComposerInputs";
import type { Attachment } from "./generated";

const selectionKey = "composer-attachments-v1";
const ATTACHMENT_CHUNK_BYTES = 1024 * 1024;
const DIRECT_UPLOAD_BYTES = 2 * 1024 * 1024;
export const MAX_MESSAGE_ATTACHMENTS = 20;

export interface PendingUpload {
  id: string;
  owner: string;
  name: string;
  mime: string;
  size: number;
  previewUrl?: string;
  progress?: number;
  status: "queued" | "uploading";
}

type QueuedUpload = PendingUpload & {
  file: File;
  onUploaded?: (item: Attachment, addedToMessage: boolean) => void;
  onFailed?: (error: unknown) => boolean | void;
};

export interface ImportFilesOptions {
  owner?: string;
  onUploaded?: (item: Attachment, addedToMessage: boolean) => void;
  onFailed?: (error: unknown) => boolean | void;
}

function encodeBlob(blob: Blob, onReader?: (reader: FileReader | null) => void): Promise<string> {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    onReader?.(reader);
    reader.onload = () => {
      onReader?.(null);
      const raw = String(reader.result || "");
      const comma = raw.indexOf(",");
      resolve(comma >= 0 ? raw.slice(comma + 1) : raw);
    };
    reader.onerror = () => {
      onReader?.(null);
      reject(Error("读取文件失败"));
    };
    reader.onabort = () => {
      onReader?.(null);
      reject(Error("已取消导入"));
    };
    reader.readAsDataURL(blob);
  });
}

function attachmentUrl(owner: string) {
  return "/api/v2/conversations/threads/" + encodeURIComponent(owner) + "/attachments";
}

function cancellationKey(owner: string) {
  return "attachment-cancel-" + owner;
}

function pendingCancellations(owner: string): string[] {
  const saved = loadJSON<string | string[]>(cancellationKey(owner), []);
  return Array.isArray(saved) ? saved : saved ? [saved] : [];
}

export async function uploadAttachmentFile(
  owner: string,
  file: File,
  options?: {
    importId?: string;
    isCancelled?: () => boolean;
    bindReader?: (reader: FileReader | null) => void;
    onProgress?: (percent: number) => void;
  },
): Promise<Attachment | null> {
  const url = attachmentUrl(owner);
  const importId = options?.importId ?? crypto.randomUUID();
  const isCancelled = options?.isCancelled ?? (() => false);
  const bindReader = options?.bindReader;

  const streamAndActivate = async (): Promise<Attachment | null> => {
    await api(url, { streamBegin: importId, name: file.name, bytes: file.size });
    if (isCancelled()) return null;
    const total = Math.max(1, file.size);
    for (let offset = 0; offset < file.size; offset += ATTACHMENT_CHUNK_BYTES) {
      if (isCancelled()) return null;
      const data = await encodeBlob(file.slice(offset, offset + ATTACHMENT_CHUNK_BYTES), bindReader);
      if (isCancelled()) return null;
      await api(url, { streamChunk: importId, offset, data });
      options?.onProgress?.(Math.min(99, Math.round(((offset + ATTACHMENT_CHUNK_BYTES) / total) * 100)));
    }
    if (isCancelled()) return null;
    return await api<Attachment>(url, { streamFinish: importId, ready: true });
  };

  // 只有 Electron 能判断 File 是否有磁盘来源。选取的本机文件总是保持引用，
  // 只有明确没有本机路径的附件（如剪贴板截图、粘贴转出的 .md）才落进会话副本：
  // ≤ 2 MiB 优先直传。直传额度不足时沿用分块导入的额度和校验。
  try {
    await api<Attachment>(url, { importId, staged: true, name: file.name }, false, undefined, undefined, file);
  } catch (error) {
    if (!(error instanceof APIError) || error.code !== "attachment_pathless") throw error;
    if (isCancelled()) return null;
    if (file.size > 0 && file.size <= DIRECT_UPLOAD_BYTES) {
      const data = await encodeBlob(file, bindReader);
      if (isCancelled()) return null;
      try {
        return await api<Attachment>(url, { importId, name: file.name, data });
      } catch (directError) {
        if (
          !(directError instanceof APIError) ||
          directError.status !== 413 ||
          directError.code !== "attachment_limit" ||
          /数量|像素|尺寸/.test(directError.message)
        ) {
          throw directError;
        }
        if (isCancelled()) return null;
      }
    }
    return await streamAndActivate();
  }
  if (isCancelled()) return null;
  return await api<Attachment>(url, { activate: importId });
}

export function useConversationAttachments(
  selected: string,
  otherScopeBusy: boolean,
  isSubmitting: (owner: string) => boolean,
  fail: (error: unknown, owner?: string) => void,
  callbacks?: {
    visible?: boolean;
    onClearError?: (owner: string) => void;
    onUploaded?: (owner: string, item: Attachment) => void;
    onUploadError?: (error: unknown, fileName: string, owner: string) => void;
    onSelectionLimitReached?: (owner: string, fileName: string) => void;
  },
) {
  const queryClient = useQueryClient();
  const [attachmentDrafts, setAttachmentDrafts] = useState(() =>
    loadJSON<Record<string, { id: string; imported: boolean }[]>>(selectionKey, {}));
  const attachmentDraftsRef = useRef(attachmentDrafts);
  const [removingAttachments, setRemovingAttachments] = useState<Record<string, boolean>>({});
  const [pendingList, setPendingList] = useState<PendingUpload[]>([]);
  const [localPreviews, setLocalPreviews] = useState<Record<string, string>>({});

  // 每个会话独立的队列、活跃上传指针、FileReader 句柄与已取消 ID 集合。
  const queuesRef = useRef<Record<string, QueuedUpload[]>>({});
  const drainingRef = useRef<Record<string, boolean>>({});
  const activeUploadRef = useRef<Record<string, string>>({});
  const activeReaderRef = useRef<Record<string, FileReader | null>>({});
  const cancelledIdsRef = useRef<Set<string>>(new Set());
  const cancellationRequests = useRef(new Map<string, Promise<void>>());
  const localPreviewsRef = useRef<Record<string, string>>({});
  const callbacksRef = useRef(callbacks);
  callbacksRef.current = callbacks;

  const pendingUploads = useMemo(
    () => pendingList.filter(item => item.owner === selected),
    [pendingList, selected],
  );
  const attachmentBusy = pendingUploads.length > 0 || !!removingAttachments[selected];
  const attachmentBusyRef = useRef(attachmentBusy);
  attachmentBusyRef.current = attachmentBusy;
  // 上传只影响发送按钮，侧栏仍可使用。
  const scopeBusy = otherScopeBusy;
  const selectedAttachmentIds = useMemo(
    () => attachmentDrafts[selected]?.map(item => item.id) ?? [],
    [attachmentDrafts, selected],
  );
  const attachments = useQuery<{ attachments: Attachment[] }>({
    queryKey: ["attachments", selected],
    queryFn: () => api(attachmentUrl(selected)),
    enabled: !!selected && (callbacks?.visible !== false || attachmentBusy),
    refetchInterval: query => {
      const list = query.state.data?.attachments;
      const parsing = list?.some(
        item => item.document?.state === "queued" || item.document?.state === "running",
      );
      return (attachmentBusyRef.current || parsing) ? 3000 : 30000;
    },
  });

  useEffect(() => { saveJSON(selectionKey, attachmentDrafts); }, [attachmentDrafts]);
  const cancelImportedFile = useCallback((owner: string, id: string) => {
    const current = cancellationRequests.current.get(id);
    if (current) return current;
    // An unconfirmed cancellation can be reconciled by import ID after reload.
    saveJSON(cancellationKey(owner), [...new Set([...pendingCancellations(owner), id])]);
    const request = (async () => {
      for (let attempt = 1; ; attempt++) {
        try {
          await api(attachmentUrl(owner), { remove: id });
          break;
        } catch (error) {
          if (attempt === 5 || !(error instanceof APIError) ||
              (error.code !== "unknown" && error.status !== 202)) throw error;
        }
      }
      saveJSON(cancellationKey(owner), pendingCancellations(owner).filter(item => item !== id));
    })().finally(() => cancellationRequests.current.delete(id));
    cancellationRequests.current.set(id, request);
    return request;
  }, []);

  useEffect(() => {
    if (!selected) return;
    for (const id of pendingCancellations(selected)) {
      void cancelImportedFile(selected, id).catch(() => {});
    }
  }, [cancelImportedFile, selected]);

  // 组件卸载时释放所有本地 blob 预览 URL，避免内存泄漏。
  useEffect(() => {
    return () => {
      Object.values(localPreviewsRef.current).forEach(url => {
        try { URL.revokeObjectURL(url); } catch {}
      });
    };
  }, []);

  const releaseLocalPreview = useCallback((id: string) => {
    const url = localPreviewsRef.current[id];
    if (!url) return;
    delete localPreviewsRef.current[id];
    try { URL.revokeObjectURL(url); } catch {}
    setLocalPreviews(old => {
      if (!(id in old)) return old;
      const next = { ...old };
      delete next[id];
      return next;
    });
  }, []);

  const readAttachmentSelection = useCallback((owner: string) => {
    return [...(attachmentDraftsRef.current[owner] ?? [])];
  }, []);

  const restoreAttachmentSelection = useCallback((owner: string, entries: readonly { id: string; imported: boolean }[]) => {
    if (!entries.length) return;
    const existingRef = attachmentDraftsRef.current[owner] ?? [];
    const seenRef = new Set(existingRef.map(item => item.id));
    const mergedRef = [...existingRef, ...entries.filter(item => !seenRef.has(item.id))];
    if (mergedRef.length !== existingRef.length) {
      attachmentDraftsRef.current = { ...attachmentDraftsRef.current, [owner]: mergedRef };
    }
    setAttachmentDrafts(old => {
      const existing = old[owner] ?? [];
      const seen = new Set(existing.map(item => item.id));
      const merged = [...existing, ...entries.filter(item => !seen.has(item.id))];
      return merged.length === existing.length ? old : { ...old, [owner]: merged };
    });
  }, []);

  const addAttachmentSelection = useCallback((owner: string, id: string, imported: boolean): boolean => {
    const existingRef = attachmentDraftsRef.current[owner] ?? [];
    if (existingRef.some(item => item.id === id)) return true;
    if (existingRef.length >= MAX_MESSAGE_ATTACHMENTS) return false;
    attachmentDraftsRef.current = {
      ...attachmentDraftsRef.current,
      [owner]: [...existingRef, { id, imported }],
    };
    setAttachmentDrafts(old => {
      const existing = old[owner] ?? [];
      if (existing.some(item => item.id === id) || existing.length >= MAX_MESSAGE_ATTACHMENTS) return old;
      return { ...old, [owner]: [...existing, { id, imported }] };
    });
    return true;
  }, []);

  const discardAttachmentSelection = useCallback((owner: string, ids: readonly string[]) => {
    const existingRef = attachmentDraftsRef.current[owner];
    if (existingRef) {
      const remainingRef = existingRef.filter(item => !ids.includes(item.id));
      if (remainingRef.length !== existingRef.length) {
        const nextRef = { ...attachmentDraftsRef.current };
        if (remainingRef.length) nextRef[owner] = remainingRef;
        else delete nextRef[owner];
        attachmentDraftsRef.current = nextRef;
      }
    }
    setAttachmentDrafts(old => {
      const remaining = old[owner]?.filter(item => !ids.includes(item.id));
      if (!remaining || remaining.length === old[owner].length) return old;
      const next = { ...old };
      if (remaining.length) next[owner] = remaining;
      else delete next[owner];
      return next;
    });
  }, []);

  const attachmentRemoved = useCallback((owner: string, id: string) => {
    discardAttachmentSelection(owner, [id]);
    releaseLocalPreview(id);
    void queryClient.invalidateQueries({ queryKey: attachmentImageKey(owner) });
  }, [discardAttachmentSelection, queryClient, releaseLocalPreview]);

  const upsertAttachmentCache = useCallback((owner: string, item: Attachment) => {
    queryClient.setQueryData<{ attachments: Attachment[] }>(["attachments", owner], old => {
      const list = old?.attachments ?? [];
      const exists = list.some(existing => existing.id === item.id);
      return {
        attachments: exists
          ? list.map(existing => existing.id === item.id ? item : existing)
          : [...list, item],
      };
    });
  }, [queryClient]);

  const updatePendingItem = useCallback((id: string, patch: Partial<PendingUpload>) => {
    setPendingList(old => old.map(item => item.id === id ? { ...item, ...patch } : item));
  }, []);

  const removePendingItem = useCallback((id: string) => {
    setPendingList(old => old.filter(item => item.id !== id));
  }, []);

  const uploadSingleFile = useCallback(async (owner: string, entry: QueuedUpload): Promise<Attachment | null> => {
    return await uploadAttachmentFile(owner, entry.file, {
      importId: entry.id,
      isCancelled: () => cancelledIdsRef.current.has(entry.id),
      bindReader: r => { activeReaderRef.current[owner] = r; },
      onProgress: progress => updatePendingItem(entry.id, { progress }),
    });
  }, [updatePendingItem]);

  const drainQueue = useCallback(async (owner: string) => {
    if (drainingRef.current[owner]) return;
    drainingRef.current[owner] = true;
    let anySucceeded = false;
    let selectionLimitNotified = false;
    try {
      while (true) {
        const queue = queuesRef.current[owner];
        if (!queue?.length) break;
        const entry = queue.shift()!;
        if (cancelledIdsRef.current.has(entry.id)) {
          removePendingItem(entry.id);
          if (entry.previewUrl) {
            try { URL.revokeObjectURL(entry.previewUrl); } catch {}
          }
          continue;
        }
        activeUploadRef.current[owner] = entry.id;
        updatePendingItem(entry.id, { status: "uploading" });
        try {
          const item = await uploadSingleFile(owner, entry);
          if (!item || cancelledIdsRef.current.has(entry.id)) {
            if (entry.previewUrl) {
              try { URL.revokeObjectURL(entry.previewUrl); } catch {}
            }
            void cancelImportedFile(owner, entry.id).catch(() => {});
            continue;
          }
          // 保留乐观本地缩略图直到后端附件被移除，实现上传态 -> 就绪态零闪烁无缝衔接。
          if (entry.previewUrl) {
            localPreviewsRef.current[item.id] = entry.previewUrl;
            setLocalPreviews(old => ({ ...old, [item.id]: entry.previewUrl! }));
          }
          upsertAttachmentCache(owner, item);
          const addedToMessage = addAttachmentSelection(owner, item.id, true);
          if (!addedToMessage && !selectionLimitNotified) {
            selectionLimitNotified = true;
            callbacksRef.current?.onSelectionLimitReached?.(owner, item.name);
          }
          anySucceeded = true;
          callbacksRef.current?.onClearError?.(owner);
          callbacksRef.current?.onUploaded?.(owner, item);
          entry.onUploaded?.(item, addedToMessage);
        } catch (error) {
          if (entry.previewUrl) {
            try { URL.revokeObjectURL(entry.previewUrl); } catch {}
          }
          const wasCancelled = cancelledIdsRef.current.has(entry.id);
          // 尽力回收半成品或已取消的导入记录，不卡死主流程。
          void cancelImportedFile(owner, entry.id).catch(() => {});
          if (!wasCancelled) {
            const handled = entry.onFailed?.(error) === true;
            if (!handled) {
              if (callbacksRef.current?.onUploadError) {
                callbacksRef.current.onUploadError(error, entry.name, owner);
              } else {
                fail(error, owner);
              }
            }
          }
        } finally {
          if (activeUploadRef.current[owner] === entry.id) delete activeUploadRef.current[owner];
          activeReaderRef.current[owner] = null;
          cancelledIdsRef.current.delete(entry.id);
          removePendingItem(entry.id);
        }
      }
    } finally {
      drainingRef.current[owner] = false;
      if (anySucceeded) {
        void queryClient.invalidateQueries({ queryKey: ["attachments", owner] });
        void queryClient.invalidateQueries({ queryKey: ["scope", owner] });
      }
    }
  }, [addAttachmentSelection, cancelImportedFile, fail, queryClient, removePendingItem, updatePendingItem, uploadSingleFile, upsertAttachmentCache]);

  const importFiles = useCallback((files: File[], options?: ImportFilesOptions): PendingUpload[] => {
    const owner = options?.owner ?? selected;
    if (!files.length || !owner || isSubmitting(owner)) return [];
    const created: QueuedUpload[] = files.map(file => {
      const id = crypto.randomUUID();
      const mime = file.type || (file.name.toLowerCase().endsWith(".md") ? "text/markdown" : "");
      const previewUrl = (isAttachmentImage(mime) || /\.(png|jpe?g|webp|gif)$/i.test(file.name))
        ? URL.createObjectURL(file)
        : undefined;
      return {
        id,
        owner,
        name: file.name || "attachment",
        mime,
        size: file.size,
        previewUrl,
        status: "queued",
        file,
        onUploaded: options?.onUploaded,
        onFailed: options?.onFailed,
      };
    });
    const publicItems: PendingUpload[] = created.map(({ file: _file, onUploaded: _uploaded, onFailed: _failed, ...rest }) => rest);
    queuesRef.current[owner] = [...(queuesRef.current[owner] ?? []), ...created];
    setPendingList(old => [...old, ...publicItems]);
    void drainQueue(owner);
    return publicItems;
  }, [drainQueue, isSubmitting, selected]);

  const cancelPendingUpload = useCallback((id: string) => {
    for (const [owner, queue] of Object.entries(queuesRef.current)) {
      const idx = queue.findIndex(item => item.id === id);
      if (idx >= 0) {
        const [removed] = queue.splice(idx, 1);
        if (removed.previewUrl) {
          try { URL.revokeObjectURL(removed.previewUrl); } catch {}
        }
        removePendingItem(id);
        return true;
      }
      if (activeUploadRef.current[owner] === id) {
        cancelledIdsRef.current.add(id);
        activeReaderRef.current[owner]?.abort();
        removePendingItem(id);
        void cancelImportedFile(owner, id).catch(() => {});
        return true;
      }
    }
    return false;
  }, [cancelImportedFile, removePendingItem]);

  const removeComposerAttachment = useCallback(async (id: string, ownerOverride?: string) => {
    const owner = ownerOverride ?? selected;
    if (!owner || isSubmitting(owner)) return false;
    const draft = attachmentDraftsRef.current[owner]?.find(item => item.id === id);
    if (!draft) return false;
    // 取消复用的附件时，原消息仍可查看该附件。
    if (!draft.imported) {
      discardAttachmentSelection(owner, [id]);
      return true;
    }
    setRemovingAttachments(old => ({ ...old, [owner]: true }));
    try {
      await api(attachmentUrl(owner), { remove: id });
      attachmentRemoved(owner, id);
      queryClient.setQueryData<{ attachments: Attachment[] }>(["attachments", owner], old => old
        ? { attachments: old.attachments.filter(item => item.id !== id) }
        : old);
      void queryClient.invalidateQueries({ queryKey: ["scope", owner] });
      return true;
    } catch (error) {
      if (callbacksRef.current?.onUploadError) {
        callbacksRef.current.onUploadError(error, "移除附件", owner);
      } else {
        fail(error, owner);
      }
      return false;
    } finally {
      setRemovingAttachments(old => ({ ...old, [owner]: false }));
    }
  }, [attachmentRemoved, discardAttachmentSelection, fail, isSubmitting, queryClient, selected]);

  return {
    attachments,
    attachmentBusy,
    scopeBusy,
    selectedAttachmentIds,
    pendingUploads,
    localPreviews,
    importFiles,
    cancelPendingUpload,
    addAttachmentSelection,
    readAttachmentSelection,
    restoreAttachmentSelection,
    upsertAttachmentCache,
    discardAttachmentSelection,
    attachmentRemoved,
    removeComposerAttachment,
  };
}
