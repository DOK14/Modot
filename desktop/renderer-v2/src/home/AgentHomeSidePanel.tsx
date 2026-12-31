// AgentHome 右侧检视/多标签面板：起始页、链接页、多标签浏览器、变更审查、子 Agent、来源、工作区与关联聊天。
import { lazy, Suspense, type RefObject } from "react";
import { BrowserPane } from "../BrowserPane";
import { CodeReviewDrawer } from "../CodeReviewDrawer";
import {
  AgentOverviewPane,
  RelatedChatPane,
  SideStartPage,
  SideTabs,
  SourcesPane,
  WorkspaceSidePane,
  sideLabels,
  type SideTab,
  type WebSource,
} from "../ConversationSideTabs";
import { ConversationWorkspace, type WorktreeChoice } from "../ConversationWorkspace";
import ImageArtifactTab from "../ImageArtifactTab";
import { IsolatedDesktopPipCard } from "../IsolatedDesktopPipCard";
import { ResourceLinkOwner, type ResourceSidePage } from "../ResourceLinks";
import { useUiLanguage } from "../UiLanguage";
import type { useConversationReview } from "../useConversationReview";
import type { useConversationSideTabs } from "../useConversationSideTabs";
import type { useAgentHomeData } from "./useAgentHomeData";
import type { useAgentBrowserTabs, useAgentHomeSideControllers } from "./useAgentHomeSupport";

const LinkedFileReview = lazy(() => import("../LinkedFileReview"));
const ArtifactPreviewTab = lazy(() => import("../ArtifactPreviewTab"));

export function AgentHomeSidePanel({
  selected,
  visible,
  conversationVisible,
  data,
  sideTabs,
  browserTabs,
  sideCtrl,
  reviewState,
  web,
  linkPages,
  newTabButton,
  chosenWorktree,
  worktreePending,
  onFeedbackToDraft,
  onWorkbench,
  onOpenWeb,
  onAppendComposerDraft,
  onAddSource,
  onInvalidateScope,
}: {
  selected: string;
  visible: boolean;
  conversationVisible: boolean;
  data: ReturnType<typeof useAgentHomeData>;
  sideTabs: ReturnType<typeof useConversationSideTabs>;
  browserTabs: ReturnType<typeof useAgentBrowserTabs>;
  sideCtrl: ReturnType<typeof useAgentHomeSideControllers>;
  reviewState: ReturnType<typeof useConversationReview>;
  web: WebSource[];
  linkPages: readonly ResourceSidePage[];
  newTabButton: RefObject<HTMLButtonElement | null>;
  chosenWorktree?: WorktreeChoice & { reason?: string };
  worktreePending: boolean;
  onFeedbackToDraft: (text: string) => void;
  onWorkbench: () => void;
  onOpenWeb: (owner: string, url: URL) => void;
  onAppendComposerDraft: (owner: string, text: string) => void;
  onAddSource: () => void;
  onInvalidateScope: () => Promise<void>;
}) {
  const { t } = useUiLanguage();
  const { side, sideStates, visibleTab, closeSideTab } = sideTabs;
  const { agentBrowserTabs, setAgentBrowserTabs, removeBrowserTab, manualPages, registerManualPage } = browserTabs;
  const { handoffOwner, agentFocus, sourceFocus, openSideTab, quoteWeb } = sideCtrl;
  const { review, reviewNavigation, reviewBookmark, rememberReview, openCodeReview, closeCodeReview, inspectReviewEvidence } = reviewState;
  const { thread, related, resources, codeResources, search, runIdForOverview, agents, availableScope, setSeen } = data;
  const reviewOpen = visibleTab === "changes";

  const sideLabel = (tab: SideTab) =>
    tab.startsWith("link:")
      ? linkPages.find(page => page.id === tab.slice(5))?.label || "资源"
      : tab.startsWith("chat:")
        ? related.find(chat => chat.id === tab.slice(5))?.title || "侧边聊天"
        : t(sideLabels[tab as keyof typeof sideLabels]);

  return (
    <SideTabs state={side} labels={sideLabel} onOpen={openSideTab} onClose={closeSideTab}>
      <IsolatedDesktopPipCard
        conversationId={selected}
        visible={visible && !side.collapsed && Boolean(visibleTab)}
      />
      {visibleTab === "start" && (
        <div className="side-tab-body">
          <SideStartPage
            key={selected}
            related={related}
            hasWorkspace={!!codeResources.length}
            hasAgents={!agents.error && !!agents.data?.tasks.length}
            onTab={tab => (tab === "changes" ? openCodeReview() : openSideTab(tab))}
            onWorkbench={onWorkbench}
            onWeb={url => onOpenWeb(selected, url)}
          />
        </div>
      )}
      {linkPages.map(page => {
        const tab: SideTab = `link:${page.id}`;
        const shown = page.owner === selected && visibleTab === tab;
        return (
          <div key={page.id} className="side-tab-body" hidden={!shown}>
            {page.kind === "artifact-image" ? (
              visible && shown && <ImageArtifactTab page={page} />
            ) : page.kind === "artifact" ? (
              <Suspense fallback={<p role="status">{t("正在读取…")}</p>}>
                <ArtifactPreviewTab
                  page={page}
                  visible={visible && shown}
                  onAsk={text => onAppendComposerDraft(page.owner, text)}
                />
              </Suspense>
            ) : page.kind === "web" ? (
              <BrowserPane
                conversationId={page.owner}
                initialUrl={page.url}
                visible={visible && shown}
                onManualPage={(view, retain) => registerManualPage(page.owner, tab, view, retain)}
                onNewTab={() => {
                  setAgentBrowserTabs(old => {
                    const cur = old[page.owner];
                    return cur ? { ...old, [page.owner]: { ...cur, active: undefined } } : old;
                  });
                  openSideTab("browser");
                }}
                onClose={() => closeSideTab(tab)}
                onQuote={(text, source) => quoteWeb(page.owner, text, source)}
              />
            ) : (
              <Suspense fallback={<p role="status">正在打开文件审查…</p>}>
                <LinkedFileReview
                  key={page.target.line ?? "preview"}
                  target={page.target}
                  onReview={page.target.review?.conversationId === selected ? openCodeReview : undefined}
                  visible={visible && shown}
                />
              </Suspense>
            )}
          </div>
        );
      })}
      {Object.entries(sideStates)
        .filter(([, state]) => state.tabs.includes("browser"))
        .map(([owner]) => (
          <div key={owner} className="side-tab-body" hidden={owner !== selected || visibleTab !== "browser"}>
            <BrowserPane
              conversationId={owner}
              onManualPage={(view, retain) => {
                if (agentBrowserTabs[owner]?.tabs.length) {
                  retain();
                  setAgentBrowserTabs(old => {
                    const cur = old[owner] ?? { tabs: [] };
                    const exists = cur.tabs.some(item => item.tabId === view.tabId);
                    const nextTabs = exists
                      ? cur.tabs.map(item => (item.tabId === view.tabId ? { ...item, ...view } : item))
                      : [...cur.tabs, view];
                    return { ...old, [owner]: { active: view.tabId, tabs: nextTabs } };
                  });
                  return () => {};
                }
                return registerManualPage(owner, "browser", view, retain);
              }}
              attachedTabId={agentBrowserTabs[owner]?.active}
              agentTabs={agentBrowserTabs[owner]?.tabs}
              visible={visible && owner === selected && visibleTab === "browser"}
              onSelectAgentTab={tabId =>
                setAgentBrowserTabs(old => {
                  const cur = old[owner];
                  if (!cur) return old;
                  return { ...old, [owner]: { ...cur, active: tabId } };
                })
              }
              onNewTab={() => {
                const manual = [...manualPages.current.values()].find(
                  item => item.owner === owner && item.tab === "browser",
                );
                manual?.retain();
                setAgentBrowserTabs(old => {
                  const cur = old[owner];
                  if (cur) {
                    const hasManual = !manual || cur.tabs.some(item => item.tabId === manual.page.tabId);
                    const tabs = hasManual ? cur.tabs : [...cur.tabs, manual.page];
                    return { ...old, [owner]: { active: undefined, tabs } };
                  }
                  if (manual) return { ...old, [owner]: { active: undefined, tabs: [manual.page] } };
                  return old;
                });
              }}
              onCloseAgentTab={tabId => {
                void window.workbench?.browser?.({ operation: "close", id: tabId }).catch(() => {});
                removeBrowserTab(owner, tabId);
              }}
              onClose={() => {
                closeSideTab("browser");
                newTabButton.current?.focus();
              }}
              onQuote={(text, source) => quoteWeb(owner, text, source)}
            />
          </div>
        ))}
      {side.tabs.includes("changes") && (
        <div className="side-tab-body" hidden={!reviewOpen}>
          <CodeReviewDrawer
            key={`${selected}:${reviewNavigation}`}
            activation={reviewOpen ? reviewNavigation : undefined}
            conversationId={review?.initial?.conversationId || selected}
            runId={runIdForOverview}
            bookmark={reviewBookmark}
            onRemember={rememberReview}
            running={!!thread?.runtime?.active}
            initial={review?.initial}
            onClose={closeCodeReview}
            allowCorrections={
              !thread?.readonlyEvidence &&
              !thread?.subtaskOf &&
              (!review?.initial || review.initial.conversationId === selected)
            }
            onEvidence={inspectReviewEvidence}
            onFeedback={onFeedbackToDraft}
          />
        </div>
      )}
      {side.tabs.includes("agents") && (
        <div className="side-tab-body" hidden={visibleTab !== "agents"}>
          <AgentOverviewPane
            key={selected}
            conversationId={selected}
            query={agents}
            currentRun={runIdForOverview}
            visible={conversationVisible && visibleTab === "agents"}
            focus={agentFocus?.owner === selected ? agentFocus : undefined}
          />
        </div>
      )}
      {side.tabs.includes("sources") && (
        <div className="side-tab-body" hidden={visibleTab !== "sources"}>
          <SourcesPane
            key={selected}
            resources={resources}
            web={web}
            search={search}
            currentRun={runIdForOverview}
            focusedRun={sourceFocus?.owner === selected ? sourceFocus.run : undefined}
            onAdd={onAddSource}
          />
        </div>
      )}
      {(["git", "terminal"] as const)
        .filter(kind => side.tabs.includes(kind))
        .map(kind => (
          <div className="side-tab-body" key={selected + kind} hidden={visibleTab !== kind}>
            <WorkspaceSidePane conversationId={selected} kind={kind} resources={codeResources} />
          </div>
        ))}
      {(["environment", "handoff"] as const)
        .filter(kind => side.tabs.includes(kind))
        .map(kind => (
          <div className="side-tab-body" key={selected + kind} hidden={visibleTab !== kind}>
            <ConversationWorkspace
              conversation={selected}
              kind={kind}
              resources={codeResources}
              visible={conversationVisible && visibleTab === kind}
              active={!!thread?.runtime?.active}
              onChanged={onInvalidateScope}
              previewHandoff={handoffOwner === selected || worktreePending}
              initialSource={chosenWorktree && worktreePending ? chosenWorktree.source ?? "committed" : undefined}
              initialResourceId={
                kind === "handoff" ? chosenWorktree?.resourceId ?? availableScope?.folderResourceId : undefined
              }
            />
          </div>
        ))}
      {side.tabs
        .filter(tab => tab.startsWith("chat:"))
        .map(tab => {
          const chat = related.find(item => item.id === tab.slice(5));
          return (
            <div className="side-tab-body" key={tab} hidden={visibleTab !== tab}>
              {chat ? (
                <ResourceLinkOwner.Provider value={chat.id}>
                  <RelatedChatPane
                    chat={chat}
                    visible={visible && visibleTab === tab}
                    onRead={cursor => setSeen(old => ((old[chat.id] ?? 0) >= cursor ? old : { ...old, [chat.id]: cursor }))}
                  />
                </ResourceLinkOwner.Provider>
              ) : (
                <p>此侧边聊天已不可用。</p>
              )}
            </div>
          );
        })}
    </SideTabs>
  );
}
