import {useEffect, useLayoutEffect, useMemo, useRef, useState} from "react";
import {useQueryClient} from "@tanstack/react-query";
import {
  installationIsCurrent, localSkill, packageSkill, readSkillDraft, refreshInstalledCatalog, skillSourceLabel,
  useExternalMcpServers, useInstalledPackages, useLocalSkills, type CatalogSkill,
} from "./extensionCatalog";
import { pluginMcpPrompt, standaloneExternalMcpPrompt } from "./composerSlash";
import type {Attachment} from "./generated";
import {githubConnection} from "./githubIntegration";
import type {WriteActiveDraft} from "./ToolHandoff";
import {UiIcon, type UiIconName} from "./UiIcon";
import {useUiLanguage} from "./UiLanguage";
import {MAX_MESSAGE_ATTACHMENTS} from "./useConversationAttachments";

const DEFAULT_VISIBLE_ATTACHMENTS = 20;

type Props = {
  owner: string;
  active: boolean;
  disabled: boolean;
  allowFiles?: boolean;
  attachmentsBusy: boolean;
  scopeRevision?: string;
  existingAttachments: readonly Pick<Attachment, "id" | "name" | "mime">[];
  selectedAttachmentCount?: number;
  maxMessageAttachments?: number;
  referenceFolders?: readonly { id: string; name: string; path: string }[];
  onAttachReferenceFolder?: () => void | Promise<void>;
  onRemoveReferenceFolder?: (id: string) => void | Promise<void>;
  onPickFiles: (accept: string) => void;
  onAttach: (id: string) => void;
  onAppend: WriteActiveDraft;
};

function AddBadge({icon, tone}: {icon: UiIconName; tone: "info" | "accent" | "success" | "warning" | "neutral"}) {
  return (
    <span className="composer-add-badge" data-tone={tone} aria-hidden="true">
      <UiIcon name={icon} size="md" />
    </span>
  );
}

function attachmentIcon(mime: string): {icon: UiIconName; tone: "info" | "accent" | "success" | "neutral"} {
  if (mime.startsWith("image/")) return {icon: "image", tone: "info"};
  if (mime.startsWith("video/")) return {icon: "video", tone: "accent"};
  if (mime.startsWith("audio/")) return {icon: "audio", tone: "warning" as never};
  return {icon: "document", tone: "success"};
}

export function ComposerAddMenu({
  owner, active, disabled, allowFiles = true, attachmentsBusy, scopeRevision,
  existingAttachments, selectedAttachmentCount = 0, maxMessageAttachments = MAX_MESSAGE_ATTACHMENTS,
  referenceFolders, onAttachReferenceFolder, onRemoveReferenceFolder,
  onPickFiles, onAttach, onAppend,
}: Props) {
  const {t}=useUiLanguage();
  const client=useQueryClient();
  const [open,setOpen]=useState(false);
  const [filter,setFilter]=useState("");
  const [resourceId,setResourceId]=useState("");
  const [pending,setPending]=useState(false);
  const [error,setError]=useState("");
  const container=useRef<HTMLDivElement>(null);
  const trigger=useRef<HTMLButtonElement>(null);
  const panel=useRef<HTMLDivElement>(null);
  const operation=useRef<AbortController>(null);
  const visible=open && active && !disabled;
  const catalog=useInstalledPackages(visible);
  const externalTools=useExternalMcpServers(visible);
  const defaultSkills=useLocalSkills(owner,"",visible);
  const scopedSkills=useLocalSkills(owner,resourceId,visible && !!resourceId);
  const locals=resourceId ? scopedSkills : defaultSkills;
  const sources=defaultSkills.data?.sources ?? [];
  const directory=(sources.find(source=>source.id===resourceId) ?? (sources.length===1 ? sources[0] : undefined))?.name;
  const personalAndProjectSkills=(visible && !locals.error ? locals.data?.skills ?? [] : []).map(skill=>localSkill(skill,directory));
  const pluginSkills=visible && catalog.complete ? catalog.packages.flatMap(pkg=>pkg.skillsEnabled
    ? pkg.skills.map(skill=>packageSkill(pkg,skill)) : []) : [];
  const skills=[...personalAndProjectSkills,...pluginSkills].filter(skill=>skill.manual && !skill.unsupported.length);
  const pluginServices=visible && catalog.complete ? catalog.packages.flatMap(pkg=>pkg.servers
    .filter(server=>pkg.remoteEnabled && server.supported && (!githubConnection(pkg,server) || server.connected))
    .map(server=>({pkg,server}))) : [];
  const externalServices=visible ? externalTools.servers : [];

  const query = filter.trim().toLocaleLowerCase();
  const showFilter = skills.length + pluginServices.length + externalServices.length + existingAttachments.length >= 4;
  const filteredSkills = useMemo(() => !query ? skills : skills.filter(skill =>
    `${skill.name} ${skill.description ?? ""} ${skillSourceLabel(skill, t)}`.toLocaleLowerCase().includes(query)
  ), [skills, query, t]);
  const filteredServices = useMemo(() => !query ? pluginServices : pluginServices.filter(({pkg, server}) =>
    `${pkg.name} ${server.name}`.toLocaleLowerCase().includes(query)
  ), [pluginServices, query]);
  const filteredExternalServices = useMemo(() => !query ? externalServices : externalServices.filter(server =>
    `${server.name} ${server.transport} ${server.target}`.toLocaleLowerCase().includes(query)
  ), [externalServices, query]);
  const selectionLimitReached = selectedAttachmentCount >= maxMessageAttachments;
  const filteredAttachments = useMemo(() => !query ? existingAttachments : existingAttachments.filter(item =>
    item.name.toLocaleLowerCase().includes(query)
  ), [existingAttachments, query]);
  const visibleAttachments = query
    ? filteredAttachments
    : filteredAttachments.slice(0, DEFAULT_VISIBLE_ATTACHMENTS);
  const hiddenAttachmentCount = filteredAttachments.length - visibleAttachments.length;
  const showAttachFolder = !!onAttachReferenceFolder && (!query ||
    `${t("附加参考文件夹")} ${t("让当前会话持久可读另一个本机目录")} folder reference`.toLocaleLowerCase().includes(query));
  const filteredFolders = useMemo(() => !query ? (referenceFolders ?? []) : (referenceFolders ?? []).filter(item =>
    `${item.name} ${item.path}`.toLocaleLowerCase().includes(query)
  ), [referenceFolders, query]);

  const fileActions = allowFiles ? [
    {id: "image", accept: ".png,.jpg,.jpeg", icon: "image" as const, tone: "info" as const, label: t("添加图片"), sub: "PNG · JPEG", keywords: "image photo picture 图片 照片"},
    {id: "video", accept: ".mp4,.webm", icon: "video" as const, tone: "accent" as const, label: t("添加视频"), sub: "MP4 · WebM", keywords: "video mp4 webm 视频"},
    {id: "doc", accept: ".txt,.md,.pdf,.docx,.csv,.tsv,.xlsx", icon: "document" as const, tone: "success" as const, label: t("添加文档"), sub: "TXT · Markdown · PDF · DOCX · CSV · XLSX", keywords: "doc document pdf txt md csv xlsx 文档 文件"},
  ] : [];
  const filteredFiles = !query ? fileActions : fileActions.filter(item =>
    `${item.label} ${item.sub} ${item.keywords}`.toLocaleLowerCase().includes(query)
  );

  function close(restoreFocus = false) {
    operation.current?.abort();
    operation.current=null;
    setOpen(false);
    setFilter("");
    setPending(false);
    setError("");
    if (restoreFocus) trigger.current?.focus();
  }

  useLayoutEffect(()=>{
    close();
    setResourceId("");
    return ()=>operation.current?.abort();
  },[owner,scopeRevision,active,disabled]);
  useEffect(()=>{
    if (!visible) return;
    const outside=(event:PointerEvent)=>{
      if (!container.current?.contains(event.target as Node)) close();
    };
    document.addEventListener("pointerdown",outside);
    return ()=>document.removeEventListener("pointerdown",outside);
  },[visible]);

  function append(text: string) {
    onAppend(owner,text);
    close();
  }

  async function addSkill(skill: CatalogSkill) {
    if (operation.current) return;
    const controller=new AbortController();
    operation.current=controller;
    setPending(true);
    setError("");
    try {
      const verifyInstallation=()=>{
        if (skill.pkg && !installationIsCurrent(client,skill.pkg))
          throw Error(t("插件状态已变化，请重新选择。"));
      };
      verifyInstallation();
      const draft=await readSkillDraft(skill,owner,resourceId);
      if (controller.signal.aborted || container.current?.closest("[hidden],[inert]")) return;
      verifyInstallation();
      append(draft.text);
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (skill.pkg) void refreshInstalledCatalog(client);
      else void locals.refetch();
      setError(reason instanceof Error ? reason.message : t("无法添加技能。"));
    } finally {
      if (operation.current===controller) {
        operation.current=null;
        setPending(false);
      }
    }
  }

  const addFiles=(accept:string)=>{close(true);onPickFiles(accept);};
  const emptyFiltered = !!query && !filteredFiles.length && !showAttachFolder && !filteredFolders.length && !filteredSkills.length && !filteredServices.length && !filteredExternalServices.length && !filteredAttachments.length;

  return <div className="composer-add" ref={container}
    onBlur={event=>{
      if (visible && event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) close();
    }}
    onKeyDown={event=>{
      if (!visible || event.key!=="Escape") return;
      event.preventDefault();
      event.stopPropagation();
      close(true);
    }}>
    <button ref={trigger} type="button" id="plus" className="plus" disabled={disabled || !active}
      title={t("添加到消息")} aria-label={t("添加到消息")} aria-expanded={visible}
      aria-controls={visible ? "composer-add-actions" : undefined} onClick={()=>{
        if (visible) close(true);
        else {
          setOpen(true);
          requestAnimationFrame(()=>panel.current?.querySelector<HTMLElement>("input, button:enabled, select:enabled")?.focus({preventScroll:true}));
        }
      }}><UiIcon name="plus"/></button>
    {visible&&<div ref={panel} id="composer-add-actions" className="composer-add-actions" role="group" aria-label={t("添加到消息")}>
      {showFilter && (
        <div className="composer-add-search">
          <UiIcon name="search" size="sm" />
          <input
            type="search"
            aria-label={t("筛选添加项…")}
            placeholder={t("筛选添加项…")}
            value={filter}
            onChange={event => setFilter(event.currentTarget.value)}
          />
        </div>
      )}
      {!allowFiles && !query && <section aria-label={t("附件")}>
        <h3>{t("附件")}</h3>
        <p className="composer-add-status" role="status">{t("开始对话后可附加图片、视频与文档。")}</p>
      </section>}
      {!!filteredFiles.length && <section aria-label={t("附件")}>
        <h3>{t("附件")}</h3>
        {selectionLimitReached && !filteredAttachments.length && !query && (
          <p className="composer-add-status" role="status">
            {t("单条消息最多附带 {n} 个附件，已达本条上限。", { n: maxMessageAttachments })}
          </p>
        )}
        {filteredFiles.map(item => (
          <button key={item.id} type="button" disabled={attachmentsBusy || pending} onClick={()=>addFiles(item.accept)}>
            <AddBadge icon={item.icon} tone={item.tone} />
            <span><strong>{item.label}</strong><small>{item.sub}</small></span>
          </button>
        ))}
        {showAttachFolder && (
          <button key="reference-folder" type="button" disabled={attachmentsBusy || pending} onClick={() => { close(true); void onAttachReferenceFolder?.(); }}>
            <AddBadge icon="folder" tone="neutral" />
            <span><strong>{t("附加参考文件夹")}</strong><small>{t("让当前会话持久可读另一个本机目录")}</small></span>
          </button>
        )}
      </section>}
      {!!filteredFolders.length && <section aria-label={t("参考文件夹")}>
        <h3>{t("参考文件夹")}</h3>
        {filteredFolders.map(folder => (
          <div key={folder.id} className="composer-add-folder-row" title={folder.path}>
            <AddBadge icon="folder-open" tone="neutral" />
            <span className="composer-add-folder-copy">
              <strong>{folder.name}</strong>
              <small>{folder.path}</small>
            </span>
            {onRemoveReferenceFolder && (
              <button type="button" className="composer-add-folder-remove" disabled={attachmentsBusy || pending}
                aria-label={t("移除参考文件夹 {name}", { name: folder.name })}
                onClick={() => void onRemoveReferenceFolder(folder.id)}>
                <UiIcon name="close" size="sm" />
              </button>
            )}
          </div>
        ))}
      </section>}
      {(!query || filteredSkills.length > 0) && <section aria-label={t("技能")}>
        <h3>{t("技能")}</h3>
        {sources.length>1&&<label className="composer-add-source">{t("技能来源")}
          <select value={resourceId} disabled={pending} onChange={event=>{setResourceId(event.target.value);setError("");}}>
            <option value="">{t("个人技能")}</option>
            {sources.map(source=><option key={source.id} value={source.id}>{source.name}</option>)}
          </select>
        </label>}
        {filteredSkills.map(skill=><button key={skill.key} type="button" title={skill.description || undefined}
          disabled={pending} onClick={()=>void addSkill(skill)}>
          <AddBadge icon="sparkles" tone="warning" />
          <span><strong>{skill.name}</strong><small>{skillSourceLabel(skill,t)}</small></span>
        </button>)}
        {locals.error&&<p className="composer-add-status" role="status">{t("无法读取本地技能。")}</p>}
        {!query && !skills.length && !locals.error && !catalog.error && <p className="composer-add-status" role="status">
          {t(locals.isFetching || !catalog.complete ? "正在读取技能…" : "当前没有可手动添加的技能。")}
        </p>}
      </section>}
      {(!query || filteredServices.length > 0 || filteredExternalServices.length > 0) && <section aria-label={t("MCP 服务")}>
        <h3>{t("MCP 服务")}</h3>
        {filteredServices.map(({pkg,server})=><button key={pkg.id+"/"+server.name} type="button" disabled={pending} onClick={()=>{
          try {
            if (!installationIsCurrent(client,pkg)) throw Error(t("插件状态已变化，请重新选择。"));
            append(pluginMcpPrompt(pkg, server, t));
          } catch (reason) {
            setError(reason instanceof Error ? reason.message : t("无法添加插件能力。"));
          }
        }}>
          <AddBadge icon="extensions" tone="info" />
          <span><strong>{pkg.name}</strong><small>{server.name} · MCP · {pkg.version}</small></span>
        </button>)}
        {filteredExternalServices.map(server=><button key={"external/"+server.name} type="button" disabled={pending}
          title={server.target || undefined} onClick={()=>{
            append(standaloneExternalMcpPrompt(server.name, t));
          }}>
          <AddBadge icon="tool" tone="accent" />
          <span><strong>{server.name}</strong><small>{t(server.transport === "http" ? "独立 MCP · http" : "独立 MCP · stdio")}</small></span>
        </button>)}
        {!query && catalog.error && !externalTools.error && <p className="composer-add-status" role="status">{t("无法读取插件目录。")}</p>}
        {!query && externalTools.error && !catalog.error && <p className="composer-add-status" role="status">{t("无法读取外部 MCP 配置。")}</p>}
        {!query && !pluginServices.length && !externalServices.length && <p className="composer-add-status" role="status">
          {t(catalog.error && externalTools.error
            ? "无法读取插件与外部 MCP 配置。"
            : (!catalog.complete && !catalog.error) || externalTools.isFetching
              ? "正在读取 MCP 服务…"
              : "当前没有可添加的 MCP 能力。")}
        </p>}
        {!query && (pluginServices.length > 0 || externalServices.length > 0) && (
          <p className="composer-add-status">{t("新启用或调整的插件/MCP 将在下一轮生效，也可在输入框输入 / 快速调用。")}</p>
        )}
      </section>}
      {!!filteredAttachments.length&&<section aria-label={t("已有附件")}>
        <h3>{t("已有附件")}</h3>
        {selectionLimitReached && (
          <p className="composer-add-status" role="status">
            {t("单条消息最多附带 {n} 个附件，已达本条上限。", { n: maxMessageAttachments })}
          </p>
        )}
        {visibleAttachments.map(item=>{
          const meta = attachmentIcon(item.mime);
          return <button key={item.id} type="button" title={item.name} disabled={attachmentsBusy || pending || selectionLimitReached}
            onClick={()=>{ if (selectionLimitReached) return; onAttach(item.id); close(true); }}>
            <AddBadge icon={meta.icon} tone={item.mime.startsWith("audio/") ? "warning" : meta.tone} />
            <span><strong>{item.name}</strong></span>
          </button>;
        })}
        {hiddenAttachmentCount > 0 && (
          <p className="composer-add-status" role="status">
            {t("还有 {n} 个更早附件，可在上方搜索框输入文件名查找。", { n: hiddenAttachmentCount })}
          </p>
        )}
      </section>}
      {emptyFiltered && <p className="composer-add-status" role="status">{t("没有匹配的添加项。")}</p>}
      {pending&&<p className="composer-add-status" role="status">{t("正在添加技能…")}</p>}
      {error&&<p className="composer-add-status" role="alert">{error}</p>}
    </div>}
  </div>;
}
