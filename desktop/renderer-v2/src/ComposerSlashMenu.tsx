// 对话输入框 `/` 斜杠命令浮层与统一键盘/发送期展开控制器。
// 同时复用于活跃会话输入框（AgentHome）与新建对话页（NewConversationSetup）。

import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent, type RefObject } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  expandSlashCommand,
  installationIsCurrent,
  localSkill,
  packageSkill,
  readSkillDraft,
  refreshInstalledCatalog,
  useExternalMcpServers,
  useInstalledPackages,
  useLocalSkills,
  useSlashCommands,
} from "./extensionCatalog";
import { githubConnection } from "./githubIntegration";
import {
  buildSlashItems,
  buildSlashMcpPrompt,
  filterSlashItems,
  parseSlashInput,
  parseSlashSubmission,
  parseSlashToken,
  slashGroupLabel,
  type SlashBuiltinAction,
  type SlashGroupId,
  type SlashPaletteItem,
} from "./composerSlash";
import { UiIcon } from "./UiIcon";
import { useUiLanguage } from "./UiLanguage";
import "./composer-slash.css";

export type SlashSubmissionResolution =
  | { kind: "none" }
  | { kind: "handled"; ok: boolean }
  | { kind: "expanded"; text: string };

export type UseComposerSlashOptions = {
  owner: string;
  draftTarget?: string;
  draftRevision?: number;
  readDraftRevision?: () => number;
  projectId: string;
  active: boolean;
  disabled: boolean;
  text: string;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
  composingRef: RefObject<boolean>;
  builtins: readonly SlashBuiltinAction[];
  onChangeText: (next: string) => void;
  onSendExpanded: (expandedText: string, sourceText: string) => Promise<boolean> | void;
  onError: (message: string) => void;
  onNotice?: (message: string) => void;
  canSendReason?: () => string;
};

type FocusApplyGuard = {
  reqGen: number;
  owner: string;
  target: string;
  targetEpoch: number;
  appliedExternalRev: number;
  appliedInternalRev: number;
  expectedValue: string;
  textareaNode: HTMLTextAreaElement | null;
};

type DraftSnapshot = {
  owner: string;
  target: string;
  targetEpoch: number;
  externalRev: number;
  internalRev: number;
  text: string;
  domValue: string;
  selectionStart: number | null;
  selectionEnd: number | null;
  textareaNode: HTMLTextAreaElement | null;
};

export function useComposerSlash({
  owner,
  draftTarget,
  draftRevision = 0,
  readDraftRevision,
  projectId,
  active,
  disabled,
  text,
  textareaRef,
  composingRef,
  builtins,
  onChangeText,
  onSendExpanded,
  onError,
  onNotice,
  canSendReason,
}: UseComposerSlashOptions) {
  const { t, locale } = useUiLanguage();
  const queryClient = useQueryClient();
  const listboxId = useId();
  const menuRef = useRef<HTMLDivElement>(null);
  const target = draftTarget ?? owner;
  const ownerRef = useRef(owner);
  ownerRef.current = owner;
  const targetRef = useRef(target);
  targetRef.current = target;
  const activeRef = useRef(active);
  activeRef.current = active;
  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;
  const textRef = useRef(text);
  textRef.current = text;
  const draftRevisionRef = useRef(draftRevision);
  draftRevisionRef.current = draftRevision;
  const readDraftRevisionRef = useRef(readDraftRevision);
  readDraftRevisionRef.current = readDraftRevision;
  const onChangeTextRef = useRef(onChangeText);
  onChangeTextRef.current = onChangeText;
  const onSendExpandedRef = useRef(onSendExpanded);
  onSendExpandedRef.current = onSendExpanded;
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;
  const onNoticeRef = useRef(onNotice);
  onNoticeRef.current = onNotice;
  const canSendReasonRef = useRef(canSendReason);
  canSendReasonRef.current = canSendReason;

  const requestGenRef = useRef(0);
  const activeRequestGenRef = useRef(0);
  const activeRequestKindRef = useRef<"skill" | "command" | "submission" | null>(null);
  const inFlightSkillRef = useRef<{
    gen: number;
    itemId: string;
    target: string;
    targetEpoch: number;
    externalRev: number;
    internalRev: number;
  } | null>(null);
  const targetEpochRef = useRef(0);
  const prevIdentityRef = useRef({ owner, target, active });
  const internalTextRevRef = useRef(0);
  const prevTextRef = useRef(text);
  const expectedAppliedTextRef = useRef<{ reqGen: number; text: string } | null>(null);
  const pendingRafRef = useRef<number | null>(null);

  const cancelPendingFocusRaf = () => {
    if (pendingRafRef.current !== null && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(pendingRafRef.current);
    }
    pendingRafRef.current = null;
  };

  const getExternalDraftRevision = () => {
    if (readDraftRevisionRef.current) return readDraftRevisionRef.current();
    return draftRevisionRef.current;
  };

  // Synchronous render-phase invalidation catches target switches (including switch-away-and-back)
  // and concurrent edits before any pending microtask or animation frame executes.
  if (
    prevIdentityRef.current.owner !== owner ||
    prevIdentityRef.current.target !== target ||
    prevIdentityRef.current.active !== active
  ) {
    prevIdentityRef.current = { owner, target, active };
    targetEpochRef.current += 1;
    expectedAppliedTextRef.current = null;
    activeRequestGenRef.current = 0;
    activeRequestKindRef.current = null;
    inFlightSkillRef.current = null;
    cancelPendingFocusRaf();
  }

  if (prevTextRef.current !== text) {
    prevTextRef.current = text;
    const expected = expectedAppliedTextRef.current;
    if (expected && expected.text === text && activeRequestGenRef.current === expected.reqGen) {
      expectedAppliedTextRef.current = null;
    } else {
      internalTextRevRef.current += 1;
      expectedAppliedTextRef.current = null;
      if (activeRequestKindRef.current === "skill" || activeRequestKindRef.current === "submission") {
        activeRequestGenRef.current = 0;
        activeRequestKindRef.current = null;
        inFlightSkillRef.current = null;
      }
      cancelPendingFocusRaf();
    }
  }

  const [pending, setPending] = useState(false);
  const [caret, setCaret] = useState<number | null>(null);
  const [dismissedText, setDismissedText] = useState<string | null>(null);
  const [activeIndex, setActiveIndex] = useState(0);

  const slashInput = useMemo(() => {
    if (!active || disabled) return null;
    return parseSlashInput(text, caret);
  }, [active, disabled, text, caret]);

  const dismissed = dismissedText !== null && dismissedText === text;
  const open = slashInput !== null && !dismissed;
  const hasLeadingSlash = active && !disabled && text.trimStart().startsWith("/");

  useEffect(() => {
    if (dismissedText !== null && text !== dismissedText) {
      setDismissedText(null);
    }
  }, [text, dismissedText]);

  useEffect(() => {
    setDismissedText(null);
    setCaret(null);
    setActiveIndex(0);
    if (activeRequestGenRef.current === 0) {
      setPending(false);
    }
  }, [owner, target, active]);

  useEffect(() => {
    const inFlight = inFlightSkillRef.current;
    if (activeRequestKindRef.current === "skill" && inFlight) {
      const currentExternalRev = getExternalDraftRevision();
      if (
        inFlight.externalRev !== currentExternalRev ||
        inFlight.internalRev !== internalTextRevRef.current
      ) {
        activeRequestGenRef.current = 0;
        activeRequestKindRef.current = null;
        inFlightSkillRef.current = null;
        cancelPendingFocusRaf();
        setPending(false);
      }
    } else if (activeRequestGenRef.current === 0) {
      setPending(false);
    }
  }, [text, draftRevision]);

  useEffect(
    () => () => {
      activeRequestGenRef.current = 0;
      activeRequestKindRef.current = null;
      inFlightSkillRef.current = null;
      expectedAppliedTextRef.current = null;
      cancelPendingFocusRaf();
    },
    [],
  );

  const catalog = useInstalledPackages(hasLeadingSlash);
  const locals = useLocalSkills(owner, "", hasLeadingSlash);
  const commandsQuery = useSlashCommands(owner, projectId, hasLeadingSlash);
  const externalTools = useExternalMcpServers(hasLeadingSlash);

  const items = useMemo(() => {
    const sources = locals.data?.sources ?? [];
    const directory = sources.length === 1 ? sources[0]?.name : undefined;
    const personalAndProjectSkills = !locals.error
      ? (locals.data?.skills ?? []).map(skill => localSkill(skill, directory))
      : [];
    const pluginSkills = catalog.complete
      ? catalog.packages.flatMap(pkg =>
          pkg.skillsEnabled ? pkg.skills.map(skill => packageSkill(pkg, skill)) : [],
        )
      : [];
    const manualSkills = [...personalAndProjectSkills, ...pluginSkills].filter(
      skill => skill.manual && !skill.unsupported.length,
    );
    const pluginServices = catalog.complete
      ? catalog.packages.flatMap(pkg =>
          pkg.servers
            .filter(server => pkg.remoteEnabled && server.supported && (!githubConnection(pkg, server) || server.connected))
            .map(server => ({ pkg, server })),
        )
      : [];
    return buildSlashItems({
      builtins,
      commands: commandsQuery.commands,
      skills: manualSkills,
      pluginServices,
      externalServices: externalTools.servers,
      t,
    });
  }, [builtins, commandsQuery.commands, locals.data, locals.error, catalog.complete, catalog.packages, externalTools.servers, t]);

  const filteredItems = useMemo(
    () => (slashInput ? filterSlashItems(items, slashInput.query) : []),
    [items, slashInput],
  );

  useEffect(() => {
    setActiveIndex(current => {
      if (!filteredItems.length) return -1;
      if (current >= 0 && current < filteredItems.length && !filteredItems[current]?.disabled) {
        return current;
      }
      return filteredItems.findIndex(item => !item.disabled);
    });
  }, [filteredItems]);

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (menuRef.current?.contains(target) || textareaRef.current?.contains(target)) return;
      setDismissedText(text);
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open, text, textareaRef]);

  function isSameActiveTarget(snapshot: { owner: string; target: string; targetEpoch: number }) {
    return (
      ownerRef.current === snapshot.owner &&
      targetRef.current === snapshot.target &&
      targetEpochRef.current === snapshot.targetEpoch &&
      activeRef.current &&
      !disabledRef.current
    );
  }

  function hasComposerFocus(field: HTMLTextAreaElement | null) {
    if (!field || typeof document === "undefined") return false;
    const activeEl = document.activeElement;
    return activeEl === field || Boolean(menuRef.current && activeEl && menuRef.current.contains(activeEl));
  }

  function skippedSkillNotice(skillName: string) {
    return locale === "en"
      ? `Kept your current draft instead of inserting /${skillName}. Choose it again if needed.`
      : `草稿或焦点已变化，已保留当前输入，未插入 /${skillName}；如需使用可重新选择。`;
  }

  function captureDraft(): DraftSnapshot {
    const field = textareaRef.current;
    return {
      owner: ownerRef.current,
      target: targetRef.current,
      targetEpoch: targetEpochRef.current,
      externalRev: getExternalDraftRevision(),
      internalRev: internalTextRevRef.current,
      text: textRef.current,
      domValue: field?.value ?? textRef.current,
      selectionStart: field?.selectionStart ?? null,
      selectionEnd: field?.selectionEnd ?? null,
      textareaNode: field,
    };
  }

  function isDraftCurrent(snapshot: DraftSnapshot, requireFocus: boolean): boolean {
    if (!isSameActiveTarget(snapshot)) return false;
    if (composingRef.current) return false;
    if (getExternalDraftRevision() !== snapshot.externalRev) return false;
    if (internalTextRevRef.current !== snapshot.internalRev) return false;
    if (textRef.current !== snapshot.text) return false;
    const field = textareaRef.current;
    if (snapshot.textareaNode) {
      if (
        field !== snapshot.textareaNode ||
        !field.isConnected ||
        field.disabled ||
        field.closest("[hidden],[inert]")
      ) {
        return false;
      }
      if (field.value !== snapshot.domValue) return false;
      if (
        (snapshot.selectionStart !== null && field.selectionStart !== snapshot.selectionStart) ||
        (snapshot.selectionEnd !== null && field.selectionEnd !== snapshot.selectionEnd)
      ) {
        return false;
      }
      if (requireFocus && !hasComposerFocus(field)) return false;
    }
    return true;
  }

  function focusTextareaEnd(nextLength?: number, guard?: FocusApplyGuard) {
    cancelPendingFocusRaf();
    const rafId = requestAnimationFrame(() => {
      if (pendingRafRef.current === rafId) {
        pendingRafRef.current = null;
      }
      const field = textareaRef.current;
      if (!field || !field.isConnected || field.disabled || field.closest("[hidden],[inert]")) return;
      if (guard) {
        if (
          activeRequestGenRef.current !== guard.reqGen ||
          !isSameActiveTarget(guard) ||
          composingRef.current ||
          getExternalDraftRevision() !== guard.appliedExternalRev ||
          internalTextRevRef.current !== guard.appliedInternalRev ||
          (guard.textareaNode && field !== guard.textareaNode) ||
          field.value !== guard.expectedValue ||
          (typeof document !== "undefined" && document.activeElement !== field)
        ) {
          return;
        }
      }
      field.focus({ preventScroll: true });
      const pos = typeof nextLength === "number" ? nextLength : field.value.length;
      field.setSelectionRange(pos, pos);
      setCaret(pos);
    });
    pendingRafRef.current = rafId;
  }

  function replaceDraftAndFocus(nextValue: string, reqGen?: number) {
    const field = textareaRef.current;
    const activeEl = typeof document !== "undefined" ? document.activeElement : null;
    if (field && activeEl !== field && menuRef.current && activeEl && menuRef.current.contains(activeEl)) {
      field.focus({ preventScroll: true });
    }
    const effectiveReqGen = reqGen ?? ++requestGenRef.current;
    if (reqGen === undefined) {
      activeRequestGenRef.current = effectiveReqGen;
      activeRequestKindRef.current = null;
      inFlightSkillRef.current = null;
      setPending(false);
    }
    expectedAppliedTextRef.current = { reqGen: effectiveReqGen, text: nextValue };
    onChangeTextRef.current(nextValue);
    setDismissedText(null);
    const guard: FocusApplyGuard = {
      reqGen: effectiveReqGen,
      owner: ownerRef.current,
      target: targetRef.current,
      targetEpoch: targetEpochRef.current,
      appliedExternalRev: getExternalDraftRevision(),
      appliedInternalRev: internalTextRevRef.current,
      expectedValue: nextValue,
      textareaNode: field,
    };
    focusTextareaEnd(nextValue.length, guard);
  }

  async function loadSkillIntoComposer(item: Extract<SlashPaletteItem, { kind: "skill" }>) {
    if (activeRequestKindRef.current === "command" || activeRequestKindRef.current === "submission") return;
    const capturedOwner = ownerRef.current;
    const capturedTarget = targetRef.current;
    const capturedEpoch = targetEpochRef.current;
    const capturedExternalRev = getExternalDraftRevision();
    const capturedInternalRev = internalTextRevRef.current;
    const existing = inFlightSkillRef.current;
    if (
      existing &&
      activeRequestGenRef.current === existing.gen &&
      existing.itemId === item.id &&
      existing.target === capturedTarget &&
      existing.targetEpoch === capturedEpoch &&
      existing.externalRev === capturedExternalRev &&
      existing.internalRev === capturedInternalRev
    ) {
      return;
    }

    const reqGen = ++requestGenRef.current;
    activeRequestGenRef.current = reqGen;
    activeRequestKindRef.current = "skill";
    inFlightSkillRef.current = {
      gen: reqGen,
      itemId: item.id,
      target: capturedTarget,
      targetEpoch: capturedEpoch,
      externalRev: capturedExternalRev,
      internalRev: capturedInternalRev,
    };
    cancelPendingFocusRaf();
    const snapshot = captureDraft();

    setPending(true);
    let applied = false;
    try {
      const verifyInstallation = () => {
        if (item.skill.pkg && !installationIsCurrent(queryClient, item.skill.pkg)) {
          throw Error(t("插件状态已变化，请重新选择。"));
        }
      };
      verifyInstallation();
      const draft = await readSkillDraft(item.skill, capturedOwner, "");
      if (!isSameActiveTarget(snapshot)) return;
      if (requestGenRef.current !== reqGen) return;
      if (activeRequestGenRef.current !== reqGen || !isDraftCurrent(snapshot, true)) {
        onNoticeRef.current?.(skippedSkillNotice(item.command));
        return;
      }
      verifyInstallation();
      applied = true;
      replaceDraftAndFocus(draft.text, reqGen);
    } catch (reason) {
      if (activeRequestGenRef.current !== reqGen || !isSameActiveTarget(snapshot)) return;
      if (item.skill.pkg) void refreshInstalledCatalog(queryClient);
      else void locals.refetch();
      onErrorRef.current(reason instanceof Error ? reason.message : t("无法添加技能。"));
    } finally {
      if (inFlightSkillRef.current?.gen === reqGen) {
        inFlightSkillRef.current = null;
      }
      if (activeRequestGenRef.current === reqGen) {
        activeRequestKindRef.current = null;
        if (!applied) {
          activeRequestGenRef.current = 0;
        }
        setPending(false);
      }
    }
  }

  function loadMcpIntoComposer(item: Extract<SlashPaletteItem, { kind: "mcp" }>) {
    try {
      if (item.mcpSource.type === "plugin" && !installationIsCurrent(queryClient, item.mcpSource.pkg)) {
        void refreshInstalledCatalog(queryClient);
        throw Error(t("插件状态已变化，请重新选择。"));
      }
      replaceDraftAndFocus(buildSlashMcpPrompt(item, t));
    } catch (reason) {
      onErrorRef.current(reason instanceof Error ? reason.message : t("无法添加插件能力。"));
    }
  }

  async function expandAndSendCommand(
    item: Extract<SlashPaletteItem, { kind: "command" }>,
    args: string,
    sourceText: string,
  ) {
    if (activeRequestKindRef.current === "command" || activeRequestKindRef.current === "submission") return;
    const blocked = canSendReasonRef.current?.();
    if (blocked) {
      onErrorRef.current(blocked);
      return;
    }
    const capturedOwner = ownerRef.current;
    const capturedTarget = targetRef.current;
    const capturedEpoch = targetEpochRef.current;
    const capturedExternalRev = getExternalDraftRevision();
    const capturedInternalRev = internalTextRevRef.current;
    const reqGen = ++requestGenRef.current;
    activeRequestGenRef.current = reqGen;
    activeRequestKindRef.current = "command";
    inFlightSkillRef.current = null;
    cancelPendingFocusRaf();
    setPending(true);
    try {
      const expanded = await expandSlashCommand(item.command, args, {
        conversationId: capturedOwner || undefined,
        projectId: projectId || undefined,
      });
      if (
        activeRequestGenRef.current !== reqGen ||
        !isSameActiveTarget({ owner: capturedOwner, target: capturedTarget, targetEpoch: capturedEpoch }) ||
        composingRef.current ||
        getExternalDraftRevision() !== capturedExternalRev ||
        internalTextRevRef.current !== capturedInternalRev
      ) {
        return;
      }
      const blockedAfterExpand = canSendReasonRef.current?.();
      if (blockedAfterExpand) {
        onErrorRef.current(blockedAfterExpand);
        return;
      }
      const expandedText = expanded.text.trim();
      if (!expandedText) {
        throw Error(t("自定义命令展开结果为空。"));
      }
      await onSendExpandedRef.current(expandedText, sourceText);
    } catch (reason) {
      if (
        activeRequestGenRef.current !== reqGen ||
        !isSameActiveTarget({ owner: capturedOwner, target: capturedTarget, targetEpoch: capturedEpoch })
      ) {
        return;
      }
      onErrorRef.current(reason instanceof Error ? reason.message : t("无法展开斜杠命令。"));
    } finally {
      if (activeRequestGenRef.current === reqGen) {
        activeRequestGenRef.current = 0;
        activeRequestKindRef.current = null;
        setPending(false);
      }
    }
  }

  function applyItem(item: SlashPaletteItem | undefined, trigger: "enter" | "tab") {
    if (!item || item.disabled) return;
    if (activeRequestKindRef.current === "command" || activeRequestKindRef.current === "submission") return;
    if (trigger === "tab") {
      if (item.kind === "builtin" || item.kind === "command") {
        replaceDraftAndFocus(`/${item.command} `);
        return;
      }
      if (item.kind === "skill") {
        void loadSkillIntoComposer(item);
        return;
      }
      loadMcpIntoComposer(item);
      return;
    }

    if (item.kind === "builtin") {
      activeRequestGenRef.current = 0;
      activeRequestKindRef.current = null;
      inFlightSkillRef.current = null;
      cancelPendingFocusRaf();
      setPending(false);
      onChangeTextRef.current("");
      setDismissedText(null);
      item.onRun();
      return;
    }
    if (item.kind === "command") {
      if (item.argsHint?.trim()) {
        replaceDraftAndFocus(`/${item.command} `);
      } else {
        void expandAndSendCommand(item, "", text);
      }
      return;
    }
    if (item.kind === "skill") {
      void loadSkillIntoComposer(item);
      return;
    }
    loadMcpIntoComposer(item);
  }

  function moveActive(delta: number) {
    if (!filteredItems.length) return;
    const total = filteredItems.length;
    let next = activeIndex < 0 ? (delta > 0 ? -1 : 0) : activeIndex;
    for (let step = 0; step < total; step++) {
      next = (next + delta + total) % total;
      if (!filteredItems[next]?.disabled) {
        setActiveIndex(next);
        return;
      }
    }
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>): boolean {
    if (event.nativeEvent.isComposing || composingRef.current || event.keyCode === 229) {
      return false;
    }
    if (!open) return false;

    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      setDismissedText(text);
      return true;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      moveActive(1);
      return true;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      moveActive(-1);
      return true;
    }
    if (event.key === "Tab") {
      const target = activeIndex >= 0 ? filteredItems[activeIndex] : undefined;
      if (!target || target.disabled) return false;
      event.preventDefault();
      applyItem(target, "tab");
      return true;
    }
    if (event.key === "Enter" && !event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey) {
      const target = activeIndex >= 0 ? filteredItems[activeIndex] : undefined;
      if (!target || target.disabled) return false;
      event.preventDefault();
      applyItem(target, "enter");
      return true;
    }
    return false;
  }

  async function resolveSubmission(
    submissionText: string,
    guard?: { canSend?: () => boolean; blockedReason?: () => string },
  ): Promise<SlashSubmissionResolution> {
    if (!submissionText.trimStart().startsWith("/")) {
      return { kind: "none" };
    }
    const tokenMatch = parseSlashToken(submissionText);
    if (!tokenMatch) {
      return { kind: "none" };
    }

    // Clicking Send moves focus to the button. The original input, selection
    // and draft revision still have to match, including across catalog refresh.
    const snapshot = captureDraft();
    const catalogGeneration = requestGenRef.current;
    let currentItems = items;
    let matched = parseSlashSubmission(submissionText, currentItems);

    // 若用户直接粘贴 `/cmd args` 并立刻按 Enter，在列表尚未完成首次读取时快速拉齐再匹配一次。
    const needCatalog = !catalog.complete && !catalog.error;
    if (!matched && (!commandsQuery.isFetched || !locals.isFetched || !externalTools.isFetched || needCatalog)) {
      const [refetchedCommands, refetchedLocals, refetchedExternal, refetchedCatalog] = await Promise.all([
        commandsQuery.isFetched ? Promise.resolve(null) : commandsQuery.refetch(),
        locals.isFetched ? Promise.resolve(null) : locals.refetch(),
        externalTools.isFetched ? Promise.resolve(null) : externalTools.refetch(),
        needCatalog ? catalog.retry() : Promise.resolve(null),
      ]);
      if (requestGenRef.current !== catalogGeneration || !isDraftCurrent(snapshot, false)) {
        return { kind: "handled", ok: false };
      }
      const freshCommands = refetchedCommands?.data ?? commandsQuery.commands;
      const freshLocalData = refetchedLocals && !refetchedLocals.error
        ? refetchedLocals.data
        : (!locals.error ? locals.data : undefined);
      const freshSources = freshLocalData?.sources ?? [];
      const freshDirectory = freshSources.length === 1 ? freshSources[0]?.name : undefined;
      const freshLocalSkills = (freshLocalData?.skills ?? []).map(skill => localSkill(skill, freshDirectory));
      const freshPackages = refetchedCatalog?.data ?? (catalog.complete ? catalog.packages : []);
      const freshPluginSkills = freshPackages.flatMap(pkg =>
        pkg.skillsEnabled ? pkg.skills.map(skill => packageSkill(pkg, skill)) : [],
      );
      const freshSkills = [...freshLocalSkills, ...freshPluginSkills].filter(
        skill => skill.manual && !skill.unsupported.length,
      );
      const freshPluginServices = freshPackages.flatMap(pkg =>
        pkg.servers
          .filter(server => pkg.remoteEnabled && server.supported && (!githubConnection(pkg, server) || server.connected))
          .map(server => ({ pkg, server })),
      );
      const freshExternalRows = refetchedExternal && !refetchedExternal.error
        ? (refetchedExternal.data?.servers ?? [])
        : (!externalTools.error ? externalTools.allServers : []);
      const freshExternalServers = freshExternalRows.filter(server => !server.disabled);
      currentItems = buildSlashItems({
        builtins,
        commands: freshCommands,
        skills: freshSkills,
        pluginServices: freshPluginServices,
        externalServices: freshExternalServers,
        t,
      });
      matched = parseSlashSubmission(submissionText, currentItems);
    }

    if (!matched) {
      return { kind: "none" };
    }

    const { item, args } = matched;
    if (item.kind === "builtin") {
      if (item.disabled) {
        onErrorRef.current(item.disabledReason || t("当前无法执行该指令。"));
        return { kind: "handled", ok: false };
      }
      activeRequestGenRef.current = 0;
      activeRequestKindRef.current = null;
      inFlightSkillRef.current = null;
      cancelPendingFocusRaf();
      setPending(false);
      onChangeTextRef.current("");
      setDismissedText(null);
      item.onRun();
      return { kind: "handled", ok: true };
    }

    if (guard?.canSend && !guard.canSend()) {
      const reason = guard.blockedReason?.();
      if (reason) onErrorRef.current(reason);
      return { kind: "handled", ok: false };
    }

    if (activeRequestKindRef.current === "command" || activeRequestKindRef.current === "submission") {
      return { kind: "handled", ok: false };
    }

    const capturedOwner = snapshot.owner;
    const reqGen = ++requestGenRef.current;
    activeRequestGenRef.current = reqGen;
    activeRequestKindRef.current = "submission";
    inFlightSkillRef.current = null;
    cancelPendingFocusRaf();
    setPending(true);
    try {
      if (item.kind === "command") {
        const expanded = await expandSlashCommand(item.command, args, {
          conversationId: capturedOwner || undefined,
          projectId: projectId || undefined,
        });
        if (activeRequestGenRef.current !== reqGen || !isDraftCurrent(snapshot, false)) {
          return { kind: "handled", ok: false };
        }
        const expandedText = expanded.text.trim();
        if (!expandedText) {
          throw Error(t("自定义命令展开结果为空。"));
        }
        return { kind: "expanded", text: expandedText };
      }

      if (item.kind === "skill") {
        const verifyInstallation = () => {
          if (item.skill.pkg && !installationIsCurrent(queryClient, item.skill.pkg)) {
            throw Error(t("插件状态已变化，请重新选择。"));
          }
        };
        verifyInstallation();
        const skillDraft = await readSkillDraft(item.skill, capturedOwner, "");
        if (activeRequestGenRef.current !== reqGen || !isDraftCurrent(snapshot, false)) {
          return { kind: "handled", ok: false };
        }
        verifyInstallation();
        const combined = args ? `${skillDraft.text}\n\n${args}` : skillDraft.text;
        return { kind: "expanded", text: combined };
      }

      if (item.mcpSource.type === "plugin" && !installationIsCurrent(queryClient, item.mcpSource.pkg)) {
        void refreshInstalledCatalog(queryClient);
        throw Error(t("插件状态已变化，请重新选择。"));
      }
      const mcpPrompt = buildSlashMcpPrompt(item, t);
      const combined = args ? `${mcpPrompt}\n\n${args}` : mcpPrompt;
      return { kind: "expanded", text: combined };
    } catch (reason) {
      if (activeRequestGenRef.current !== reqGen || !isDraftCurrent(snapshot, false)) {
        return { kind: "handled", ok: false };
      }
      if (item.kind === "skill") {
        if (item.skill.pkg) void refreshInstalledCatalog(queryClient);
        else void locals.refetch();
      }
      onErrorRef.current(reason instanceof Error ? reason.message : t("无法执行斜杠命令。"));
      return { kind: "handled", ok: false };
    } finally {
      if (activeRequestGenRef.current === reqGen) {
        activeRequestGenRef.current = 0;
        activeRequestKindRef.current = null;
        setPending(false);
      }
    }
  }

  const isBuiltinSubmission = useMemo(() => {
    const matched = parseSlashSubmission(text, items);
    return matched?.item.kind === "builtin";
  }, [text, items]);

  const activeOptionId =
    open && activeIndex >= 0 && filteredItems[activeIndex]
      ? `${listboxId}-opt-${activeIndex}`
      : undefined;

  return {
    open,
    pending,
    listboxId,
    activeOptionId,
    menuRef,
    items: filteredItems,
    activeIndex,
    isBuiltinSubmission,
    loading: commandsQuery.isFetching || locals.isFetching || externalTools.isFetching,
    setCaret,
    setActiveIndex,
    handleKeyDown,
    selectItem: (item: SlashPaletteItem) => applyItem(item, "enter"),
    resolveSubmission,
  };
}

export function ComposerSlashMenu({
  open,
  pending,
  loading,
  listboxId,
  menuRef,
  items,
  activeIndex,
  onActiveIndexChange,
  onSelect,
}: {
  open: boolean;
  pending: boolean;
  loading: boolean;
  listboxId: string;
  menuRef: RefObject<HTMLDivElement | null>;
  items: readonly SlashPaletteItem[];
  activeIndex: number;
  onActiveIndexChange: (index: number) => void;
  onSelect: (item: SlashPaletteItem) => void;
}) {
  const { t } = useUiLanguage();
  const listRef = useRef<HTMLDivElement>(null);

  const grouped = useMemo(() => {
    const map = new Map<SlashGroupId, Array<{ item: SlashPaletteItem; index: number }>>();
    items.forEach((item, index) => {
      const bucket = map.get(item.group) ?? [];
      bucket.push({ item, index });
      map.set(item.group, bucket);
    });
    return Array.from(map.entries());
  }, [items]);

  useEffect(() => {
    if (!open) return;
    const active = listRef.current?.querySelector<HTMLElement>('[data-active="true"]');
    active?.scrollIntoView({ block: "nearest" });
  }, [open, activeIndex, items]);

  if (!open) return null;

  return (
    <div
      ref={menuRef}
      className="composer-slash-menu"
      aria-label={t("斜杠命令")}
      onMouseDown={event => event.preventDefault()}
    >
      <div ref={listRef} id={listboxId} role="listbox" className="composer-slash-list">
        {!grouped.length ? (
          <div className="composer-slash-empty" role="status">
            {t(loading ? "正在读取斜杠命令…" : "没有匹配的斜杠命令，按 Enter 将按普通消息发送。")}
          </div>
        ) : (
          grouped.map(([group, entries]) => (
            <div key={group} className="composer-slash-group" role="group" aria-label={slashGroupLabel(group, t)}>
              <div className="composer-slash-group-title">{slashGroupLabel(group, t)}</div>
              {entries.map(({ item, index }) => {
                const isActive = index === activeIndex && !item.disabled;
                return (
                  <button
                    key={item.id}
                    id={`${listboxId}-opt-${index}`}
                    type="button"
                    role="option"
                    aria-selected={isActive}
                    data-active={isActive || undefined}
                    disabled={item.disabled || (pending && item.kind !== "skill")}
                    title={item.disabled ? item.disabledReason : item.description}
                    className="composer-slash-item"
                    onPointerMove={() => {
                      if (!item.disabled && activeIndex !== index) onActiveIndexChange(index);
                    }}
                    onClick={() => onSelect(item)}
                  >
                    <span className="composer-slash-item-icon" data-tone={item.tone} aria-hidden="true">
                      <UiIcon name={item.icon} size="sm" />
                    </span>
                    <span className="composer-slash-item-copy">
                      <span className="composer-slash-item-head">
                        <span className="composer-slash-cmd">/{item.command}</span>
                        {item.argsHint && <span className="composer-slash-args">{item.argsHint}</span>}
                      </span>
                      <span className="composer-slash-desc">{item.description}</span>
                    </span>
                    {item.badge && <span className="composer-slash-badge">{item.badge}</span>}
                  </button>
                );
              })}
            </div>
          ))
        )}
      </div>
      <footer className="composer-slash-footer">
        <div className="composer-slash-hints">
          <span><kbd className="composer-slash-kbd">↑↓</kbd> {t("选择")}</span>
          <span><kbd className="composer-slash-kbd">Tab</kbd> {t("补全")}</span>
          <span><kbd className="composer-slash-kbd">Enter</kbd> {t("执行")}</span>
          <span><kbd className="composer-slash-kbd">Esc</kbd> {t("关闭")}</span>
        </div>
        {pending && <span>{t("正在处理…")}</span>}
      </footer>
    </div>
  );
}
