import type { Conversation, Project } from "./generated";
import { engineBadgeMeta } from "./cliEnginesApi";

type ProjectGroup = {
  id: string;
  name: string;
  label: string;
  known: boolean;
  removed: boolean;
  rows: Conversation[];
};

export type EngineGroup = {
  id: string;
  label: string;
  tone: string;
  rows: Conversation[];
};

export function groupSidebarConversations(threads: readonly Conversation[], projects: readonly Project[]): {
  ordinary: Conversation[];
  projects: ProjectGroup[];
} {
  const ordinary: Conversation[] = [];
  const byProject = new Map<string, Omit<ProjectGroup, "label">>(
    projects.map(project => [project.id, {
      id: project.id, name: project.name, known: true, removed: !!project.removed, rows: [],
    }]),
  );
  for (const thread of threads) {
    if (!thread.projectId) {
      ordinary.push(thread);
      continue;
    }
    let group = byProject.get(thread.projectId);
    if (!group) {
      group = { id: thread.projectId, name: "", known: false, removed: false, rows: [] };
      byProject.set(group.id, group);
    }
    if (!group.name && thread.projectName) group.name = thread.projectName;
    group.rows.push(thread);
  }

  const counts = new Map<string, number>();
  const groups = [...byProject.values()];
  for (const group of groups) {
    group.name ||= "项目名称待核对";
    counts.set(group.name, (counts.get(group.name) ?? 0) + 1);
  }
  const shortId = (id: string) => id.length > 8 ? "…" + id.slice(-6) : id;
  return {
    ordinary,
    projects: groups.map(group => {
      if (counts.get(group.name) === 1) return { ...group, label: group.name };
      const short = shortId(group.id);
      const duplicate = groups.some(other => other !== group && other.name === group.name && shortId(other.id) === short);
      const identity = duplicate ? group.id : short;
      return { ...group, label: group.name + " · " + identity };
    }),
  };
}

export function groupSidebarByEngine(threads: readonly Conversation[]): EngineGroup[] {
  const order = [
    "cli:agy", "cli:codex", "cli:workbuddy", "cli:grok",
    "cli:claude", "cli:cursor", "cli:gemini", "cli:copilot",
    "cli:kimi", "cli:qwen", "cli:opencode", "cli:qoder",
    "api",
  ];
  const map = new Map<string, EngineGroup>();
  for (const thread of threads) {
    const meta = engineBadgeMeta(thread.engineBinding);
    let bucket = map.get(meta.groupKey);
    if (!bucket) {
      bucket = { id: meta.groupKey, label: meta.groupLabel, tone: meta.tone, rows: [] };
      map.set(meta.groupKey, bucket);
    }
    bucket.rows.push(thread);
  }
  return [...map.values()].sort((a, b) => {
    const ia = order.indexOf(a.id);
    const ib = order.indexOf(b.id);
    if (ia !== -1 && ib !== -1) return ia - ib;
    if (ia !== -1) return -1;
    if (ib !== -1) return 1;
    return a.label.localeCompare(b.label);
  });
}

export function parentConversationId(row: Conversation): string {
  return row.handoffFrom?.conversationId || row.forkOf?.conversationId || "";
}

export function buildSupervisionTree(rows: readonly Conversation[]): {
  roots: Conversation[];
  childrenByParent: Map<string, Conversation[]>;
} {
  const idSet = new Set(rows.map(r => r.id));
  const childrenByParent = new Map<string, Conversation[]>();
  const parentOf = new Map<string, string>();
  const attached = new Set<string>();
  const wouldCycle = (childId: string, parentId: string): boolean => {
    let cur: string | undefined = parentId;
    const seen = new Set<string>([childId]);
    while (cur) {
      if (seen.has(cur)) return true;
      seen.add(cur);
      cur = parentOf.get(cur);
    }
    return false;
  };
  for (const row of rows) {
    const parentId = parentConversationId(row);
    if (parentId && parentId !== row.id && idSet.has(parentId) && !wouldCycle(row.id, parentId)) {
      parentOf.set(row.id, parentId);
      let list = childrenByParent.get(parentId);
      if (!list) {
        list = [];
        childrenByParent.set(parentId, list);
      }
      list.push(row);
      attached.add(row.id);
    }
  }
  const roots = rows.filter(r => !attached.has(r.id));
  return { roots, childrenByParent };
}

export function collectSubtreeRows(
  root: Conversation,
  childrenByParent: ReadonlyMap<string, Conversation[]>,
  visited: ReadonlySet<string> = new Set(),
): Conversation[] {
  const result: Conversation[] = [];
  const seen = new Set(visited);
  const visit = (node: Conversation) => {
    if (seen.has(node.id)) return;
    seen.add(node.id);
    result.push(node);
    for (const child of childrenByParent.get(node.id) ?? []) {
      visit(child);
    }
  };
  visit(root);
  return result;
}

export function countSubtreeDescendants(
  parentId: string,
  childrenByParent: ReadonlyMap<string, Conversation[]>,
  visited: ReadonlySet<string> = new Set(),
): number {
  let count = 0;
  const seen = new Set(visited);
  seen.add(parentId);
  const walk = (id: string) => {
    for (const child of childrenByParent.get(id) ?? []) {
      if (seen.has(child.id)) continue;
      seen.add(child.id);
      count += 1;
      walk(child.id);
    }
  };
  walk(parentId);
  return count;
}

export function filterSupervisionTree(
  roots: readonly Conversation[],
  childrenByParent: ReadonlyMap<string, Conversation[]>,
  options: {
    queryActive: boolean;
    onlyActive: boolean;
    matchesQuery: (row: Conversation) => boolean;
    matchesActive: (row: Conversation) => boolean;
  },
): {
  roots: Conversation[];
  childrenByParent: Map<string, Conversation[]>;
} {
  if (!options.queryActive && !options.onlyActive) {
    return {
      roots: [...roots],
      childrenByParent: new Map(childrenByParent),
    };
  }
  const filteredChildren = new Map<string, Conversation[]>();
  const visit = (
    node: Conversation,
    ancestorMatchedQuery: boolean,
    pathSeen: ReadonlySet<string>,
  ): Conversation | null => {
    if (pathSeen.has(node.id)) return null;
    const nextSeen = new Set(pathSeen);
    nextSeen.add(node.id);
    const selfQuery = !options.queryActive || options.matchesQuery(node);
    const selfActive = !options.onlyActive || options.matchesActive(node);
    const selfDirect = selfQuery && selfActive;
    const rawChildren = childrenByParent.get(node.id) ?? [];
    const keptChildren: Conversation[] = [];
    for (const child of rawChildren) {
      const kept = visit(child, ancestorMatchedQuery || (options.queryActive && selfQuery), nextSeen);
      if (kept) keptChildren.push(kept);
    }
    if (selfDirect || keptChildren.length > 0 || (!options.onlyActive && ancestorMatchedQuery)) {
      if (keptChildren.length > 0) filteredChildren.set(node.id, keptChildren);
      return node;
    }
    return null;
  };
  const filteredRoots: Conversation[] = [];
  for (const root of roots) {
    const kept = visit(root, false, new Set());
    if (kept) filteredRoots.push(kept);
  }
  return { roots: filteredRoots, childrenByParent: filteredChildren };
}

export function sidebarConversationsInScope(threads: readonly Conversation[], archived: boolean, query: string, projectName = "") {
  const pinned: Conversation[] = [];
  const recent: Conversation[] = [];
  for (const thread of threads) {
    if (!!thread.archived !== archived) continue;
    const engineMeta = engineBadgeMeta(thread.engineBinding);
    const names = [projectName, thread.projectName ?? "", engineMeta.groupLabel, engineMeta.detailLabel];
    if (query && !names.some(name => `${thread.title} ${name}`.toLocaleLowerCase().includes(query))) continue;
    (thread.pinned ? pinned : recent).push(thread);
  }
  return [...pinned, ...recent];
}

const ENGINE_PREFIX_ALIASES: Record<string, string[]> = {
  agy: ["agy", "antigravity"],
  codex: ["codex"],
  workbuddy: ["workbuddy", "codebuddy"],
  grok: ["grok"],
  claude: ["claude", "claude-code"],
  cursor: ["cursor", "cursor-agent"],
  gemini: ["gemini", "gemini-cli"],
  copilot: ["copilot", "github-copilot"],
  kimi: ["kimi", "kimi-code"],
  qwen: ["qwen", "qwen-code"],
  opencode: ["opencode"],
  qoder: ["qoder", "qodercli"],
};

// 当行内已展示引擎徽章时，仅在展示层面去掉标题开头与该引擎重复的 "Codex: " / "WorkBuddy: " 前缀，
// 保留原标题用于 tooltip 与重命名，让窄侧栏里能读出更多真实任务名。
export function formatSidebarThreadTitle(
  rawTitle: string,
  engineShortLabel: string,
  engineId?: string | null,
  stripRedundantPrefix = false,
): string {
  const trimmed = String(rawTitle || "").trim();
  if (!trimmed || !stripRedundantPrefix) return trimmed || rawTitle;
  const candidates = new Set<string>();
  if (engineShortLabel.trim()) candidates.add(engineShortLabel.trim().toLowerCase());
  const eid = String(engineId || "").trim().toLowerCase();
  if (eid) {
    candidates.add(eid);
    for (const alias of ENGINE_PREFIX_ALIASES[eid] ?? []) candidates.add(alias);
  }
  const match = trimmed.match(/^(?:\[\s*([^\]]+?)\s*\]\s*[:：\-—·|]?|([A-Za-z][A-Za-z0-9_-]{1,20})\s*[:：\-—·|])\s*(.+)$/);
  if (!match) return trimmed;
  const prefix = (match[1] || match[2] || "").trim().toLowerCase();
  const rest = (match[3] || "").trim();
  if (rest && candidates.has(prefix)) {
    return rest;
  }
  return trimmed;
}
