// 从会话页管理项目入口，并在发起位置仍有效时采用新项目。
import { useRef, useState, type RefObject } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, APIError } from "./client";
import { useUiLanguage } from "./UiLanguage";
import { chooseFolderProject } from "./projectFolder";
import { newChatWorktreeRoots } from "./NewConversationSetup";
import type { Project, ProjectDirectory } from "./generated";
import type { useNewConversationSetup } from "./useNewConversationCreation";

const projectsKey = ["projects"] as const;
type Destination = ReturnType<typeof useNewConversationSetup>;
type ProjectCreation = { selection: string; route: Destination["route"]; trigger: HTMLElement | null };

export function useConversationProjects(
  selected: string,
  selectionRef: RefObject<string>,
  destination: Destination,
  getBlockedReason: () => string,
  showNewChatSetup: (id: string) => void,
  closeSidebarDrawer: () => boolean,
  visible: boolean,
) {
  const { t } = useUiLanguage();
  const queryClient = useQueryClient();
  const projects = useQuery<ProjectDirectory>({
    queryKey: projectsKey, queryFn: () => api("/api/v2/projects"), enabled: visible, refetchInterval: 4000,
  });
  const [projectOwners, setProjectOwners] = useState<Record<string, boolean>>({});
  const folderOpening = useRef(false);
  const [projectCreation, setProjectCreation] = useState<ProjectCreation>();
  const [projectRemoval, setProjectRemoval] = useState<Project>();
  const [removingProject, setRemovingProject] = useState(false);
  const [projectRemovalError, setProjectRemovalError] = useState("");
  const [projectDeletion, setProjectDeletion] = useState<Project>();
  const [deletingProject, setDeletingProject] = useState(false);
  const [projectDeletionError, setProjectDeletionError] = useState("");
  const { setup } = destination;
  const setupProject = projects.data?.projects.find(project => project.id === setup.projectId);
  const destinationError = setup.attempt || !setup.projectId ? ""
    : projects.error ? t("暂时无法核对项目，请稍后重试或选择普通会话。")
    : projects.isPending ? t("正在读取项目…")
    : !setupProject ? t("该项目已不可用，请重新选择归属。")
    : setup.worktreeResourceId && !newChatWorktreeRoots(setupProject).some(root => root.id === setup.worktreeResourceId)
      ? t("所选工作树来源已不可用，请重新选择工作位置。") : "";

  // 项目和资料操作的忙碌状态留在发起会话。
  function setProjectBusy(value: boolean, owner = selected) {
    setProjectOwners(old => old[owner] === value ? old : { ...old, [owner]: value });
  }

  function openProjectCreation() {
    if (getBlockedReason()) return;
    const trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setProjectCreation({ selection: selectionRef.current, route: destination.routeRef.current, trigger });
    closeSidebarDrawer();
  }

  function closeProjectCreation() {
    const trigger = projectCreation?.trigger;
    setProjectCreation(undefined);
    if (trigger) requestAnimationFrame(() => {
      if (!trigger.closest("[hidden],[inert]") && trigger.getClientRects().length &&
          !document.querySelector('[aria-modal="true"]')) trigger.focus({ preventScroll: true });
    });
  }

  async function updateProjectDirectory(project: Project) {
    await queryClient.cancelQueries({ queryKey: projectsKey });
    queryClient.setQueryData<ProjectDirectory>(projectsKey, current => {
      const projects = (current?.projects ?? []).filter(item => item.id !== project.id);
      const removedProjects = (current?.removedProjects ?? []).filter(item => item.id !== project.id);
      (project.removed ? removedProjects : projects).push(project);
      return { projects, removedProjects };
    });
    void queryClient.invalidateQueries({ queryKey: projectsKey });
  }

  async function adoptFolderProject(project: Project) {
    const origin = projectCreation;
    await updateProjectDirectory(project);
    if (!origin || selectionRef.current !== origin.selection || destination.routeRef.current !== origin.route) return;
    if (origin.selection) {
      showNewChatSetup(project.id);
      return;
    }
    destination.adoptProject(origin.route, project.id);
  }

  async function newFolderProject(name?: string) {
    if (!projectCreation || getBlockedReason()) return false;
    const owner = projectCreation.selection;
    folderOpening.current = true;
    setProjectBusy(true, owner);
    try {
      const project = name === undefined ? await chooseFolderProject()
        : await api<Project>("/api/v2/projects", { name, createFolder: true });
      if (!project) return false;
      await adoptFolderProject(project);
      return true;
    } finally {
      folderOpening.current = false;
      setProjectBusy(false, owner);
    }
  }

  async function changeProjectVisibility(project: Project, removed: boolean) {
    try {
      const updated = await api<Project>("/api/v2/projects/" + encodeURIComponent(project.id) + "/visibility", {
        removed, expectedRevision: project.visibilityRevision ?? 1, confirm: true,
      });
      await updateProjectDirectory(updated);
    } catch (cause) {
      if (cause instanceof APIError && cause.code === "project_active")
        throw Error(t("请先结束项目中的活动会话，再移除项目。"));
      if (cause instanceof APIError && cause.code === "project_visibility_changed") {
        void projects.refetch();
        throw Error(t("项目列表已变化，请刷新后重试。"));
      }
      throw Error(t(removed ? "无法移除项目，请稍后重试。" : "无法恢复项目，请稍后重试。"));
    }
  }

  function openProjectRemoval(project: Project) {
    closeSidebarDrawer();
    setProjectRemovalError("");
    setProjectRemoval(project);
  }

  async function confirmProjectRemoval() {
    if (!projectRemoval || removingProject) return;
    setProjectRemovalError("");
    setRemovingProject(true);
    try {
      await changeProjectVisibility(projectRemoval, true);
      setProjectRemoval(undefined);
    } catch (cause) {
      setProjectRemovalError((cause as Error).message);
    } finally {
      setRemovingProject(false);
    }
  }

  function openProjectDeletion(project: Project) {
    closeSidebarDrawer();
    setProjectDeletionError("");
    setProjectDeletion(project);
  }

  async function confirmProjectDeletion(deleteConversations = false): Promise<boolean> {
    if (!projectDeletion || deletingProject) return false;
    setProjectDeletionError("");
    setDeletingProject(true);
    try {
      await api("/api/v2/projects/" + encodeURIComponent(projectDeletion.id) + "/delete", {
        expectedRevision: projectDeletion.visibilityRevision ?? 1,
        confirm: true,
        deleteConversations,
      });
      await queryClient.cancelQueries({ queryKey: projectsKey });
      queryClient.setQueryData<ProjectDirectory>(projectsKey, current => ({
        projects: (current?.projects ?? []).filter(item => item.id !== projectDeletion.id),
        removedProjects: (current?.removedProjects ?? []).filter(item => item.id !== projectDeletion.id),
      }));
      void queryClient.invalidateQueries({ queryKey: projectsKey });
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      setProjectDeletion(undefined);
      return true;
    } catch (cause) {
      if (cause instanceof APIError && cause.code === "project_active") {
        setProjectDeletionError(t("请先结束项目中的活动会话，再彻底删除项目。"));
      } else if (cause instanceof APIError && cause.code === "project_visibility_changed") {
        void projects.refetch();
        setProjectDeletionError(t("项目列表已变化，请刷新后重试。"));
      } else if (cause instanceof APIError && cause.message) {
        setProjectDeletionError(cause.message);
      } else {
        setProjectDeletionError(t("无法彻底删除项目，请稍后重试。"));
      }
      return false;
    } finally {
      setDeletingProject(false);
    }
  }

  return {
    projects, destinationError, projectBusy: !!projectOwners[selected], setProjectBusy, folderOpening,
    projectCreation, openProjectCreation, closeProjectCreation, newFolderProject, adoptFolderProject,
    projectRemoval, setProjectRemoval, removingProject, projectRemovalError,
    openProjectRemoval, confirmProjectRemoval, changeProjectVisibility,
    projectDeletion, setProjectDeletion, deletingProject, projectDeletionError,
    openProjectDeletion, confirmProjectDeletion,
  };
}
