// AgentHome 左侧栏包装组件：应用插话运行态衔接并向 ConversationSidebar 透传事件。
import { useMemo } from "react";
import { ConversationSidebar } from "../ConversationSidebar";
import type { Conversation, EngineBinding, Project } from "../generated";
import { filterDisplaySidebarThreads } from "./agentHomeHelpers";

export function AgentHomeSidebar({
  projects,
  removedProjects,
  threads,
  interjectionHandoff,
  selected,
  pendingApprovalFor,
  revealedChat,
  chatActive,
  sidebarDrawerOpen,
  scopeBusy,
  newChatBlockedReason,
  seen,
  error,
  onRemoveProject,
  onRestoreProject,
  onDeleteProject,
  onStartNewChat,
  onStartNewChatWithEngine,
  onOpenEngineSettings,
  onSelect,
  onConversationDeleted,
  onHideSidebar,
  onManageProjects,
  onChanged,
}: {
  projects?: Project[];
  removedProjects?: Project[];
  threads: readonly Conversation[];
  interjectionHandoff: boolean;
  selected: string;
  pendingApprovalFor?: string;
  revealedChat?: Conversation;
  chatActive: boolean;
  sidebarDrawerOpen: boolean;
  scopeBusy: boolean;
  newChatBlockedReason: string;
  seen: Record<string, number>;
  error?: string;
  onRemoveProject: (project: Project) => void;
  onRestoreProject: (project: Project) => Promise<void>;
  onDeleteProject: (project: Project) => void;
  onStartNewChat: (projectId?: string | null) => void;
  onStartNewChatWithEngine: (binding: EngineBinding, projectId?: string | null) => void;
  onOpenEngineSettings: () => void;
  onSelect: (id: string, focus?: boolean) => void;
  onConversationDeleted?: (id: string) => void;
  onHideSidebar: () => void;
  onManageProjects: () => void;
  onChanged: () => Promise<unknown>;
}) {
  const displaySidebarThreads = useMemo(
    () => filterDisplaySidebarThreads(threads, interjectionHandoff, selected),
    [threads, interjectionHandoff, selected],
  );

  return (
    <ConversationSidebar
      projects={projects}
      removedProjects={removedProjects}
      threads={displaySidebarThreads}
      selected={selected}
      pendingApprovalFor={pendingApprovalFor}
      onRemoveProject={onRemoveProject}
      onRestoreProject={onRestoreProject}
      onDeleteProject={onDeleteProject}
      onStartNewChat={onStartNewChat}
      onStartNewChatWithEngine={onStartNewChatWithEngine}
      onOpenEngineSettings={onOpenEngineSettings}
      revealedChat={revealedChat}
      onSelect={onSelect}
      onConversationDeleted={onConversationDeleted}
      conversationActive={chatActive}
      onCloseDrawer={sidebarDrawerOpen ? onHideSidebar : undefined}
      onManageProjects={onManageProjects}
      scopeBusy={scopeBusy}
      newChatBlockedReason={newChatBlockedReason}
      seen={seen}
      onChanged={onChanged}
      error={error}
    />
  );
}
