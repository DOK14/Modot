// 从会话入口新建项目、打开现有检出、独立 Git 导入或 GitHub MCP 快捷导入。
import { useUiLanguage } from "./UiLanguage";
import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Dialog } from './Dialog';
import { api } from './client';
import type { Project, RepositoryImport } from './generated';
import { validateReply } from './validate';
import {
  authorizeDefaultWorkFolder,
  chooseWorkFolder,
  configureWorkFolder,
  copyLocationPath,
  pickLocalFolder,
  revealLocation,
  workFolderQuery,
  type LocationTarget,
} from './workFolders';
import { useToast } from './ui';
import './work-folders.css';

const importRoute = '/api/v2/projects/imports';

type GitHubSourceRepo = {
  fullName: string;
  name: string;
  private: boolean;
  httpsUrl: string;
  sshUrl: string;
  importedProjectId?: string | null;
  importedProjectName?: string | null;
};

type GitHubSourcesResponse = {
  connected: boolean;
  pluginInstalled: boolean;
  pluginId?: string | null;
  server?: string;
  revision?: number;
  login?: string;
  installUrl?: string | null;
  manageUrl?: string | null;
  installations: Array<{ id: number; owner: string; manageUrl?: string | null }>;
  selectedInstallationId?: number | null;
  repositories: GitHubSourceRepo[];
  nextPage?: number | null;
};

type SshIdentityOption = {
  id: string;
  label: string;
  fingerprint: string;
  publicKey: string;
};

type ParsedGitInput = {
  url: string;
  mode: 'https' | 'ssh';
  suggestedName?: string;
};

function normalizeFolderPath(value?: string | null): string {
  return (value || '').trim().replace(/[\\/]+$/, '').replace(/\//g, '\\').toLowerCase();
}

function sameFolderPath(a?: string | null, b?: string | null): boolean {
  const na = normalizeFolderPath(a);
  const nb = normalizeFolderPath(b);
  return Boolean(na && nb && na === nb);
}

const cloneValueFlags = new Set(['-b', '--branch', '--depth', '-o', '--origin', '--shallow-since', '--shallow-exclude', '--filter']);
const cloneBoolFlags = new Set([
  '--single-branch', '--no-single-branch', '--recursive', '--recurse-submodules',
  '--no-tags', '--tags', '-q', '--quiet', '-v', '--verbose', '--progress',
  '--no-checkout', '-n', '--shallow-submodules', '--ipv4', '-4', '--ipv6', '-6',
]);

function splitCommandTokens(raw: string): string[] {
  const tokens: string[] = [];
  let current = '';
  let quote: '"' | "'" | null = null;
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i];
    if (quote) {
      if (ch === quote) quote = null;
      else current += ch;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (/\s/.test(ch)) {
      if (current) { tokens.push(current); current = ''; }
    } else {
      current += ch;
    }
  }
  if (current) tokens.push(current);
  return tokens;
}

function parseGitInput(raw: string): ParsedGitInput | null {
  const text = raw.trim();
  if (!text) return null;
  let urlToken = text;
  let explicitName: string | undefined;
  if (/^git(?:\.exe)?\s+clone(?:\s|$)/i.test(text)) {
    const tokens = splitCommandTokens(text);
    const positional: string[] = [];
    let afterSep = false;
    for (let i = 2; i < tokens.length; i += 1) {
      const tok = tokens[i];
      if (!afterSep && tok === '--') { afterSep = true; continue; }
      if (!afterSep && tok.startsWith('-')) {
        const eq = tok.indexOf('=');
        const flag = eq >= 0 ? tok.slice(0, eq) : tok;
        if (cloneValueFlags.has(flag)) {
          if (eq < 0) i += 1;
          continue;
        }
        if (cloneBoolFlags.has(flag) && eq < 0) continue;
        return null;
      }
      positional.push(tok);
    }
    if (positional.length < 1 || positional.length > 2) return null;
    urlToken = positional[0];
    explicitName = positional[1];
  }
  if (/^git@[A-Za-z0-9.-]+:[A-Za-z0-9_./-]+$/.test(urlToken) || /^ssh:\/\/git@[A-Za-z0-9.-]+(?::\d+)?\/[A-Za-z0-9_./-]+$/.test(urlToken)) {
    const tail = urlToken.split(/[/:]/).at(-1)?.replace(/\.git$/i, '');
    return { url: urlToken, mode: 'ssh', suggestedName: explicitName || tail };
  }
  if (/^https:\/\/[A-Za-z0-9.-]+\/[A-Za-z0-9_.~/-]+$/.test(urlToken)) {
    const tail = urlToken.split('/').at(-1)?.replace(/\.git$/i, '');
    return { url: urlToken, mode: 'https', suggestedName: explicitName || tail };
  }
  return null;
}

export function NewFolderProject({onCreate, onImported, onClose}: {
  onCreate: (name?: string) => Promise<boolean>;
  onImported: (project: Project) => Promise<void>;
  onClose: () => void;
}) {
  const { t } = useUiLanguage();
  const { toast } = useToast();
  const [name, setName] = useState('');
  const [url, setUrl] = useState('');
  const [remote, setRemote] = useState(false);
  const [importTab, setImportTab] = useState<'git' | 'github'>('git');
  const [customDir, setCustomDir] = useState<string | null>(null);
  const [updateGlobalRoot, setUpdateGlobalRoot] = useState(true);
  const [sshIdentityId, setSshIdentityId] = useState('');
  const [ghInstallationId, setGhInstallationId] = useState<number>();
  const [ghPage, setGhPage] = useState(1);
  const [ghSearch, setGhSearch] = useState('');
  const [ghGen, setGhGen] = useState(0);
  const [selectedRepo, setSelectedRepo] = useState<GitHubSourceRepo | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [errorCode, setErrorCode] = useState('');
  const [job, setJob] = useState<RepositoryImport>();
  const waitingForOAuth = useRef(false);

  const root = useQuery(workFolderQuery);
  const parsedGit = useMemo(() => parseGitInput(url), [url]);
  const isSshMode = remote && importTab === 'git' && parsedGit?.mode === 'ssh';

  const githubSources = useQuery({
    queryKey: ['import-github-sources', ghInstallationId, ghPage, ghGen],
    enabled: remote,
    retry: false,
    refetchOnWindowFocus: false,
    gcTime: 0,
    queryFn: () => {
      const qs = new URLSearchParams();
      if (ghInstallationId) qs.set('installationId', String(ghInstallationId));
      if (ghPage > 1) qs.set('page', String(ghPage));
      const suffix = qs.toString() ? `?${qs.toString()}` : '';
      return api<GitHubSourcesResponse>(`${importRoute}/github-sources${suffix}`);
    },
  });

  const sshIdentities = useQuery({
    queryKey: ['import-ssh-identities'],
    enabled: isSshMode,
    retry: false,
    refetchOnWindowFocus: false,
    queryFn: () => api<{ identities: SshIdentityOption[] }>(`${importRoute}/ssh-identities`),
  });

  useEffect(() => {
    function onFocus() {
      if (waitingForOAuth.current) {
        waitingForOAuth.current = false;
        setGhPage(1);
        setGhGen(v => v + 1);
      }
    }
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, []);

  const active = job?.state === 'running' || job?.state === 'stopping';
  const dismiss = () => { if (!busy && !active) onClose(); };

  const inferredName = remote
    ? (importTab === 'github'
      ? (name.trim() || selectedRepo?.name || '')
      : (name.trim() || parsedGit?.suggestedName || url.trim().split(/[/:]/).at(-1)?.replace(/\.git$/i, '') || ''))
    : name.trim();

  const saveBase = customDir
    ? (updateGlobalRoot ? `${customDir}\\projects` : customDir)
    : root.data?.projects;
  const destination = saveBase && inferredName ? `${saveBase}\\${inferredName}` : saveBase;
  const hasAuthorizedDest = Boolean(customDir || root.data?.selectionRevision);
  const isAtDefaultRoot = !customDir && sameFolderPath(root.data?.path, root.data?.defaultPath);
  const showUseDefault = Boolean(root.data?.defaultPath && (!hasAuthorizedDest || !isAtDefaultRoot));

  const filteredRepos = useMemo(() => {
    const list = githubSources.data?.repositories ?? [];
    const q = ghSearch.trim().toLowerCase();
    return q ? list.filter(repo => repo.fullName.toLowerCase().includes(q)) : list;
  }, [githubSources.data?.repositories, ghSearch]);

  useEffect(() => {
    if (!active || !job) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const next = await api<RepositoryImport>(importRoute + '/' + job.id);
        if (disposed) return;
        if (next.state === 'completed' && next.project) {
          setBusy(true);
          try {
            await onImported(next.project);
            if (!disposed) onClose();
          } catch (err) {
            if (!disposed) setError((err as Error).message);
          } finally {
            if (!disposed) {
              setBusy(false);
              setJob(next);
            }
          }
          return;
        }
        if (next.state !== 'running' && next.state !== 'stopping') {
          setJob(next);
          setErrorCode(next.code || '');
          setError(next.error || t("未取得导入结果，请核对项目列表。"));
          return;
        }
      } catch (err) {
        if (!disposed) setError((err as Error).message);
      }
      if (!disposed) timer = setTimeout(poll, 500);
    };
    timer = setTimeout(poll, 250);
    return () => { disposed = true; clearTimeout(timer); };
  }, [active, job]);

  async function pickImportDirectory() {
    setBusy(true);
    setError('');
    setErrorCode('');
    try {
      const picked = await pickLocalFolder();
      if (picked) {
        setCustomDir(picked);
      }
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function useDefaultDirectory() {
    setBusy(true);
    setError('');
    setErrorCode('');
    try {
      await authorizeDefaultWorkFolder();
      setCustomDir(null);
      await root.refetch();
      toast({
        title: t("已切换回 Modot 默认工作目录"),
        tone: "success",
        durationMs: 2600,
      });
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function openSaveDirectory() {
    setError('');
    try {
      await revealLocation({ target: 'projects-root' });
    } catch (err) {
      setError((err as Error).message || t("无法打开目标位置"));
    }
  }

  async function createSshKey() {
    setBusy(true);
    setError('');
    try {
      const res = await api<{ identity: SshIdentityOption }>(`${importRoute}/ssh-identities`, {
        operation: 'create',
        confirm: true,
      });
      await sshIdentities.refetch();
      setSshIdentityId(res.identity.id);
      if (navigator.clipboard?.writeText && res.identity.publicKey) {
        await navigator.clipboard.writeText(res.identity.publicKey);
      }
      toast({
        title: t("已生成新 SSH 公钥并复制到剪贴板，请添加到代码托管平台后再导入。"),
        tone: "success",
        durationMs: 4200,
      });
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function openGitHubManage() {
    const targetUrl = githubSources.data?.manageUrl || githubSources.data?.installUrl;
    if (!targetUrl) return;
    setError('');
    try {
      await window.workbench.openOAuth(targetUrl);
      waitingForOAuth.current = true;
    } catch (err) {
      setError((err as Error).message);
    }
  }

  async function submit(existing = false) {
    if (busy || active) return;
    setBusy(true);
    setError('');
    setErrorCode('');
    try {
      if (remote && !existing) {
        if (importTab === 'github' && !selectedRepo) {
          setError(t("未选择要导入的 GitHub 仓库。"));
          return;
        }
        let workFolderRevision = root.data?.selectionRevision || undefined;
        let destinationDir: string | undefined;
        if (customDir) {
          if (updateGlobalRoot) {
            const updated = await configureWorkFolder(customDir);
            workFolderRevision = updated.selectionRevision || undefined;
            await root.refetch();
          } else {
            destinationDir = customDir;
            workFolderRevision = undefined;
          }
        }
        if (!workFolderRevision && !destinationDir) {
          setError(t("请选择工作总目录。"));
          return;
        }
        const payload: Record<string, unknown> = {
          confirm: true,
          ...(name.trim() ? { name: name.trim() } : {}),
          ...(destinationDir ? { destinationDir } : { workFolderRevision }),
        };
        if (importTab === 'github' && selectedRepo) {
          payload.githubSource = {
            pluginId: githubSources.data?.pluginId,
            server: githubSources.data?.server,
            repository: selectedRepo.fullName,
            private: selectedRepo.private,
          };
        } else {
          payload.url = url.trim();
          if (isSshMode && sshIdentityId) {
            payload.sshIdentityId = sshIdentityId;
          }
        }
        setJob(await api<RepositoryImport>(importRoute, payload, false, undefined, body => validateReply(importRoute, 'POST', body)));
      } else {
        if (!existing && customDir && updateGlobalRoot) {
          await configureWorkFolder(customDir);
          await root.refetch();
        }
        if (await onCreate(existing ? undefined : name.trim())) {
          onClose();
        }
      }
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function cancel() {
    if (!job || job.state !== 'running') return;
    setBusy(true);
    try {
      const next = await api<RepositoryImport>(importRoute + '/' + job.id + '/cancel', {});
      if (next.state === 'stopping') setJob(next);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const canImport = remote && hasAuthorizedDest && (importTab === 'github' ? !!selectedRepo : !!url.trim());

  return <div className="new-project-backdrop" onClick={dismiss}><Dialog label={t(remote ? "导入仓库" : "新建项目")} className={remote ? "new-project-dialog import-project-dialog" : "new-project-dialog"} onClose={dismiss}>
    <header>
      <h2>{t(remote ? "导入仓库" : "新建项目")}</h2>
      <button aria-label={t("关闭新建项目")} disabled={busy || active} onClick={onClose}>×</button>
    </header>
    <form onSubmit={event => { event.preventDefault(); void submit(); }}>
      {remote && <div className="import-mode-tabs" role="tablist" aria-label={t("导入仓库")}>
        <button type="button" role="tab" aria-selected={importTab === 'git'} disabled={busy || active}
          onClick={() => { setImportTab('git'); setError(''); setErrorCode(''); }}>
          {t("从 Git 导入")}
        </button>
        <button type="button" role="tab" aria-selected={importTab === 'github'} disabled={busy || active}
          onClick={() => { setImportTab('github'); setError(''); setErrorCode(''); }}>
          <span>{t("从 GitHub 快捷导入")}</span>
          {githubSources.data?.connected && githubSources.data.login && (
            <span className="import-tab-badge">@{githubSources.data.login}</span>
          )}
        </button>
      </div>}

      {remote && importTab === 'git' && <>
        <label>{t("Git 仓库地址或 git clone 命令")}
          <input autoFocus type="text" value={url} disabled={busy || active}
            onChange={event => { setUrl(event.target.value); setError(''); setErrorCode(''); }}
            placeholder={t("支持公开 HTTPS、SSH 地址或直接粘贴 git clone 命令")} />
        </label>
        {parsedGit && <p className="import-parsed-hint">
          <span className="import-repo-badge">{t(parsedGit.mode === 'ssh' ? "已识别 SSH 私有仓库" : "已识别公开 HTTPS 仓库")}</span>
          <code>{parsedGit.url}</code>
        </p>}
        {isSshMode && <div className="import-ssh-row">
          <label>{t("本机 SSH 密钥（可选）")}
            <select value={sshIdentityId} disabled={busy || active} onChange={event => setSshIdentityId(event.target.value)}>
              <option value="">{t("自动（默认 SSH / Agent）")}</option>
              {(sshIdentities.data?.identities ?? []).map(item => (
                <option key={item.id} value={item.id}>{item.label} · {item.fingerprint.slice(0, 18)}</option>
              ))}
            </select>
          </label>
          <button type="button" disabled={busy || active} onClick={() => void createSshKey()}>{t("新建密钥")}</button>
        </div>}
      </>}

      {remote && importTab === 'github' && <div className="import-github-panel">
        {githubSources.isFetching && !githubSources.data && (
          <p role="status">{t("正在检测已连接的 GitHub 账号与授权仓库…")}</p>
        )}
        {githubSources.error && <div className="import-github-empty">
          <p role="alert">{(githubSources.error as Error).message}</p>
          <button type="button" onClick={() => setGhGen(v => v + 1)}>{t("重试")}</button>
        </div>}
        {githubSources.data && !githubSources.data.connected && <div className="import-github-empty">
          <strong>{t("尚未连接 GitHub 账号")}</strong>
          <p>{t("在左侧「插件」页面连接 GitHub 账号并开放授权仓库后，即可在此快捷选择公开与私有仓库一键导入。")}</p>
          <div className="import-github-empty-actions">
            <button type="button" disabled={githubSources.isFetching} onClick={() => setGhGen(v => v + 1)}>{t("重新检测")}</button>
            <button type="button" onClick={() => setImportTab('git')}>{t("改用 Git 地址导入")}</button>
          </div>
        </div>}
        {githubSources.data?.connected && <>
          <div className="import-github-toolbar">
            <span className="import-github-account">@{githubSources.data.login}</span>
            {githubSources.data.installations.length > 1 && (
              <select aria-label="GitHub 授权账户" value={githubSources.data.selectedInstallationId ?? ''}
                disabled={busy || active}
                onChange={event => {
                  setGhInstallationId(Number(event.target.value));
                  setGhPage(1);
                  setSelectedRepo(null);
                }}>
                {githubSources.data.installations.map(inst => (
                  <option key={inst.id} value={inst.id}>{inst.owner}</option>
                ))}
              </select>
            )}
            <span className="work-folder-row-actions">
              {(githubSources.data.manageUrl || githubSources.data.installUrl) && (
                <button type="button" disabled={busy || active} onClick={() => void openGitHubManage()}>{t("管理授权")}</button>
              )}
              <button type="button" disabled={busy || active || githubSources.isFetching}
                onClick={() => setGhGen(v => v + 1)}>{t("刷新")}</button>
            </span>
          </div>
          <input type="text" value={ghSearch} disabled={busy || active}
            onChange={event => setGhSearch(event.target.value)}
            placeholder={t("筛选已授权仓库…")} />
          {!githubSources.data.repositories.length ? (
            <p className="import-github-empty-note">{t("当前账号下暂无开放授权给 Modot 的仓库，可点击「管理授权」添加。")}</p>
          ) : !filteredRepos.length ? (
            <p className="import-github-empty-note">{t("没有匹配的已授权仓库。")}</p>
          ) : (
            <ul className="import-github-list" role="listbox" aria-label={t("从 GitHub 快捷导入")}>
              {filteredRepos.map(repo => {
                const chosen = selectedRepo?.fullName === repo.fullName;
                return <li key={repo.fullName}>
                  <button type="button" role="option" aria-selected={chosen}
                    className={chosen ? "import-github-item is-selected" : "import-github-item"}
                    disabled={busy || active}
                    onClick={() => { setSelectedRepo(repo); setError(''); setErrorCode(''); }}>
                    <span className="import-github-repo-name">{repo.fullName}</span>
                    <span className="import-github-badges">
                      <span className="import-repo-badge">{t(repo.private ? "私有" : "公开")}</span>
                      {repo.importedProjectId && (
                        <span className="import-repo-badge is-imported"
                          title={t("已作为项目「{name}」导入", { name: repo.importedProjectName || repo.name })}>
                          {t("已导入")}
                        </span>
                      )}
                    </span>
                  </button>
                </li>;
              })}
            </ul>
          )}
          {(ghPage > 1 || githubSources.data.nextPage) && <div className="import-github-pager">
            <button type="button" disabled={busy || active || ghPage <= 1} onClick={() => setGhPage(p => Math.max(1, p - 1))}>{t("上一页")}</button>
            <button type="button" disabled={busy || active || !githubSources.data.nextPage} onClick={() => setGhPage(githubSources.data!.nextPage!)}>{t("下一页")}</button>
          </div>}
        </>}
      </div>}

      <label>{t(remote ? "项目文件夹名称（可选）" : "项目名称")}
        <input autoFocus={!remote} aria-label={t(remote ? "项目文件夹名称" : "项目名称")} maxLength={80}
          value={name} disabled={busy || active} onChange={event => setName(event.target.value)}
          placeholder={remote ? (inferredName || t("默认使用仓库名称")) : t("例如：我的网站")} />
      </label>

      <div className="import-location-block">
        <div className="import-location-head">
          <span className="import-location-label">{t("保存位置")}</span>
          <span className="work-folder-row-actions">
            {showUseDefault && (
              <button type="button" disabled={busy || active} onClick={() => void useDefaultDirectory()}>
                {t("使用 Modot 默认目录")}
              </button>
            )}
            {!customDir && root.data?.projects && (
              <button type="button" disabled={busy || active} onClick={() => void openSaveDirectory()}>
                {t("打开目录")}
              </button>
            )}
            <button type="button" disabled={busy || active} onClick={() => void pickImportDirectory()}>
              {t("更改目录…")}
            </button>
          </span>
        </div>
        <p className="work-folder-location" title={destination || root.data?.projects}>
          {(destination || root.data?.projects) || t(root.error ? "无法打开目标位置" : "正在读取保存位置…")}
        </p>
        {remote && customDir && (
          <label className="project-delete-chats-option">
            <input type="checkbox" checked={updateGlobalRoot} disabled={busy || active}
              onChange={event => setUpdateGlobalRoot(event.target.checked)} />
            <span>{t("同时更新为全局默认工作总目录（取消勾选则仅本次导入到该目录）")}</span>
          </label>
        )}
        {remote && !hasAuthorizedDest && (
          <p className="import-location-note">{t("尚未确认默认保存目录，点击「使用 Modot 默认目录」或「更改目录…」即可导入。")}</p>
        )}
      </div>

      {active && <p role="status">{t(job?.state === "stopping" ? "正在停止导入…" : "正在下载并核对仓库…")}</p>}
      {(error || root.error) && <div className="import-error-block">
        <p role="alert">{error || (root.error as Error)?.message}</p>
        {errorCode === 'github_clone_permission' && selectedRepo && (
          <button type="button" onClick={() => {
            setImportTab('git');
            setUrl(selectedRepo.sshUrl);
            setError('');
            setErrorCode('');
          }}>{t("改用 SSH 地址导入")}</button>
        )}
      </div>}

      <footer>
        {remote ? <>
          <button type="button" disabled={busy || active} onClick={() => { setRemote(false); setCustomDir(null); setError(''); setErrorCode(''); }}>{t("返回")}</button>
          {active
            ? <button type="button" disabled={busy || job?.state === 'stopping'} onClick={() => void cancel()}>{t("取消导入")}</button>
            : <button type="submit" disabled={busy || !canImport}>{t("确认导入")}</button>}
        </> : <>
          <button type="button" disabled={busy} onClick={() => void submit(true)}>{t("打开已有文件夹")}</button>
          <button type="button" disabled={busy} onClick={() => { setRemote(true); setError(''); setErrorCode(''); }}>{t("导入仓库")}</button>
          <button type="submit" disabled={busy || !name.trim() || !root.data || !!root.error}>{t(busy ? "正在创建…" : "创建项目")}</button>
        </>}
      </footer>
    </form>
  </Dialog></div>;
}

export function WorkFolderSettings() {
  const { t } = useUiLanguage();
  const { toast } = useToast();
  const data = useQuery(workFolderQuery);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function change() {
    setBusy(true);
    setError('');
    try {
      if (await chooseWorkFolder()) await data.refetch();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function restoreDefault() {
    setBusy(true);
    setError('');
    try {
      await authorizeDefaultWorkFolder();
      await data.refetch();
      toast({ title: t("已恢复为 Modot 默认工作目录"), tone: "success", durationMs: 2600 });
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const isCustomRoot = Boolean(data.data?.path && data.data?.defaultPath && !sameFolderPath(data.data.path, data.data.defaultPath));
  async function openTarget(target: LocationTarget) {
    setError('');
    try {
      await revealLocation({ target });
    } catch (err) {
      setError((err as Error).message || t("无法打开目标位置"));
    }
  }
  async function copyTarget(target: LocationTarget) {
    setError('');
    try {
      await copyLocationPath({ target });
      toast({ title: t("已复制路径"), tone: "info", durationMs: 2200 });
    } catch (err) {
      setError((err as Error).message || t("无法打开目标位置"));
    }
  }
  const locations: readonly { target: LocationTarget; title: import('./uiMessages').UiMessage; hint: import('./uiMessages').UiMessage; path?: string }[] = [
    { target: "projects-root", title: "项目源码目录", hint: "新建项目和导入的 Git 仓库存放在这里。", path: data.data?.projects },
    { target: "sessions-root", title: "会话与工作树目录", hint: "按「项目 → 会话」嵌套存放工作树、产物与可读记录（纯 ASCII 路径，含 _INDEX.md 索引）。", path: data.data?.sessions },
    { target: "data-root", title: "应用数据与诊断目录", hint: "存放配置、数据库与受保护的底层运行日志。", path: data.data?.dataPath },
  ];
  return <div className="settings-line-block"><div className="settings-line">
    <span className="settings-line-copy">
      <strong>{t("工作总目录")}</strong>
      <small>{t("新项目和独立会话的工作文件放在这里。更改只影响新建内容。")}</small>
    </span>
    <span className="work-folder-row-actions">
      {isCustomRoot && (
        <button type="button" disabled={busy} onClick={() => void restoreDefault()}>{t("恢复默认目录")}</button>
      )}
      <button type="button" disabled={busy || !data.data?.path} onClick={() => void openTarget("work-root")}>{t("打开")}</button>
      <button type="button" disabled={busy} onClick={() => void change()}>{t("更改")}</button>
    </span>
  </div>
    <p className="work-folder-location" title={data.data?.path}>{data.data?.path || t(data.error ? "无法打开目标位置" : "正在读取…")}</p>
    <div className="work-folder-list">
      {locations.map(item => <div key={item.target} className="work-folder-row">
        <div className="work-folder-row-head">
          <span className="work-folder-row-copy">
            <strong>{t(item.title)}</strong>
            <small>{t(item.hint)}</small>
          </span>
          <span className="work-folder-row-actions">
            <button type="button" disabled={busy || !item.path} onClick={() => void openTarget(item.target)}>{t("打开")}</button>
            <button type="button" disabled={busy || !item.path} onClick={() => void copyTarget(item.target)}>{t("复制路径")}</button>
          </span>
        </div>
        <p className="work-folder-location" title={item.path}>{item.path || t("正在读取…")}</p>
      </div>)}
    </div>
    {(error || data.error) && <p role="alert">{error || (data.error as Error)?.message}</p>}
  </div>;
}
