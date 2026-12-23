// 呈现预设应用、已安装插件页面和设置入口，统一处理侧栏键盘导航与悬停提示。
// 主要引用方包括 `App.tsx`。

import { useEffect, useRef, useState, type FocusEvent, type KeyboardEvent, type PointerEvent } from 'react';
import { useUiLanguage } from "./UiLanguage";
import { PackageDisplayIcon } from './ApplicationIcon';
import type { InstalledApplication } from './pluginApplications';
import { builtinApplications, type BuiltinApplicationId } from './builtinApplications';
import { UiIcon } from './UiIcon';
import { ModotBrandMark } from './ModotBrandMark';
import './application-shell.css';

// Each application entry has an installed package and a page supplied by its host adapter.
export type PluginApplicationShortcut = Pick<InstalledApplication, 'id' | 'pageId' | 'name' | 'packageId' | 'icon' | 'imageDataUrl' | 'defaultImageDataUrl' | 'dataPageRevision'>
  & { pkg?: InstalledApplication['pkg']; available: boolean; reason?: string };

type RailTooltipState = { label: string; detail?: string; top: number; left: number };

// 按安装身份绘制页面入口，将不可用的入口转到应用管理。
function PluginShortcut({
  entry,
  selected,
  theme,
  onSelect,
  onManage,
  onHover,
  onLeave,
}: {
  entry: PluginApplicationShortcut;
  selected: boolean;
  theme: string;
  onSelect: (id: string) => void;
  onManage: () => void;
  onHover: (el: HTMLElement, label: string, detail?: string, immediate?: boolean) => void;
  onLeave: () => void;
}) {
  const detail = entry.available ? undefined : (entry.reason || '暂不可用，前往插件管理');
  return (
    <button
      type="button"
      data-plugin-application={entry.pageId}
      data-plugin-package={entry.packageId}
      aria-label={entry.name + (entry.available ? '' : ' · 暂不可用')}
      aria-current={selected ? 'page' : undefined}
      data-available={entry.available}
      onPointerEnter={e => onHover(e.currentTarget, entry.name, detail)}
      onPointerLeave={onLeave}
      onFocus={e => { if (e.currentTarget.matches(':focus-visible')) onHover(e.currentTarget, entry.name, detail, true); }}
      onBlur={onLeave}
      onClick={() => { onLeave(); entry.available ? onSelect(entry.id) : onManage(); }}
    >
      <PackageDisplayIcon
        packageId={entry.dataPageRevision === undefined ? entry.packageId : undefined}
        installation={entry.dataPageRevision === undefined ? entry.pkg : undefined}
        theme={theme}
        catalogReady={entry.available}
        kind={entry.icon}
        imageDataUrl={entry.imageDataUrl}
        defaultImageDataUrl={entry.defaultImageDataUrl}
        fallbackLabel={entry.name}
      />
    </button>
  );
}

// 从 `App.tsx` 接收当前应用及已核对的插件页，按页面实例身份定位快捷入口。
export function ApplicationNavigation({
  surface,
  settingsOpen,
  onSelect,
  onPreload,
  onSettings,
  onApplications,
  applications = [],
  theme = 'default',
  onSelectApplication,
  atlasBusy = false,
  atlasStatusMessage = '',
}: {
  surface: string;
  settingsOpen: boolean;
  theme?: string;
  onSelect: (id: BuiltinApplicationId) => void;
  onPreload?: (id: BuiltinApplicationId) => void;
  onSettings: () => void;
  onApplications: () => void;
  applications?: readonly PluginApplicationShortcut[];
  onSelectApplication?: (id: string) => void;
  atlasBusy?: boolean;
  atlasStatusMessage?: string;
}) {
  const { t } = useUiLanguage();
  const [tooltip, setTooltip] = useState<RailTooltipState | null>(null);
  const timer = useRef<number | undefined>(undefined);

  useEffect(() => () => window.clearTimeout(timer.current), []);

  function showTooltip(el: HTMLElement, label: string, detail?: string, immediate = false) {
    window.clearTimeout(timer.current);
    const compute = () => {
      if (!el.isConnected) return;
      const rect = el.getBoundingClientRect();
      setTooltip({ label, detail, top: rect.top + rect.height / 2, left: rect.right + 10 });
    };
    if (immediate) compute();
    else timer.current = window.setTimeout(compute, 260);
  }

  function hideTooltip() {
    window.clearTimeout(timer.current);
    setTooltip(null);
  }

  function hoverHandlers(label: string, detail?: string, onEnterExtra?: () => void) {
    return {
      onPointerEnter: (e: PointerEvent<HTMLButtonElement>) => {
        onEnterExtra?.();
        showTooltip(e.currentTarget, label, detail);
      },
      onPointerLeave: hideTooltip,
      onFocus: (e: FocusEvent<HTMLButtonElement>) => {
        onEnterExtra?.();
        if (e.currentTarget.matches(':focus-visible')) showTooltip(e.currentTarget, label, detail, true);
      },
      onBlur: hideTooltip,
    };
  }

  // 把方向键和首尾键映射到可见导航项的焦点，激活仍由按钮本身处理。
  function navigate(event: KeyboardEvent<HTMLElement>) {
    if (event.nativeEvent.isComposing || event.keyCode === 229 || !['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button')).filter(button => !button.disabled && button.getClientRects().length);
    const current = buttons.indexOf((event.target as HTMLElement).closest('button')!);
    if (current < 0) return;
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : (current + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length;
    event.preventDefault();
    const target = buttons[next];
    target.focus({ preventScroll: true });
    const list = target.closest<HTMLElement>('.application-shortcuts');
    if (list) {
      const box = list.getBoundingClientRect(), item = target.getBoundingClientRect();
      if (item.top < box.top) list.scrollTop -= box.top - item.top;
      else if (item.bottom > box.bottom) list.scrollTop += item.bottom - box.bottom;
    }
  }

  return (
    <nav className="surface-navigation application-navigation" aria-label={t("应用视图")} onKeyDown={navigate}>
      <button
        type="button"
        className="application-rail-brand"
        aria-label={t("返回对话")}
        {...hoverHandlers("Modot", t("返回对话"))}
        onClick={() => { hideTooltip(); onSelect('agent'); }}
      >
        <ModotBrandMark />
      </button>

      <div className="builtin-application-navigation" role="group" aria-label={t("Modot 预设应用")}>
        {builtinApplications.map(entry => {
          const label = t(entry.name);
          const isAtlasBusy = entry.id === 'atlas' && atlasBusy;
          const busyDetail = isAtlasBusy ? (atlasStatusMessage || t("图谱副核心正在解读代码")) : undefined;
          return (
            <button
              type="button"
              key={entry.id}
              data-builtin-app={entry.id}
              data-busy={isAtlasBusy || undefined}
              aria-label={label}
              aria-current={!settingsOpen && surface === entry.id ? 'page' : undefined}
              {...hoverHandlers(label, busyDetail, () => onPreload?.(entry.id))}
              onClick={() => { hideTooltip(); onSelect(entry.id); }}
            >
              {isAtlasBusy && <span className="rail-atlas-orbit" aria-hidden="true" />}
              <UiIcon name={entry.icon === 'conversation' ? 'compose' : entry.icon === 'workroom' ? 'code' : entry.icon} size="xl" />
              {isAtlasBusy && <span className="rail-activity-dot" aria-hidden="true" />}
            </button>
          );
        })}
      </div>

      <div role="separator" aria-label={t("预设应用与插件应用分区")} className="application-navigation-divider" />

      <div className="application-shortcuts" role="group" aria-label={t("插件应用")} onScroll={hideTooltip}>
        {applications.map(entry => (
          <PluginShortcut
            key={entry.id}
            entry={entry}
            theme={theme}
            selected={!settingsOpen && surface === 'plugin:' + entry.id}
            onSelect={onSelectApplication || onApplications}
            onManage={onApplications}
            onHover={showTooltip}
            onLeave={hideTooltip}
          />
        ))}
        <button
          type="button"
          className="browse-plugin-applications"
          aria-label={t("查看插件应用")}
          {...hoverHandlers(t("查看插件应用"), applications.length ? t("查看应用与宿主") : undefined)}
          onClick={() => { hideTooltip(); onApplications(); }}
        >
          <UiIcon name="plus" size="lg" />
        </button>
      </div>

      <div className="application-navigation-bottom">
        <button
          type="button"
          className="application-settings-trigger"
          aria-label={t("设置")}
          aria-current={settingsOpen ? 'page' : undefined}
          disabled={settingsOpen}
          {...hoverHandlers(t("设置"))}
          onClick={() => { hideTooltip(); onSettings(); }}
        >
          <UiIcon name="gear" size="xl" />
        </button>
      </div>

      {tooltip && (
        <span
          role="tooltip"
          className="rail-tooltip"
          style={{ top: tooltip.top, left: tooltip.left }}
        >
          <strong>{tooltip.label}</strong>
          {tooltip.detail && <small>{tooltip.detail}</small>}
        </span>
      )}
    </nav>
  );
}
