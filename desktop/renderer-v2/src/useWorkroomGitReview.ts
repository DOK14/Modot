// 变更页按快照翻页，审查意见按实际看到的差异版本保存。
import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { APIError, api, queryString } from "./client";
import type { GitChangesPage, GitHead, GitState } from "./domain";
import { toolExcerpt } from "./ToolHandoff";
import { useUiLanguage } from "./UiLanguage";
import { useWorkspaceState } from "./WorkroomWorkspaceState";

type GitReviewOptions = {
  owner: string;
  workspaceId: string;
  workspace?: string;
  base: string;
  visible: boolean;
  viewingChanges: boolean;
  refresh: () => Promise<void>;
  fail: (error: unknown) => void;
};

type Finding = {
  id: string;
  revision: string;
  path: string | null;
  line: number | null;
  text: string;
  state?: string;
  resolution?: string;
};

type WorkroomDiff = { text: string; revision: string | null; truncated: boolean };

export function useWorkroomGitReview({
  owner, workspaceId, workspace, base, visible, viewingChanges, refresh, fail,
}: GitReviewOptions) {
  const { t } = useUiLanguage();
  const queryClient = useQueryClient();
  const [diffFile, setDiffFile] = useWorkspaceState(owner, "diffFile", "");
  const [staged, setStaged] = useWorkspaceState(owner, "staged", false);
  const [commitMessage, setCommitMessage] = useWorkspaceState(owner, "commitMessage", "");
  const [reviewText, setReviewText] = useWorkspaceState(owner, "reviewText", "");
  const [reviewLine, setReviewLine] = useWorkspaceState(owner, "reviewLine", 1);
  const [changeCursor, setChangeCursor] = useState({ after: 0, snapshot: "" });
  const reenteringLaterPage = useRef(false);

  const gitHead = useQuery<GitHead>({
    queryKey: ["git-head", workspace],
    queryFn: () => api(base + "/git?view=head"),
    enabled: visible && !!workspace,
    staleTime: 4000,
    placeholderData: (prev) => prev,
    refetchInterval: visible ? 5000 : false,
  });
  const headKey = gitHead.data?.available ? `${gitHead.data.branch}:${gitHead.data.head ?? ""}` : "";
  const previousHead = useRef("");
  useEffect(() => {
    if (previousHead.current && headKey && previousHead.current !== headKey) {
      void queryClient.invalidateQueries({ queryKey: ["git-changes", workspace] });
    }
    previousHead.current = headKey;
  }, [headKey, workspace, queryClient]);
  const showingChanges = visible && !!workspace && viewingChanges;
  const changes = useQuery<GitChangesPage>({
    queryKey: ["git-changes", workspace, changeCursor.after, changeCursor.snapshot],
    queryFn: () => api(base + "/git?view=changes&deferRevision=1&after=" + changeCursor.after +
      (changeCursor.snapshot ? "&snapshot=" + queryString(changeCursor.snapshot) : "")),
    enabled: showingChanges,
    staleTime: 0,
    retry: false,
  });
  const git = showingChanges ? changes.data?.git : undefined;
  const writeSnapshot = showingChanges ? changes.data?.writeSnapshot : undefined;
  const canWrite = !!git?.available && !!(git.revision || writeSnapshot);
  const previewOnly = !!git?.available && !git.revision;
  const reviews = useQuery<{ reviews: Finding[] }>({
    queryKey: ["reviews", workspace],
    queryFn: () => api(base + "/reviews"),
    enabled: showingChanges,
  });
  const diff = useQuery<WorkroomDiff>({
    queryKey: ["diff", workspace, diffFile, staged, git?.revision ?? writeSnapshot ?? changes.data?.snapshot],
    queryFn: () => api(base + "/diff?path=" + queryString(diffFile) +
      "&staged=" + (staged ? "1" : "0") + (previewOnly ? "&view=preview" : "")),
    enabled: showingChanges && !!git?.available && (!previewOnly || !!diffFile),
    retry: false,
  });
  const canWriteViewedDiff = canWrite && !!diff.data && !!(diff.data.revision || (writeSnapshot && diffFile));

  useEffect(() => {
    if (!showingChanges) {
      reenteringLaterPage.current = changeCursor.after > 0;
      return;
    }
    if (!reenteringLaterPage.current || changes.fetchStatus !== "idle" || changes.isPending) return;
    reenteringLaterPage.current = false;
    if (changeCursor.after && changes.error instanceof APIError && changes.error.code === "git_changes_changed") {
      setDiffFile("");
      setChangeCursor({ after: 0, snapshot: "" });
    }
  }, [showingChanges, changeCursor.after, changes.fetchStatus, changes.isPending, changes.error, setDiffFile]);

  useEffect(() => {
    previousHead.current = "";
    reenteringLaterPage.current = false;
    setDiffFile("");
    setChangeCursor({ after: 0, snapshot: "" });
  }, [workspaceId]);

  function selectChangePage(after: number, snapshot: string) {
    reenteringLaterPage.current = false;
    setDiffFile("");
    setChangeCursor({ after, snapshot });
  }

  function refreshChanges() {
    void queryClient.invalidateQueries({ queryKey: ["git-changes", workspace], refetchType: "none" });
    if (changeCursor.after) {
      selectChangePage(0, "");
    } else {
      setDiffFile("");
      void changes.refetch();
    }
  }

  // 只在用户发起写操作时核对快照并计算精确版本。
  async function prepareRevision(viewedRevision?: string | null) {
    const exactRevision = viewedRevision || git?.revision;
    if (exactRevision) return exactRevision;
    if (writeSnapshot) {
      const current = await api<GitState>(base + "/git?view=revision&snapshot=" + queryString(writeSnapshot));
      if (current.revision) return current.revision;
    }
    throw new APIError(409, "revision_unavailable", "无法核对当前 Git 版本，请刷新并重新审阅。");
  }

  function revisionLabel(revision: string) {
    return git?.revision ? (revision === git.revision ? "当前版本" : "历史版本") : t("记录版本");
  }

  // 暂存补丁时使用差异版本，其他 Git 操作使用变更列表的版本。
  async function gitAction(action: string, paths: string[] = [], extra: object = {}) {
    if (!canWrite) return;
    try {
      const { expectedRevision, ...payload } = extra as { expectedRevision?: string | null };
      const revision = await prepareRevision(expectedRevision);
      await api(base + "/git", { action, paths, ...payload, expectedRevision: revision });
      if (changeCursor.after) {
        refreshChanges();
        await queryClient.invalidateQueries({ predicate: ({ queryKey }) => queryKey[0] !== "git-changes" });
      } else {
        await refresh();
      }
    } catch (error) {
      fail(error);
    }
  }

  async function addReview() {
    if (!canWriteViewedDiff || !reviewText.trim()) return;
    try {
      const revision = await prepareRevision(diff.data?.revision);
      await api(base + "/reviews", {
        path: diffFile,
        line: reviewLine,
        text: reviewText,
        expectedRevision: revision,
      });
      setReviewText("");
      await refresh();
    } catch (error) {
      fail(error);
    }
  }

  async function resolveReview(finding: Finding, reason: string) {
    if (!canWrite) return;
    try {
      const revision = await prepareRevision();
      await api(base + "/reviews", {
        id: finding.id,
        state: finding.state === "resolved" ? "open" : "resolved",
        reason,
        expectedRevision: revision,
      });
      await refresh();
    } catch (error) {
      fail(error);
    }
  }

  function diffReference() {
    if (!diff.data) return;
    return toolExcerpt("代码差异：" + (diffFile || "全部文件"), {
      workspace,
      path: diffFile || null,
      revision: diff.data.revision,
      layer: staged ? "staged" : "working",
    }, diff.data.text, diff.data.truncated);
  }

  return {
    gitHead, git, diffFile, diffReference, revisionLabel,
    changeList: {
      git, changes, staged, commitMessage, canWrite, prepareRevision,
      hasPreviousPage: changeCursor.after > 0,
      onSelectFile: setDiffFile,
      onNextPage: selectChangePage,
      onRefresh: refreshChanges,
      onStagedChange: setStaged,
      onCommitMessageChange: setCommitMessage,
      onGitAction: gitAction,
    },
    versionReview: {
      diff, diffFile, staged, gitAction, reviews, reviewText, setReviewText, reviewLine, setReviewLine,
      revisionLabel, addReview, resolveReview, canResolve: canWrite, canWriteViewedDiff,
    },
  };
}
