// 对话输入框 `/` 斜杠命令解析、聚合分组、筛选与提示词构造。
// 主要引用方包括 `ComposerSlashMenu.tsx`、`AgentHome.tsx` 和 `ComposerAddMenu.tsx`。

import type { CatalogPackage, CatalogSkill, ExternalMcpServer, SlashCommandItem } from "./extensionCatalog";
import { skillSourceLabel } from "./extensionCatalog";
import type { PluginServer } from "./generated";
import type { UiIconName } from "./UiIcon";
import type { UiTranslator } from "./uiMessages";

export type SlashGroupId = "builtin" | "command" | "skill" | "mcp";

export type SlashBuiltinAction = {
  name: string;
  description: string;
  keywords?: string;
  icon: UiIconName;
  disabled?: boolean;
  disabledReason?: string;
  onRun: () => void;
};

type SlashItemBase = {
  id: string;
  group: SlashGroupId;
  command: string;
  description: string;
  badge?: string;
  argsHint?: string;
  keywords?: string;
  icon: UiIconName;
  tone: "accent" | "info" | "warning" | "neutral";
  disabled?: boolean;
  disabledReason?: string;
};

export type SlashBuiltinItem = SlashItemBase & {
  kind: "builtin";
  onRun: () => void;
};

export type SlashCustomCommandItem = SlashItemBase & {
  kind: "command";
  customCommand: SlashCommandItem;
};

export type SlashSkillItem = SlashItemBase & {
  kind: "skill";
  skill: CatalogSkill;
};

export type SlashMcpItem = SlashItemBase & {
  kind: "mcp";
  mcpSource:
    | { type: "plugin"; pkg: CatalogPackage; server: PluginServer }
    | { type: "external"; server: ExternalMcpServer };
};

export type SlashPaletteItem =
  | SlashBuiltinItem
  | SlashCustomCommandItem
  | SlashSkillItem
  | SlashMcpItem;

export type SlashInputMatch = {
  query: string;
  slashIndex: number;
};

export type SlashTokenMatch = {
  token: string;
  args: string;
};

export type SlashSubmissionMatch = {
  item: SlashPaletteItem;
  args: string;
};

export function standaloneExternalMcpPrompt(serverName: string, t: UiTranslator): string {
  return t("请使用本机已配置的外部 MCP 服务 {server}（工具前缀 mcp__{server}__*）协助处理当前任务。", {
    server: serverName,
  });
}

export function pluginMcpPrompt(pkg: CatalogPackage, server: PluginServer, t: UiTranslator): string {
  return t("请使用已选插件 {name} 的 MCP 服务 {server}（安装 ID {id}，版本 {version}）。先核对本轮的授权和可用工具。", {
    name: pkg.name,
    server: server.name,
    id: pkg.id,
    version: pkg.version,
  });
}

export function buildSlashMcpPrompt(item: SlashMcpItem, t: UiTranslator): string {
  if (item.mcpSource.type === "plugin") {
    return pluginMcpPrompt(item.mcpSource.pkg, item.mcpSource.server, t);
  }
  return standaloneExternalMcpPrompt(item.mcpSource.server.name, t);
}

// 仅在单行前导 `/` 且尚未出现空格或第二个 `/` 时触发补全浮层，避免误触 `/usr/bin` 或 `/api/v2/...` 路径。
export function parseSlashInput(text: string, caret?: number | null): SlashInputMatch | null {
  if (!text || text.includes("\n") || text.includes("\r")) return null;
  const match = /^([ \t]*)\/([^\s/]*)$/.exec(text);
  if (!match) return null;
  const slashIndex = match[1].length;
  if (typeof caret === "number" && caret < slashIndex + 1) return null;
  return { query: match[2], slashIndex };
}

// 提取首段 `/token` 与可选参数；若首段包含第二个 `/`（如 `/api/v2/health` 或 `/usr/local/bin`）则返回 null。
export function parseSlashToken(text: string): SlashTokenMatch | null {
  if (!text) return null;
  const match = /^[ \t]*\/([^\s/]+)(?:[ \t]+([\s\S]*))?$/.exec(text);
  if (!match) return null;
  return {
    token: match[1],
    args: (match[2] ?? "").trim(),
  };
}

// 发送时仅在首段命中已知快捷指令、自定义命令、技能或 `mcp:<server>` 时才拦截展开；未知项返回 null 走普通发送。
export function parseSlashSubmission(
  text: string,
  items: readonly SlashPaletteItem[],
): SlashSubmissionMatch | null {
  const parsed = parseSlashToken(text);
  if (!parsed) return null;
  const target = parsed.token.toLocaleLowerCase();
  const hit = items.find(item => item.command.toLocaleLowerCase() === target);
  if (!hit) return null;
  // 快捷指令不带正文参数，若用户写了 `/new 额外内容` 则不误吞原消息。
  if (hit.kind === "builtin" && parsed.args.length > 0) return null;
  return { item: hit, args: parsed.args };
}

export function slashGroupLabel(group: SlashGroupId, t: UiTranslator): string {
  switch (group) {
    case "builtin":
      return t("快捷指令");
    case "command":
      return t("自定义命令");
    case "skill":
      return t("技能");
    case "mcp":
      return t("MCP 服务");
  }
}

export function buildSlashItems(params: {
  builtins: readonly SlashBuiltinAction[];
  commands: readonly SlashCommandItem[];
  skills: readonly CatalogSkill[];
  pluginServices: readonly { pkg: CatalogPackage; server: PluginServer }[];
  externalServices: readonly ExternalMcpServer[];
  t: UiTranslator;
}): SlashPaletteItem[] {
  const { builtins, commands, skills, pluginServices, externalServices, t } = params;
  const items: SlashPaletteItem[] = [];

  for (const action of builtins) {
    items.push({
      id: `builtin:${action.name}`,
      kind: "builtin",
      group: "builtin",
      command: action.name,
      description: action.description,
      keywords: action.keywords,
      icon: action.icon,
      tone: "neutral",
      disabled: action.disabled,
      disabledReason: action.disabledReason,
      onRun: action.onRun,
    });
  }

  for (const cmd of commands) {
    const levelBadge = cmd.level === "项目"
      ? t("项目")
      : cmd.level === "用户"
        ? t("用户")
        : cmd.level;
    items.push({
      id: `command:${cmd.level}:${cmd.name}`,
      kind: "command",
      group: "command",
      command: cmd.name,
      description: cmd.desc || (cmd.source ? cmd.source : t("自定义斜杠命令")),
      argsHint: cmd.args || undefined,
      badge: levelBadge || undefined,
      keywords: `${cmd.name} ${cmd.desc} ${cmd.args} ${cmd.level} ${cmd.source ?? ""} command 命令`,
      icon: "command",
      tone: "accent",
      customCommand: cmd,
    });
  }

  for (const skill of skills) {
    const sourceLabel = skillSourceLabel(skill, t);
    items.push({
      id: `skill:${skill.key}`,
      kind: "skill",
      group: "skill",
      command: skill.name,
      description: skill.description || sourceLabel,
      badge: sourceLabel,
      keywords: `${skill.name} ${skill.description ?? ""} ${sourceLabel} skill 技能`,
      icon: "sparkles",
      tone: "warning",
      skill,
    });
  }

  const seenMcpNames = new Set<string>();
  for (const { pkg, server } of pluginServices) {
    const norm = server.name.toLocaleLowerCase();
    if (seenMcpNames.has(norm)) continue;
    seenMcpNames.add(norm);
    items.push({
      id: `mcp:plugin:${pkg.id}/${server.name}`,
      kind: "mcp",
      group: "mcp",
      command: `mcp:${server.name}`,
      description: `${pkg.name} · MCP · ${pkg.version}`,
      badge: t("插件 MCP"),
      keywords: `mcp ${server.name} ${pkg.name} ${pkg.id}`,
      icon: "extensions",
      tone: "info",
      mcpSource: { type: "plugin", pkg, server },
    });
  }

  for (const server of externalServices) {
    if (server.disabled) continue;
    const norm = server.name.toLocaleLowerCase();
    if (seenMcpNames.has(norm)) continue;
    seenMcpNames.add(norm);
    const transportBadge = t(server.transport === "http" ? "独立 MCP · http" : "独立 MCP · stdio");
    items.push({
      id: `mcp:external:${server.name}`,
      kind: "mcp",
      group: "mcp",
      command: `mcp:${server.name}`,
      description: server.target || transportBadge,
      badge: transportBadge,
      keywords: `mcp ${server.name} ${server.transport} ${server.target}`,
      icon: "tool",
      tone: "info",
      mcpSource: { type: "external", server },
    });
  }

  return items;
}

export function filterSlashItems(items: readonly SlashPaletteItem[], rawQuery: string): SlashPaletteItem[] {
  const query = rawQuery.trim().toLocaleLowerCase();
  if (!query) return [...items];

  const scored: Array<{ item: SlashPaletteItem; rank: number; order: number }> = [];
  items.forEach((item, order) => {
    const cmdLower = item.command.toLocaleLowerCase();
    const haystack = `${cmdLower} ${item.description} ${item.badge ?? ""} ${item.argsHint ?? ""} ${item.keywords ?? ""}`.toLocaleLowerCase();
    if (!haystack.includes(query)) return;
    let rank = 3;
    if (cmdLower === query) rank = 0;
    else if (cmdLower.startsWith(query)) rank = 1;
    else if (cmdLower.includes(query)) rank = 2;
    scored.push({ item, rank, order });
  });

  const groupOrder: Record<SlashGroupId, number> = {
    builtin: 0,
    command: 1,
    skill: 2,
    mcp: 3,
  };
  scored.sort((a, b) =>
    groupOrder[a.item.group] - groupOrder[b.item.group] ||
    a.rank - b.rank ||
    a.order - b.order,
  );
  return scored.map(entry => entry.item);
}
