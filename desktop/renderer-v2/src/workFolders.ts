import { api } from "./client";

export type WorkFolders = {
  path: string;
  defaultPath: string;
  projects: string;
  conversations: string;
  sessions?: string;
  dataPath?: string;
  selectionRevision?: string | null;
};

export type LocationTarget =
  | "work-root"
  | "projects-root"
  | "sessions-root"
  | "conversations-root"
  | "data-root"
  | "project-source"
  | "project-sessions"
  | "conversation-folder"
  | "conversation-work-folder"
  | "conversation-worktree"
  | "conversation-assets"
  | "conversation-transcript"
  | "conversation-diagnostics";

const route = "/api/v2/workroom/folders";
export const workFolderQuery = {
  queryKey: ["work-folders"],
  queryFn: () => api<WorkFolders>(route),
};

export async function chooseWorkFolder() {
  const path = await window.workbench.chooseProject("work-root");
  return path ? api<WorkFolders>(route, { path }) : null;
}

export async function pickLocalFolder() {
  return window.workbench.chooseProject("work-root");
}

export async function configureWorkFolder(path: string) {
  return api<WorkFolders>(route, { path });
}

export async function authorizeDefaultWorkFolder() {
  return api<WorkFolders>(route, { useDefault: true });
}

export async function revealLocation(selection: {
  target: LocationTarget;
  projectId?: string;
  conversationId?: string;
  worktreeId?: string;
}) {
  if (typeof window.workbench?.revealLocation !== "function") {
    throw new Error("当前运行环境不支持直接打开系统文件管理器");
  }
  return window.workbench.revealLocation(selection);
}

export async function copyLocationPath(selection: {
  target: LocationTarget;
  projectId?: string;
  conversationId?: string;
  worktreeId?: string;
}) {
  const res = await api<{ ok: boolean; path: string; label?: string }>("/api/v2/workroom/locations/resolve", {
    ...selection,
    prepare: false,
  });
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(res.path);
  }
  return res;
}
