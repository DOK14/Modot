// 文件浏览状态按检出目录保留，导入定位只应用于对应会话和代码目录。
import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, queryString } from "./client";
import type { UIState } from "./domain";
import type { WorkroomContext } from "./generated";
import type { WorkroomFileRequest } from "./WorkroomChangeLink";
import type { FileEntry } from "./WorkroomFiles";
import { useWorkspaceState } from "./WorkroomWorkspaceState";

type SearchMatch = { path: string; line?: number; text?: string };
type QuickOpenKind = "file" | "command";

type FileBrowserOptions = {
  owner: string;
  workspace?: string;
  base: string;
  visible: boolean;
  navigation: UIState["navigation"];
  resourceId: string;
  context: WorkroomContext;
  fileRequest?: WorkroomFileRequest;
};

export function useWorkroomFileBrowser({
  owner, workspace, base, visible, navigation, resourceId, context, fileRequest,
}: FileBrowserOptions) {
  const [folder, setFolder] = useWorkspaceState(owner, "folder", "");
  const [search, setSearch] = useWorkspaceState(owner, "search", "");
  const [contentSearch, setContentSearch] = useWorkspaceState(owner, "contentSearch", false);
  const [lastImport, setLastImport] = useWorkspaceState(owner, "lastImport", "");
  const [commandOpen, setCommandOpen] = useWorkspaceState(owner, "commandOpen", false);
  const [commandKind, setCommandKind] = useWorkspaceState<QuickOpenKind>(owner, "commandKind", "file");
  const [quickQueries, setQuickQueries] = useWorkspaceState(owner, "quickQueries", { file: "", command: "" });

  const imported = context.importLocation;
  useEffect(() => {
    if (!visible || fileRequest || !imported?.directory || imported.resourceId !== resourceId) return;
    const key = JSON.stringify([context.conversationId, imported.resourceId, imported.directory]);
    if (key === lastImport) return;
    setFolder(imported.directory);
    setLastImport(key);
  }, [visible, fileRequest, imported?.directory, imported?.resourceId, resourceId, context.conversationId, lastImport]);

  const files = useQuery<{ entries: FileEntry[] }>({
    queryKey: ["files", workspace, ""],
    queryFn: () => api(base + "/files?path="),
    enabled: visible && !!workspace && navigation === "files",
    staleTime: 2000,
    placeholderData: (prev) => prev,
  });
  const matches = useQuery<{ matches: SearchMatch[] }>({
    queryKey: ["search", workspace, search, contentSearch],
    queryFn: () => api(base + "/search?q=" + queryString(search) + "&content=" + (contentSearch ? "1" : "0")),
    enabled: visible && !!workspace && navigation === "search" && search.length > 1,
  });

  function openQuickOpen(kind: QuickOpenKind) {
    setCommandKind(kind);
    setCommandOpen(true);
  }

  function closeQuickOpen() {
    setCommandOpen(false);
  }

  function changeQuickQuery(value: string) {
    setQuickQueries(old => ({ ...old, [commandKind]: value }));
  }

  return {
    folder, setFolder, files, search, setSearch, contentSearch, setContentSearch, matches,
    commandOpen, commandKind, quickQuery: quickQueries[commandKind], changeQuickQuery, openQuickOpen, closeQuickOpen,
  };
}
