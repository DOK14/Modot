// 图谱旁问沿用会话的正文渲染。更新白话和询问文件各自运行，收起面板只影响展示。
import { useLayoutEffect, useMemo, useRef, useState } from "react";
import type { AtlasFile } from "../../../atlas-ui/viewer.js";
import type { AtlasSidecarQuestion, AtlasSidecarUpdate, NativeAtlasSidecarStatus } from "./generated";
import { Message } from "./Panels";
import { handleComposerEnterKey } from "./composerShortcuts";
import { Button, Textarea, UiIcon, type UiIconName } from "./ui";
import { useUiLanguage } from "./UiLanguage";
import { updateAtlasSidecar, type AtlasOwner } from "./workroomAtlasData";
import "./atlas-sidecar.css";

function timeline(status: NativeAtlasSidecarStatus) {
  const { details, state, message, updatedAt } = status;
  if (!details) return [];
  const rows: (AtlasSidecarUpdate | AtlasSidecarQuestion)[] = [
    ...(details.previous ?? []), ...details.questions,
  ];
  if (details.steps.length || state !== "idle") {
    rows.push({ model: details.model, steps: details.steps, state, message,
      at: details.steps[0]?.at ?? updatedAt ?? 0 });
  }
  return rows.sort((a, b) => a.at - b.at);
}

const stepIcons: Record<string, UiIconName> = {
  read: "document", search: "search", save: "save", error: "alert",
};

function UpdateTurn({ row, onLocate }: {
  row: AtlasSidecarUpdate;
  onLocate: (path: string) => void;
}) {
  const { t } = useUiLanguage();
  return <>
    {row.steps.map((step, i) => <div className="atlas-ask-step" data-atlas-sidecar-step={step.kind} key={i}>
      <UiIcon name={stepIcons[step.kind] ?? "activity"} size="sm" />
      <div>
        {step.round > 0 && row.steps[i - 1]?.round !== step.round &&
          <small>{t("第 {n} 轮", { n: step.round })}</small>}
        {step.path && <button type="button" className="atlas-ask-path" title={t("在图谱中定位")}
          onClick={() => onLocate(step.path!)}>{step.path}{step.line ? ":" + step.line : ""}</button>}
        <div>{step.text}</div>
      </div>
    </div>)}
    {row.message && row.message !== row.steps.at(-1)?.text &&
      <div className="atlas-ask-outcome" data-state={row.state}>{row.message}</div>}
  </>;
}

export function AtlasSidecar({ owner, open, status, issue, files, revision, path,
  onSelect, onLocate, onUpdate, onStatus, onClose }: {
  owner: AtlasOwner; open: boolean; status?: NativeAtlasSidecarStatus; issue?: string;
  files: readonly AtlasFile[]; revision?: string; path: string;
  onSelect: (path: string) => void;
  onLocate: (path: string) => void;
  onUpdate: (action: "refresh" | "cancel") => void;
  onStatus: (status: NativeAtlasSidecarStatus) => void;
  onClose: () => void;
}) {
  const { t, locale } = useUiLanguage();
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const feed = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const choices = useMemo(() => open && files.map(file => <option key={file.path} value={file.path}>
    {file.path}
  </option>), [open, files]);
  const rows = useMemo(() => status && open ? timeline(status) : [], [open, status]);
  useLayoutEffect(() => {
    if (!open) pinned.current = true;
    if (feed.current && pinned.current) feed.current.scrollTop = feed.current.scrollHeight;
  }, [open, rows, error, issue]);
  if (!open) return null;

  const updating = status?.state === "queued" || status?.state === "running";
  const details = status?.details;
  const active = details?.questions.find(q => q.state === "running");
  const selected = files.some(file => file.path === path) ? path : "";
  const draft = drafts[selected] ?? "";
  const canAsk = !!selected && !!revision && !!draft.trim() && !active && !pending;
  async function askOrStop() {
    if (pending || (!active && (!canAsk || !revision))) return;
    setPending(true);
    setError("");
    try {
      const result = await updateAtlasSidecar(owner, active
        ? { action: "cancelQuestion", id: active.id }
        : { action: "ask", path: selected, question: draft.trim(), revision: revision! });
      if (!active) {
        pinned.current = true;
        setDrafts(old => old[selected] === draft ? { ...old, [selected]: "" } : old);
      }
      onStatus(result);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setPending(false);
    }
  }

  return <aside data-atlas-sidecar-panel className="atlas-ask" aria-label={t("图谱旁问")}
    onKeyDown={event => { if (event.key === "Escape") { event.stopPropagation(); onClose(); } }}>
    <header>
      <UiIcon name="sparkles" size="lg" />
      <strong>{t("图谱旁问")}</strong>
      <Button size="sm" data-atlas-sidecar-update={updating ? "cancel" : "refresh"}
        onClick={() => { pinned.current = true; onUpdate(updating ? "cancel" : "refresh"); }}>
        {updating ? <span className="workroom-atlas-sidecar-spinner" /> : <UiIcon name="reload" size="sm" />}
        {t(updating ? "停止解读" : "更新白话")}
      </Button>
      <Button variant="icon" icon="right-sidebar" data-atlas-sidecar-close
        aria-label={t("收起旁问")} title={t("收起旁问")} onClick={onClose} />
    </header>
    <div className="atlas-ask-feed" ref={feed} role="log" onScroll={({ currentTarget: el }) => {
      pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
    }}>
      {!rows.length && !issue && <div className="atlas-ask-empty">
        <UiIcon name="sparkles" size="xl" />
        <strong>{details?.model || t("图谱副核心")}</strong>
        {details ? t("点选图谱中的文件，或从下方选择文件提问。") : t("正在读取旁问记录…")}
      </div>}
      {rows.map((row) => {
        const time = row.at ? new Date(row.at).toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit" }) : "";
        const meta = <div className="atlas-ask-meta">
          <UiIcon name="sparkles" size="sm" />{row.model || t("图谱副核心")}<time>{time}</time>
        </div>;
        if ("steps" in row) {
          const first = row.steps[0];
          const request = first?.kind === "status" && !first.round ? first.text : "";
          const title = request || t("更新白话");
          const update = <>{meta}<UpdateTurn onLocate={onLocate}
            row={request ? { ...row, steps: row.steps.slice(1) } : row} /></>;
          return details?.previous?.includes(row)
            ? <details key={"past-" + row.at}><summary>{title} · {time}</summary>{update}</details>
            : <article key="current"><div className="atlas-ask-prompt">{title}</div>{update}</article>;
        }
        return <article key={row.id}>
          <div className="atlas-ask-prompt">
            <button type="button" className="atlas-ask-path" title={t("在图谱中定位")}
              onClick={() => onLocate(row.path)}>{row.path}</button>
            {row.question}
          </div>
          {meta}
          {row.fileChanged && row.state === "ready" && <small>{t("基于之前的版本")}</small>}
          <div data-atlas-sidecar-answer={row.state}>
            {row.answer && <Message text={row.answer} />}
            {row.state === "running" && <span><i className="workroom-atlas-sidecar-spinner" /> {row.message || t("正在回答…")}</span>}
            {row.state === "cancelled" && t("已停止")}
            {row.state === "error" && row.message}
          </div>
        </article>;
      })}
    </div>
    {(issue || error) && <div className="atlas-ask-error" role="alert">{error || issue}</div>}
    <div className="atlas-ask-composer">
      <select data-atlas-sidecar-file value={selected} aria-label={t("选择文件")} title={selected}
        onChange={event => onSelect(event.target.value)}>
        <option value="">{t("选择文件")}</option>
        {choices}
      </select>
      <Textarea rows={2} data-atlas-sidecar-question aria-label={t("旁问")} disabled={!selected}
        placeholder={t(details?.questions.some(row => row.path === selected) ? "继续问这个文件…" : "这个文件是做什么的？")}
        value={draft} onChange={event => setDrafts({ ...drafts, [selected]: event.target.value })}
        onKeyDown={event => {
          handleComposerEnterKey(event, {
            value: draft,
            onChange: next => setDrafts({ ...drafts, [selected]: next }),
            onSend: () => { if (canAsk) void askOrStop(); },
          });
        }} />
      <div className="atlas-ask-actions">
        <small>{t("Enter 发送 · Shift+Enter 换行")}</small>
        {active ? <Button variant="primary" icon="stop" data-atlas-sidecar-stop aria-label={t("停止旁问")}
          title={t("停止旁问")} disabled={pending} onClick={askOrStop} />
        : <Button variant="primary" icon="send" data-atlas-sidecar-send aria-label={t("发送")}
          title={t("发送")} disabled={!canAsk} onClick={askOrStop} />}
      </div>
    </div>
  </aside>;
}
