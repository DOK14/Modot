export function mountAtlasMcpApp(root, { mountViewer, annotationPollMs = 4000 } = {}) {
  const createViewer = mountViewer || (typeof mountAtlasViewer === "function" ? mountAtlasViewer : null);
  if (!createViewer) throw new Error("Atlas viewer module is unavailable.");

  const host = window.parent;
  const sidebar = root.dataset.atlasEntry === "workspaces";
  const openedSidebar = root.dataset.atlasEntry === "opened-worktrees";
  const displayModes = ["inline", "fullscreen"];
  const pending = new Map();
  let requestId = 0;
  let graphRequest = 0;
  let activeMeta = null;
  let context = {};
  let hostCapabilities = {};
  let hostIsCodex = false;
  let connected = false;
  let closed = false;
  let changingMode = false;
  let reportedSize = "";
  let annWatchTimer = 0;
  let annWatchToken = 0;
  let sharedWatchTimer = 0;
  let hostPicker = null;
  let sharedPicker = null;
  let sharedToggleBtn = null;
  let hostPickerSyncLocale = null;
  let sharedPickerSyncLocale = null;
  let previousMeta = null;
  let lastUpdateDelta = null;

  const isEn = () => viewer?.getLocale?.() === "en";
  const bi = (zh, en) => (isEn() ? en : zh);

  function stopSharedWatch() {
    if (sharedWatchTimer) clearTimeout(sharedWatchTimer);
    sharedWatchTimer = 0;
  }

  function stopAnnotationWatch() {
    annWatchToken += 1;
    if (annWatchTimer) {
      clearTimeout(annWatchTimer);
      annWatchTimer = 0;
    }
  }

  function showAnnotationUpdateNotice(delta, latest) {
    lastUpdateDelta = { delta, latest };
    const message = delta > 0
      ? bi(`后台已写入 ${delta} 条新注释`, `Background agent saved ${delta} new annotation${delta === 1 ? "" : "s"}`)
      : bi("后台图谱标注已更新", "Background annotations updated");
    viewer.setUpdateNotice?.({
      message,
      actionLabel: bi("立即刷新查看", "Refresh now"),
      onAction: () => {
        lastUpdateDelta = null;
        viewer.setUpdateNotice?.(null);
        const gen = ++graphRequest;
        void showGraph({ structuredContent: latest }, gen, false);
      },
    });
  }

  function startAnnotationWatch(runId, baseRevision, baseCount) {
    stopAnnotationWatch();
    if (!runId || closed) return;
    const token = ++annWatchToken;
    let remaining = 45;
    const tick = async () => {
      if (closed || token !== annWatchToken || !activeMeta || activeMeta.runId !== runId || activeMeta.comparison) return;
      if (remaining-- <= 0) { stopAnnotationWatch(); return; }
      try {
        const latest = await readTool("atlas_read_graph", { runId });
        if (closed || token !== annWatchToken || !activeMeta || activeMeta.runId !== runId) return;
        const nextCount = Number(latest?.annotationCount || 0);
        if (latest?.revision && (latest.revision !== baseRevision || nextCount > baseCount)) {
          stopAnnotationWatch();
          const delta = Math.max(0, nextCount - baseCount);
          showAnnotationUpdateNotice(delta, latest);
          return;
        }
      } catch {
        // Ignore transient poll errors while background agent is still running.
      }
      if (!closed && token === annWatchToken) {
        annWatchTimer = setTimeout(() => { void tick(); }, Math.max(15, Number(annotationPollMs) || 4000));
        if (typeof annWatchTimer?.unref === "function") annWatchTimer.unref();
      }
    };
    annWatchTimer = setTimeout(() => { void tick(); }, Math.max(15, Number(annotationPollMs) || 4000));
    if (typeof annWatchTimer?.unref === "function") annWatchTimer.unref();
  }

  function send(message) {
    host.postMessage({ jsonrpc: "2.0", ...message }, "*");
  }

  function request(method, params, signal) {
    if (closed || signal?.aborted) {
      return Promise.reject(new DOMException(bi("图谱请求已取消", "Atlas request aborted"), "AbortError"));
    }
    const id = `atlas-${++requestId}`;
    return new Promise((resolve, reject) => {
      const finish = message => {
        pending.delete(id);
        signal?.removeEventListener("abort", cancel);
        if (message?.error) {
          const detail = message.error.message;
          reject(new Error(typeof detail === "string" && detail.trim() ? detail : bi("图谱宿主未完成请求", "Atlas host did not complete the request")));
        } else if (message) {
          resolve(message.result);
        } else {
          reject(new DOMException(bi("图谱请求已取消", "Atlas request aborted"), "AbortError"));
        }
      };
      const cancel = () => finish();
      signal?.addEventListener("abort", cancel, { once: true });
      pending.set(id, finish);
      send({ id, method, params });
    });
  }

  async function readTool(name, args, signal) {
    const result = await request("tools/call", { name, arguments: args }, signal);
    if (result?.isError) throw new Error(toolErrorText(result) || bi("图谱操作失败。", "Atlas operation failed."));
    if (!result?.structuredContent) throw new Error(bi("图谱数据不可用。", "Atlas data unavailable."));
    return result.structuredContent;
  }

  async function readSection(meta, section, { signal, symbolId, path, generation = graphRequest } = {}) {
    if (!meta || closed || signal?.aborted) throw new DOMException(bi("图谱请求已取消", "Atlas request aborted"), "AbortError");
    const scope = meta.sharedId
      ? { projectId: meta.sharedId, revision: meta.revision, section }
      : { runId: meta.runId, revision: meta.revision, section };
    if (symbolId !== undefined) scope.symbolId = symbolId;
    if (path !== undefined) scope.path = path;
    const chunks = [];
    let offset = 0;
    while (offset !== null) {
      const toolName = meta.sharedId ? "atlas_read_shared_project_page" : "atlas_read_graph_page";
      const page = await readTool(toolName, { ...scope, offset }, signal);
      if (generation !== graphRequest || closed || signal?.aborted) {
        throw new DOMException(bi("图谱请求已取消", "Atlas request aborted"), "AbortError");
      }
      if (
        Object.entries(scope).some(([key, value]) => page[key] !== value)
        || page.offset !== offset
        || typeof page.chunk !== "string"
        || (page.nextOffset !== null && (!Number.isSafeInteger(page.nextOffset) || page.nextOffset <= offset))
      ) {
        throw new Error(bi("图谱分页与当前版本不一致，请刷新后重试。", "Graph pagination revision mismatch. Please refresh."));
      }
      chunks.push(page.chunk);
      offset = page.nextOffset;
    }
    return JSON.parse(chunks.join(""));
  }

  function requestedMode() {
    return context.displayMode === "fullscreen" ? "inline" : "fullscreen";
  }

  function syncDisplayModeAction() {
    const target = requestedMode();
    const canSwitch = Boolean(context.availableDisplayModes?.includes(target));
    viewer.setDisplayModeAction(
      canSwitch ? (target === "inline" ? bi("返回对话", "Inline") : bi("全屏", "Fullscreen")) : null,
      changingMode,
    );
  }

  function syncSubBarLocale() {
    if (sharedToggleBtn) {
      sharedToggleBtn.textContent = sharedPicker
        ? bi("返回会话图谱", "Back to Session")
        : bi("共享项目", "Shared Projects");
    }
    if (sharedPickerSyncLocale) sharedPickerSyncLocale();
    if (hostPickerSyncLocale) hostPickerSyncLocale();
  }

  function applyContext(update) {
    context = { ...context, ...update };
    if (typeof context.locale === "string" && context.locale) {
      viewer.setLocale?.(context.locale, { fromHost: true });
    }
    const dims = context.containerDimensions || {};
    const flexibleInline = context.displayMode !== "fullscreen" && dims.height === undefined;
    root.style.minHeight = flexibleInline ? `${Math.min(520, dims.maxHeight ?? 520)}px` : "";
    syncDisplayModeAction();
    if (context.theme === "light" || context.theme === "dark") {
      viewer.setTheme?.(context.theme, { fromHost: true });
    }
    const vars = context.styles?.variables;
    if (vars && typeof vars === "object" && root.style && typeof root.style.setProperty === "function") {
      for (const [k, v] of Object.entries(vars)) {
        if (typeof k === "string" && k.startsWith("--font-") && typeof v === "string") {
          root.style.setProperty(k, v);
        }
      }
    }
  }

  async function selectTimelineScope(scope) {
    if (!activeMeta || activeMeta.sharedId) return;
    stopAnnotationWatch();
    lastUpdateDelta = null;
    viewer.setUpdateNotice?.(null);
    const runId = activeMeta.comparison ? activeMeta.comparison.originalRunId : activeMeta.runId;
    const gen = ++graphRequest;
    viewer.setBusy(true);
    viewer.setStatus(bi("正在切换时间片…", "Switching timeline scope…"));
    try {
      const switched = await readTool("atlas_select_scope", { runId, scope });
      if (!closed && gen === graphRequest) {
        await showGraph({ structuredContent: switched }, gen, false);
      }
    } catch (error) {
      if (!closed && gen === graphRequest) viewer.setStatus(error.message, true);
    } finally {
      if (!closed && gen === graphRequest) viewer.setBusy(false);
    }
  }

  root.classList.add("at-root");
  const viewer = createViewer({
    root,
    onLocaleChange() {
      syncDisplayModeAction();
      syncSubBarLocale();
      if (lastUpdateDelta) showAnnotationUpdateNotice(lastUpdateDelta.delta, lastUpdateDelta.latest);
    },
    loadSymbols(signal) {
      return readSection(activeMeta, "symbols", { signal });
    },
    loadFileSymbols(path, signal) {
      return readSection(activeMeta, "fileSymbols", { signal, path });
    },
    searchGraph(query, filter, signal) {
      if (!activeMeta) return Promise.resolve({ results: [], totalMatched: 0 });
      if (activeMeta.sharedId) {
        return readTool("atlas_search_shared_project", {
          projectId: activeMeta.sharedId, revision: activeMeta.revision, query, filter, limit: 40,
        }, signal);
      }
      return readTool("atlas_search", { runId: activeMeta.runId, query, filter, limit: 40 }, signal);
    },
    loadSource(symbolId, signal) {
      if (activeMeta?.sharedId) {
        throw new Error(bi("从宿主项目打开对应工作树后可读源码。", "Open this repository from your host chat worktree to inspect source code."));
      }
      return readSection(activeMeta, "source", { signal, symbolId });
    },
    loadDiff(path, signal) {
      if (activeMeta?.sharedId) {
        throw new Error(bi("从宿主项目打开对应工作树后可读差异。", "Open this repository from your host chat worktree to inspect diffs."));
      }
      return readSection(activeMeta, "diff", { signal, path });
    },
    loadSymbolDiff(symbolId, signal) {
      if (activeMeta?.sharedId) {
        throw new Error(bi("从宿主项目打开对应工作树后可读差异。", "Open this repository from your host chat worktree to inspect symbol diffs."));
      }
      return readSection(activeMeta, "symbolDiff", { signal, symbolId });
    },
    onSelectScope: selectTimelineScope,
    async onPinBaseline(title) {
      if (!activeMeta || activeMeta.comparison || activeMeta.sharedId) return;
      const runId = activeMeta.runId;
      const gen = ++graphRequest;
      viewer.setBusy(true);
      viewer.setProgress?.({
        step: 2,
        totalSteps: 3,
        percent: 45,
        stage: "pin",
        label: bi("正在封存当前状态为干净基线…", "Pinning current state as a clean baseline…"),
        detail: bi("不触碰 Git 提交历史", "Without touching Git commit history"),
      });
      try {
        const pinned = await readTool("atlas_pin_baseline", title ? { runId, title } : { runId });
        if (!closed && gen === graphRequest) {
          await showGraph({ structuredContent: pinned }, gen, false);
          if (!closed && gen === graphRequest) {
            const pinnedTitle = pinned.title || bi("已封存干净基线", "Pinned clean baseline");
            viewer.setStatus(bi(
              `已封存基线「${pinnedTitle}」（${pinned.fileCount ?? 0} 个源码文件），后续改动将从此起点干净比对。`,
              `Pinned baseline "${pinnedTitle}" (${pinned.fileCount ?? 0} source files). Future edits will diff cleanly from here.`,
            ));
          }
        }
      } catch (error) {
        if (!closed && gen === graphRequest) {
          viewer.setProgress?.(null);
          viewer.setStatus(error.message, true);
        }
      } finally {
        if (!closed && gen === graphRequest) viewer.setBusy(false);
      }
    },
    async onRefresh() {
      if (activeMeta?.comparison?.kind === "repositoryTurn") {
        return selectTimelineScope(activeMeta.comparison.scopeId);
      }
      if (!activeMeta || activeMeta.comparison) return;
      if (activeMeta.sharedId) {
        if (sharedPicker) await openSharedProject(activeMeta.sharedId);
        return;
      }
      stopAnnotationWatch();
      lastUpdateDelta = null;
      viewer.setUpdateNotice?.(null);
      const runId = activeMeta.runId;
      const gen = ++graphRequest;
      viewer.setBusy(true);
      viewer.setProgress?.({
        step: 1,
        totalSteps: 5,
        percent: 8,
        stage: "init",
        label: bi("启动增量刷新…", "Starting incremental refresh…"),
        detail: "",
      });
      try {
        const initial = await readTool("atlas_refresh_graph", { runId, asyncMode: true });
        const finalRes = await pollScanJob(initial, gen);
        if (!closed && gen === graphRequest && finalRes) {
          await showGraph({ structuredContent: finalRes }, gen, false);
        }
      } catch (error) {
        if (!closed && gen === graphRequest) {
          viewer.setProgress?.(null);
          viewer.setStatus(error.message, true);
        }
      } finally {
        if (!closed && gen === graphRequest) viewer.setBusy(false);
      }
    },
    async onDispatchAgent(prompt, { target = "new" } = {}) {
      if (activeMeta?.sharedId) {
        return {
          ok: false,
          error: bi("请先从宿主项目打开对应工作树，再更新白话。", "Open this repository from your host chat worktree before updating annotations."),
        };
      }
      if (!hostCapabilities?.message) {
        return { ok: false, unsupported: true };
      }
      const sendMsg = async wantBg => {
        const params = {
          role: "user",
          content: [{ type: "text", text: String(prompt || "") }],
        };
        if (wantBg) {
          params._meta = { "com.google.antigravity/message": { target: "new" } };
        }
        return request("ui/message", params);
      };
      const wantBg = target === "new" && !hostIsCodex;
      let result = await sendMsg(wantBg);
      if (result?.isError && wantBg) {
        result = await sendMsg(false);
      }
      if (result?.isError) {
        return { ok: false, error: bi("宿主拒绝了派发请求。", "Host declined the agent dispatch request.") };
      }
      if (activeMeta && !activeMeta.comparison) {
        startAnnotationWatch(activeMeta.runId, activeMeta.revision, Number(activeMeta.annotationCount || 0));
      }
      return {
        ok: true,
        conversationId: result?._meta?.["com.google.antigravity/message"]?.conversationId || null,
      };
    },
    async onToggleDisplayMode() {
      if (changingMode) return;
      const target = requestedMode();
      if (!context.availableDisplayModes?.includes(target)) return;
      changingMode = true;
      syncDisplayModeAction();
      try {
        const result = await request("ui/request-display-mode", { mode: target });
        if (displayModes.includes(result?.mode)) applyContext({ displayMode: result.mode });
      } catch {
        if (!closed) viewer.setStatus(bi("宿主暂未切换显示模式。", "Host did not switch display mode."), true);
      } finally {
        changingMode = false;
        if (!closed) syncDisplayModeAction();
      }
    },
  });

  function notifySize() {
    if (!connected) return;
    const rect = root.getBoundingClientRect();
    const width = Math.ceil(rect.width);
    const height = Math.ceil(rect.height);
    const size = `${width}x${height}`;
    if (!width || !height || size === reportedSize) return;
    reportedSize = size;
    send({ method: "ui/notifications/size-changed", params: { width, height } });
  }

  async function pollScanJob(initial, gen) {
    if (!initial || initial.state !== "pending" || !initial.jobId) return initial;
    let current = initial;
    while (!closed && gen === graphRequest && current.state === "pending") {
      if (current.progress) viewer.setProgress?.(current.progress);
      await new Promise(resolve => setTimeout(resolve, 180));
      if (closed || gen !== graphRequest) return null;
      current = await readTool("atlas_poll_job", { jobId: current.jobId });
    }
    if (closed || gen !== graphRequest) return null;
    if (current.progress) viewer.setProgress?.(current.progress);
    return current.result || current;
  }

  async function checkForWorktreeChanges(runId, gen) {
    const isCurrent = () => !closed && gen === graphRequest && activeMeta?.runId === runId;
    let updateId;
    try {
      if (!isCurrent()) return;
      viewer.setBusy(true);
      viewer.setProgress?.({
        step: 1,
        totalSteps: 5,
        percent: 12,
        stage: "git",
        label: bi("核对工作区文件变动…", "Checking workspace file changes…"),
        detail: "",
      });
      while (isCurrent()) {
        const update = await readTool(
          "atlas_update_worktree",
          updateId ? { runId, updateId } : { runId },
        );
        if (!isCurrent()) return;
        if (update.runId !== runId || !update.updateId || (updateId && update.updateId !== updateId)) {
          throw new Error(bi("图谱更新回执与当前工作树不一致。", "Graph update receipt does not match the active worktree."));
        }
        updateId = update.updateId;
        if (update.progress) viewer.setProgress?.(update.progress);
        if (update.state === "done") {
          if (update.changed === true) {
            await showGraph({ structuredContent: update }, gen, true);
          }
          if (isCurrent()) {
            viewer.setProgress?.(null);
            viewer.setStatus("");
          }
          return;
        }
        if (update.state !== "pending") throw new Error(bi("图谱更新状态不可用。", "Graph update status unavailable."));
        await new Promise(resolve => setTimeout(resolve, 250));
      }
    } catch (error) {
      if (isCurrent()) {
        viewer.setProgress?.(null);
        viewer.setStatus(`${bi("核对文件变化失败", "Failed to verify file changes")} · ${error.message}`, true);
      }
    } finally {
      if (isCurrent()) viewer.setBusy(false);
    }
  }

  async function showGraph(result, gen = ++graphRequest, quiet = false) {
    const initial = result?.structuredContent;
    if (result?.isError || typeof initial?.runId !== "string" || !initial.runId) {
      viewer.setProgress?.(null);
      viewer.setStatus(toolErrorText(result) || bi("没有可显示的图谱。", "No graph available to display."), true);
      return false;
    }
    if (initial.sharedPreview) {
      try {
        await showSharedGraph(initial.sharedPreview, gen, initial.runId);
        if (closed || gen !== graphRequest) return false;
      } catch {
        // A replacement shared revision can race the first page; continue in the worktree.
        if (closed || gen !== graphRequest) return false;
        activeMeta = { runId: initial.runId };
      }
      void checkForWorktreeChanges(initial.runId, gen);
      return true;
    }
    if (!quiet) {
      viewer.setProgress?.({
        step: 5,
        totalSteps: 5,
        percent: 94,
        stage: "fetch",
        label: bi("正在拉取图谱与时间线数据…", "Loading graph and timeline data…"),
        detail: initial.projectName || "",
      });
    }
    try {
      const meta = await readTool("atlas_read_graph", { runId: initial.runId });
      if (gen !== graphRequest || closed) return false;
      if (meta.runId !== initial.runId || typeof meta.revision !== "string" || !meta.revision) {
        throw new Error(bi("图谱版本信息不可用。", "Graph revision metadata unavailable."));
      }
      const overview = await readSection(meta, "overview", { generation: gen });
      if (gen !== graphRequest || closed) return false;
      const timeline = await readSection(meta, "timeline", { generation: gen }).catch(() => null);
      if (gen !== graphRequest || closed) return false;
      activeMeta = meta;
      applyViewerCapabilities();
      viewer.setProgress?.(null);
      viewer.setStatus("");
      viewer.setGraph({
        runId: meta.runId,
        revision: meta.revision,
        activeScope: meta.activeScope || timeline?.activeScope || "working",
        projectName: meta.projectName,
        worktreePath: meta.worktreePath,
        overview,
        timeline,
        gitChangeCount: meta.gitChangeCount ?? 0,
        hasGit: Boolean(meta.hasGit),
        canCompareMaster: Boolean(meta.canCompareMaster),
      });
      if (initial.cached === true && !meta.comparison) {
        void checkForWorktreeChanges(meta.runId, gen);
      }
      return true;
    } catch (error) {
      if (gen === graphRequest && !closed) {
        viewer.setProgress?.(null);
        if (quiet) throw error;
        viewer.setStatus(error.message, true);
      }
      return false;
    }
  }

  function resetGraph(notice) {
    const gen = ++graphRequest;
    stopSharedWatch();
    activeMeta = null;
    viewer.setBusy(false);
    viewer.setProgress?.(null);
    viewer.setStatus("");
    viewer.setGraph(null, notice);
    return gen;
  }

  // ---------------- Sidebar Pickers (Mounted via Formal viewer.setSubBar Slot) ----------------
  function applyViewerCapabilities() {
    const canMsg = Boolean(hostCapabilities?.message) && !activeMeta?.sharedId;
    viewer.setHostCapabilities?.({
      canDispatchAgent: canMsg,
      canDispatchBackground: canMsg && !hostIsCodex,
    });
  }

  function renderSubBar() {
    const controls = document.createElement("div");
    controls.className = "at-picker";
    const shared = document.createElement("button");
    shared.type = "button";
    shared.className = "at-btn";
    shared.dataset.atlasSharedProjects = "true";
    shared.textContent = sharedPicker
      ? bi("返回会话图谱", "Back to Session")
      : bi("共享项目", "Shared Projects");
    shared.setAttribute("aria-pressed", String(Boolean(sharedPicker)));
    shared.addEventListener("click", () => {
      if (sharedPicker) {
        sharedPicker = null;
        sharedPickerSyncLocale = null;
        const earlier = previousMeta;
        previousMeta = null;
        const gen = resetGraph(bi("请从会话或共享项目选择图谱。", "Select a graph from chats or shared projects."));
        renderSubBar();
        if (earlier) void showGraph({ structuredContent: earlier }, gen);
      } else {
        showSharedPicker();
      }
    });
    sharedToggleBtn = shared;
    controls.append(shared);
    const picker = sharedPicker || hostPicker;
    if (picker) controls.append(picker);
    viewer.setSubBar(controls);
  }

  function setHostPicker(picker) {
    hostPicker = picker;
    if (!sharedPicker) renderSubBar();
  }

  function showSharedPicker() {
    previousMeta = activeMeta?.sharedId
      ? { runId: activeMeta.runId, sharedPreview: activeMeta.sharedProject }
      : activeMeta;
    stopAnnotationWatch();
    resetGraph(bi("选择共享项目即可预览首图。", "Choose a shared project to preview its graph."));
    const picker = document.createElement("div");
    sharedPicker = picker;
    picker.className = "at-picker";
    const select = createSelect(picker, bi("共享项目", "Shared"), bi("选择项目与工作树", "Select project & worktree"));
    const selectLabel = select.parentElement?.firstChild;
    select.dataset.atlasSharedProject = "true";
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "at-btn";
    copy.dataset.atlasCopyPath = "true";
    copy.textContent = bi("复制路径", "Copy Path");
    copy.disabled = true;
    const sourcePath = document.createElement("input");
    sourcePath.type = "text";
    sourcePath.readOnly = true;
    sourcePath.hidden = true;
    sourcePath.setAttribute("aria-label", bi("检出目录", "Checkout path"));
    sourcePath.dataset.atlasSharedPath = "true";
    picker.append(copy, sourcePath);

    sharedPickerSyncLocale = () => {
      if (selectLabel) selectLabel.textContent = bi("共享项目", "Shared");
      if (select.options[0]) select.options[0].text = bi("选择项目与工作树", "Select project & worktree");
      copy.textContent = bi("复制路径", "Copy Path");
      sourcePath.setAttribute("aria-label", bi("检出目录", "Checkout path"));
    };

    renderSubBar();

    select.addEventListener("change", () => {
      copy.disabled = !select.value;
      sourcePath.hidden = true;
      sourcePath.value = "";
      if (select.value) void openSharedProject(select.value);
      else resetGraph(bi("选择共享项目即可预览首图。", "Choose a shared project to preview its graph."));
    });

    copy.addEventListener("click", async () => {
      const pathname = activeMeta?.sharedProject?.path;
      if (!pathname) return;
      try {
        await window.navigator.clipboard.writeText(pathname);
        viewer.setStatus(bi("路径已复制。", "Path copied."));
      } catch {
        sourcePath.value = pathname;
        sourcePath.hidden = false;
        sourcePath.focus();
        sourcePath.select();
        if (document.execCommand?.("copy")) viewer.setStatus(bi("路径已复制。", "Path copied."));
        else viewer.setStatus(bi("按 Ctrl+C 或 ⌘C 复制所选路径。", "Press Ctrl+C or ⌘C to copy the selected path."));
      }
    });

    void readTool("atlas_list_shared_projects", {}).then(({ projects }) => {
      if (closed || sharedPicker !== picker) return;
      const rows = Array.isArray(projects) ? projects : [];
      for (const project of rows) {
        const label = [project.name, project.branch, project.path, project.available ? "" : bi("目录已移动", "Path moved")]
          .filter(Boolean).join(" · ");
        select.add(new Option(label, project.id));
      }
      select.disabled = rows.length === 0;
      viewer.setStatus(rows.length ? "" : bi("还没有宿主发布共享图谱。", "No host has published a shared graph yet."));
    }).catch(error => {
      if (!closed && sharedPicker === picker) viewer.setStatus(error.message, true);
    });
  }

  async function showSharedGraph(project, gen, warmRunId) {
    const meta = {
      runId: warmRunId || ("shared:" + project.id),
      sharedId: project.id,
      revision: project.revision,
      sharedProject: project,
    };
    const overview = await readSection(meta, "overview", { generation: gen });
    if (closed || gen !== graphRequest) return;
    activeMeta = meta;
    applyViewerCapabilities();
    viewer.setGraph({
      ...meta,
      activeScope: "working",
      projectName: project.name,
      worktreePath: project.path,
      overview,
      hasGit: false,
      canCompareMaster: false,
    });
    viewer.setProgress?.(null);
    viewer.setStatus(
      project.available === false
        ? bi("已预览共享图谱 · 原检出目录不可用", "Previewing shared graph · Original checkout unavailable")
        : warmRunId
          ? bi("已打开共享图谱 · 正在核对工作树", "Opened shared graph · Verifying live worktree")
          : `${bi("共享图谱", "Shared graph")} · ${project.host}`,
    );
  }

  function watchSharedProject() {
    stopSharedWatch();
    const meta = activeMeta;
    if (!sharedPicker || !meta?.sharedId) return;
    sharedWatchTimer = setTimeout(async () => {
      sharedWatchTimer = 0;
      try {
        const project = await readTool("atlas_open_shared_project", { projectId: meta.sharedId });
        if (!closed && activeMeta === meta && project.revision !== meta.revision) {
          await showSharedGraph(project, ++graphRequest);
        }
      } catch {
        // Another publisher may replace the preview while the host is reading it.
      } finally {
        if (!closed && activeMeta?.sharedId === meta.sharedId) watchSharedProject();
      }
    }, Math.max(15, Number(annotationPollMs) || 4000));
    if (typeof sharedWatchTimer?.unref === "function") sharedWatchTimer.unref();
  }

  async function openSharedProject(projectId) {
    const gen = resetGraph(bi("正在读取共享图谱…", "Loading shared graph…"));
    viewer.setBusy(true);
    try {
      const project = await readTool("atlas_open_shared_project", { projectId });
      if (!closed && gen === graphRequest) {
        await showSharedGraph(project, gen);
        if (!closed && gen === graphRequest) watchSharedProject();
      }
    } catch (error) {
      if (!closed && gen === graphRequest) viewer.setStatus(error.message, true);
    } finally {
      if (!closed && gen === graphRequest) viewer.setBusy(false);
    }
  }

  let openedSelection = "";
  let openedRowsKey = "";

  function showOpenedWorktrees(rows) {
    if (!Array.isArray(rows)) return;
    const key = JSON.stringify(rows);
    if (key === openedRowsKey) return;
    openedRowsKey = key;
    if (!rows.length) {
      openedSelection = "";
      hostPickerSyncLocale = null;
      setHostPicker(null);
      if (!sharedPicker) {
        resetGraph(bi("还没有打开过的图谱。先在项目会话里打开一次 Atlas。", "No graphs opened yet. Open Atlas inside a project chat first."));
      }
      return;
    }
    const picker = document.createElement("div");
    picker.className = "at-picker";
    const select = createSelect(picker, bi("已打开的工作树", "Opened Worktrees"), bi("选择工作树", "Select worktree"));
    const selectLabel = select.parentElement?.firstChild;
    select.dataset.atlasOpenedWorktree = "true";
    for (const row of rows) {
      select.add(new Option(row.branch ? `${row.branch} · ${row.path}` : row.path, row.runId));
    }
    select.disabled = false;
    hostPickerSyncLocale = () => {
      if (selectLabel) selectLabel.textContent = bi("已打开的工作树", "Opened Worktrees");
      if (select.options[0]) select.options[0].text = bi("选择工作树", "Select worktree");
    };
    setHostPicker(picker);

    const onSelect = () => {
      const row = rows.find(item => item.runId === select.value);
      openedSelection = row?.runId || "";
      select.title = row?.path || "";
      const gen = resetGraph(row ? bi("正在打开已保存的图谱…", "Opening saved graph…") : bi("请选择工作树。", "Select a worktree."));
      if (row) void showGraph({ structuredContent: { ...row, cached: true } }, gen);
    };
    select.addEventListener("change", onSelect);
    const prev = rows.find(row => row.runId === openedSelection);
    if (prev) {
      select.value = prev.runId;
      select.title = prev.path;
      return;
    }
    select.value = rows.length === 1 ? rows[0].runId : "";
    if (!sharedPicker) onSelect();
  }

  function showWorkspacePicker() {
    resetGraph(bi("请选择会话和工作树。", "Select a chat and worktree."));
    const picker = document.createElement("div");
    picker.className = "at-picker";
    const chat = createSelect(picker, bi("会话", "Chat"), bi("选择会话", "Select chat"));
    const chatLabel = chat.parentElement?.firstChild;

    const wtGroup = document.createElement("div");
    wtGroup.className = "at-picker-worktrees";
    const wtSelected = document.createElement("span");
    wtSelected.className = "at-picker-selected";
    const wtToggle = document.createElement("button");
    wtToggle.type = "button";
    wtToggle.className = "at-btn";
    wtToggle.textContent = bi("切换工作树", "Switch worktree");
    wtToggle.setAttribute("aria-expanded", "false");
    wtGroup.append(wtSelected, wtToggle);
    const worktree = createSelect(wtGroup, bi("工作树", "Worktree"), bi("选择工作树", "Select worktree"));
    const wtField = worktree.parentElement;
    const wtLabel = wtField?.firstChild;
    picker.append(wtGroup);

    const more = document.createElement("button");
    more.type = "button";
    more.className = "at-btn";
    more.hidden = true;
    picker.append(more);
    setHostPicker(picker);

    const treeMap = new Map();
    let choosing = false;
    let cursor;
    let moreIsRetry = false;
    const isCurrent = gen => !closed && gen === graphRequest;
    const treeTag = tree => tree.current ? bi("会话正在用", "Active") : tree.remembered ? bi("上次打开", "Last opened") : "";

    function renderWorktreeControls() {
      const picked = treeMap.get(worktree.value);
      wtSelected.hidden = !picked;
      wtSelected.textContent = picked ? `${treeTag(picked) || bi("当前", "Current")} · ${picked.branch || picked.path}` : "";
      wtSelected.title = picked?.path || "";
      wtToggle.hidden = !picked || treeMap.size < 2;
      wtToggle.setAttribute("aria-expanded", String(choosing));
      wtField.hidden = Boolean(picked) && !choosing;
    }

    hostPickerSyncLocale = () => {
      if (chatLabel) chatLabel.textContent = bi("会话", "Chat");
      if (chat.options[0]) chat.options[0].text = bi("选择会话", "Select chat");
      if (wtLabel) wtLabel.textContent = bi("工作树", "Worktree");
      if (worktree.options[0]) worktree.options[0].text = bi("选择工作树", "Select worktree");
      wtToggle.textContent = bi("切换工作树", "Switch worktree");
      more.textContent = moreIsRetry ? bi("重试", "Retry") : bi("更多会话", "More chats");
      renderWorktreeControls();
    };

    wtToggle.addEventListener("click", () => {
      choosing = !choosing;
      renderWorktreeControls();
      if (choosing) worktree.focus();
    });
    renderWorktreeControls();

    async function loadChats() {
      more.disabled = true;
      if (!sharedPicker) viewer.setStatus(bi("正在加载会话…", "Loading chats…"));
      try {
        const page = await readTool("atlas_list_chats", cursor ? { cursor } : {});
        if (closed) return;
        const seen = new Set(Array.from(chat.options, opt => opt.value));
        for (const thread of page.threads) {
          if (seen.has(thread.id)) continue;
          const date = thread.updatedAt ? new Date(thread.updatedAt) : null;
          const updated = date && Number.isFinite(date.getTime()) ? date.toLocaleString() : "";
          const label = [thread.title || bi("未命名会话", "Untitled chat"), updated, thread.cwd].filter(Boolean).join(" · ");
          chat.add(new Option(label, thread.id));
          seen.add(thread.id);
        }
        cursor = page.nextCursor;
        chat.disabled = chat.options.length === 1;
        if (!sharedPicker) viewer.setStatus(chat.disabled && !cursor ? bi("没有可用的本机会话。", "No local chats available.") : "");
        moreIsRetry = false;
        more.textContent = bi("更多会话", "More chats");
        more.hidden = !cursor;
      } catch (error) {
        if (closed) return;
        if (!sharedPicker) viewer.setStatus(error.message, true);
        moreIsRetry = true;
        more.textContent = bi("重试", "Retry");
        more.hidden = false;
      } finally {
        more.disabled = false;
      }
    }

    async function openSelectedWorktree() {
      const threadId = chat.value;
      const worktreeId = worktree.value;
      choosing = false;
      renderWorktreeControls();
      const gen = resetGraph("");
      if (!worktreeId) {
        viewer.setStatus(bi("请选择要打开的工作树。", "Select a worktree to open."));
        return;
      }
      viewer.setProgress?.({
        step: 1,
        totalSteps: 5,
        percent: 6,
        stage: "init",
        label: bi("正在打开工作树…", "Opening worktree…"),
        detail: treeMap.get(worktreeId)?.branch || "",
      });
      try {
        const initial = await readTool("atlas_open_worktree", { threadId, worktreeId, asyncMode: true });
        if (!isCurrent(gen)) return;
        const resolved = await pollScanJob(initial, gen);
        if (!isCurrent(gen) || !resolved) return;
        const ok = await showGraph({ structuredContent: resolved }, gen);
        if (!ok && isCurrent(gen)) {
          worktree.value = "";
          renderWorktreeControls();
        }
      } catch (error) {
        if (!isCurrent(gen)) return;
        viewer.setProgress?.(null);
        worktree.value = "";
        renderWorktreeControls();
        viewer.setStatus(error.message, true);
      }
    }

    chat.addEventListener("change", async () => {
      const threadId = chat.value;
      worktree.options.length = 1;
      worktree.value = "";
      worktree.disabled = true;
      treeMap.clear();
      choosing = false;
      renderWorktreeControls();
      const gen = resetGraph(threadId ? bi("正在读取工作树…", "Loading worktrees…") : bi("请选择会话和工作树。", "Select a chat and worktree."));
      if (!threadId) return;
      try {
        const result = await readTool("atlas_list_worktrees", { threadId });
        if (!isCurrent(gen)) return;
        const inUse = result.worktrees.filter(t => t.current === true);
        const others = result.worktrees.filter(t => t.current !== true);
        for (const tree of [...inUse, ...others]) {
          const committed = Number.isFinite(tree.committedAt)
            ? `${bi("提交 ", "Commit ")}${new Date(tree.committedAt * 1000).toLocaleString(undefined, { dateStyle: "short", timeStyle: "short" })}`
            : null;
          const label = [treeTag(tree), tree.branch, committed, tree.path].filter(Boolean).join(" · ");
          worktree.add(new Option(label || tree.id, tree.id));
          treeMap.set(tree.id, tree);
        }
        worktree.disabled = worktree.options.length === 1;
        const auto = inUse.length === 1 ? inUse[0] : others.find(t => t.remembered === true);
        if (auto) {
          worktree.value = auto.id;
          void openSelectedWorktree();
        } else {
          resetGraph(result.notice || (worktree.disabled ? bi("这个会话没有可用的 Git 工作树。", "No Git worktrees available for this chat.") : bi("请选择要打开的工作树。", "Select a worktree to open.")));
        }
      } catch (error) {
        if (!isCurrent(gen)) return;
        chat.value = "";
        viewer.setStatus(error.message, true);
      }
    });

    worktree.addEventListener("change", openSelectedWorktree);
    more.addEventListener("click", loadChats);
    void loadChats();
  }

  // ---------------- Host JSON-RPC Message Loop ----------------
  const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(notifySize) : null;

  function receive(event) {
    const message = event.data;
    if (event.source !== host || message?.jsonrpc !== "2.0") return;
    if (!message.method) {
      pending.get(message.id)?.(message);
    } else if (message.method === "ui/notifications/tool-result" && connected) {
      if (sharedPicker) return;
      if (openedSidebar && !message.params?.isError) {
        showOpenedWorktrees(message.params?.structuredContent?.openedWorktrees);
      } else if (!sidebar) {
        void showGraph(message.params);
      }
    } else if (message.method === "ui/notifications/host-context-changed" && connected) {
      applyContext(message.params);
    } else if (message.method === "ui/notifications/tool-cancelled" && connected && !sidebar) {
      graphRequest++;
      viewer.setBusy(false);
      viewer.setStatus(bi("本次图谱操作已取消。", "Atlas operation cancelled."), true);
    } else if (message.method === "ui/resource-teardown") {
      stopAnnotationWatch();
      stopSharedWatch();
      closed = true;
      connected = false;
      observer?.disconnect();
      window.removeEventListener("message", receive);
      for (const finish of pending.values()) finish();
      viewer.destroy();
      send({ id: message.id, result: {} });
    } else if (message.method === "ping" && message.id !== undefined) {
      send({ id: message.id, result: {} });
    }
  }

  if (host === window) {
    viewer.setStatus(bi("请从支持 MCP Apps 的桌面客户端打开 Atlas 图谱。", "Open Modot Atlas from a desktop client that supports MCP Apps."), true);
    const origDestroy = viewer.destroy;
    viewer.destroy = () => {
      stopAnnotationWatch();
      stopSharedWatch();
      closed = true;
      origDestroy();
    };

    return viewer;
  }
  viewer.setStatus(bi("正在连接图谱宿主…", "Connecting to MCP App host…"));
  window.addEventListener("message", receive);
  request("ui/initialize", {
    appInfo: { name: "Modot Atlas", version: "0.3.0" },
    appCapabilities: { availableDisplayModes: displayModes },
    protocolVersion: "2026-01-26",
  }).then(result => {
    if (closed) return;
    if (!result?.protocolVersion) throw new Error(bi("图谱宿主初始化失败", "MCP App host initialization failed"));
    hostCapabilities = result.hostCapabilities || {};
    const hostName = String(result.hostInfo?.name || "").toLowerCase();
    hostIsCodex = hostName.includes("codex") || hostName.includes("openai");
    applyViewerCapabilities();
    applyContext(result.hostContext);
    connected = true;
    if (!sidebar) viewer.setStatus(openedSidebar ? bi("正在查找已打开的工作树…", "Finding opened worktrees…") : bi("等待项目图谱…", "Waiting for project graph…"));
    send({ method: "ui/notifications/initialized" });
    observer?.observe(root);
    renderSubBar();
    if (sidebar) showWorkspacePicker();
    if (openedSidebar) {
      void readTool("atlas_home", {}).then(res => {
        if (!closed && !openedRowsKey) showOpenedWorktrees(res.openedWorktrees);
      }).catch(error => {
        if (!closed && !openedRowsKey) viewer.setStatus(error.message, true);
      });
    }
  }).catch(() => {
    if (!closed) viewer.setStatus(bi("无法连接图谱宿主，请重新打开。", "Unable to connect to MCP App host. Please reopen."), true);
  });

  const origDestroy = viewer.destroy;
  viewer.destroy = () => {
    stopAnnotationWatch();
    stopSharedWatch();
    closed = true;
    origDestroy();
  };

  return viewer;
}

function toolErrorText(result) {
  const notice = result?.structuredContent?.notice;
  if (typeof notice === "string" && notice.trim()) return notice;
  const blocks = result?.content;
  if (!Array.isArray(blocks)) return undefined;
  return blocks.find(item => item?.type === "text" && typeof item.text === "string" && item.text.trim())?.text;
}

function createSelect(parent, label, placeholder) {
  const field = document.createElement("label");
  const select = document.createElement("select");
  select.add(new Option(placeholder, ""));
  select.disabled = true;
  field.append(label, select);
  parent.append(field);
  return select;
}

if (typeof document !== "undefined") {
  const mountNode = document.getElementById("atlas-app-root");
  if (mountNode) mountAtlasMcpApp(mountNode);
}
