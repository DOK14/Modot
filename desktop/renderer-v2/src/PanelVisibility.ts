import { createContext, useContext } from "react";
import { useQuery, type UseQueryOptions } from "@tanstack/react-query";

// 诊断页、历史弹窗和聊天会保留组件及表单。只暂停展示用的查询，任务和审批仍由会话监听。
export const PanelVisible = createContext(true);

export function usePanelQuery<T>(options: UseQueryOptions<T>) {
  const visible = useContext(PanelVisible);
  return useQuery({ ...options, enabled: visible && (options.enabled ?? true) });
}
