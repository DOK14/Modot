# 本机定时任务接口

本地后端在保存新计划时建立一条专属 L0 会话。到点触发、立即运行和补跑都在这条会话里开始一项新任务。每次启动都有独立的运行 ID 和模型消息。旧会话正文可回看，模型按当前任务和有效作用域组装本次上下文。窗口隐藏后，后端继续计算到期时间。服务停机后，恢复时把到期且未分派的计划时间记为错过。计划、运行历史和会话都保存在当前 Modot 数据目录。

## 请求与时间

使用现有工作间客户端和 `/api/v2/scheduled-tasks`。写请求沿用工作间的客户端版本、鉴权和请求回执。所有 `*At` 时间字段为 UTC Unix 秒，时区来自 `timing.timezone`。日历按该时区的当地时间计算，`weekday` 取 `0` 至 `6`，从周日开始。夏令时跳过的当地时间不产生定时触发，重复出现的当地时间只取第一次。单次时间须存在且在未来。[Python ZoneInfo](https://docs.python.org/3/library/zoneinfo.html#data-sources)

| 方法 | 路径（相对于 `/api/v2/scheduled-tasks`） | 作用 |
| --- | --- | --- |
| `GET` | `/` | 返回 `{plans}` |
| `POST` | `/` | 创建计划并登记专属会话，成功后返回 `conversationId`，HTTP `201` |
| `GET` | `/{planId}` | 读取计划及 `nextRunAt` |
| `POST` | `/{planId}` | 按完整表单和 `expectedRevision` 修改，并重新确认目标与授权 |
| `POST` | `/{planId}/enabled` | 传 `{enabled, expectedRevision}` 启用或暂停 |
| `POST` | `/{planId}/run-now` | 传 `{requestId, expectedRevision}`，按计划和请求 ID 去重 |
| `POST` | `/{planId}/catch-up` | 传 `{missedRunId, expectedRevision}`，补跑最近错过的时间 |
| `GET` | `/{planId}/runs?limit=20&cursor=…` | 按新到旧返回 `{runs, nextCursor}` |
| `GET` | `/{planId}/runs/{id}` | 返回指定历史记录及当次配置 |
| `POST` | `/{planId}/runs/{id}/stop` | 传 `{expectedRunId}`，请求停止该会话运行或结束已暂停的等待 |

## 创建与修改

创建请求示例

```json
{
  "title": "每日项目摘要",
  "instructions": "读取当前工作目录，整理当天进度。",
  "timing": {"frequency": "daily", "time": "09:00", "timezone": "Asia/Hong_Kong"},
  "target": {"projectId": null},
  "authority": {"mode": "ask", "expectedRevision": 1, "write": false, "execute": false},
  "confirm": true
}
```

- `frequency` 为 `once`、`daily` 或 `weekly`。单次提供 `date`（`YYYY-MM-DD`），每周提供 `weekday`。`time` 支持 `HH:MM` 和 `HH:MM:SS`。
- `target.projectId` 为 `null` 时，专属会话使用自己的固定工作目录。项目目标提供真实 `projectId`，可指定 `resourceId`，缺省时使用项目的 `folderResourceId`。要绑定现有工作树，再提供当前选中该工作树的 `checkoutConversationId`。计划保存时固定工作树身份。原会话切到其他工作树或返回原目录后，定时任务仍在已确认的工作树运行，原会话的选择保持不变。授权撤回、工作树失效、目录移动或同路径被替换时，运行历史会记录失败原因。计划的项目归属固定，可在计划设置里调整同项目的执行目录。
- `authority.expectedRevision` 来自 `GET /api/v2/permissions`。`mode` 为 `ask`、`auto` 或 `full`。`write`、`execute` 缺省为 `false`，申请的上限必须在保存时已有授权。分派按保存上限和实时有效权限的交集执行。运行期间，现有会话权限、审批以及代码资源撤权继续生效。
- 创建时 `enabled` 缺省为 `true`。计划暂停后 `nextRunAt` 为 `null`，已有运行可继续。重新启用从当前时刻计算。计划时间已用完的单次任务也返回 `null`。立即运行和补跑可以由用户在暂停时显式发起。

响应关键字段示例

```json
{
  "id": "9db565153f724d01ab53ea59ca4136be",
  "conversationId": "app-schedule-9db565153f724d01ab53ea59ca4136be",
  "revision": 1,
  "enabled": true,
  "nextRunAt": 1799734800,
  "timing": {"frequency": "daily", "time": "09:00:00", "timezone": "Asia/Hong_Kong"},
  "target": {"projectId": null},
  "authority": {"mode": "ask", "revision": 1, "write": false, "execute": false}
}
```

会话列表提供 `scheduledPlanId`，用于显示定时任务标签并打开对应计划设置。已有计划在首次新分派时才创建专属会话。其旧历史记录保持各自的会话和运行 ID。服务在创建中断后恢复同一个预留会话和保存回执。恢复尚未完成时，计划读取会返回 `bindingPending: true`。

## 分派与运行历史

首次立即运行或补跑返回 HTTP `202` 与稳定运行记录，重复提交相同请求或补跑同一条错过记录返回 HTTP `200` 与已有记录。HTTP `202` 也可能返回已记录的重叠跳过。读取 `state` 和 `dispatchState` 可区分接受请求、实际启动和最终结果。

```json
{"requestId": "0aeb17ba-46f8-4c01-8c07-11ca21acf620", "expectedRevision": 1}
```

历史记录关键字段

```json
{
  "id": "9d4c475db7e74a5bb55dcdb7c4f86114",
  "planId": "9db565153f724d01ab53ea59ca4136be",
  "planRevision": 1,
  "source": "manual",
  "scheduledAt": null,
  "missedRunId": null,
  "dispatchState": "accepted",
  "state": "waiting",
  "reasonCode": "approval_required",
  "conversationId": "app-schedule-9db565153f724d01ab53ea59ca4136be",
  "runId": "aa35357713a749ab9792ad5734da5417",
  "activeRunId": "aa35357713a749ab9792ad5734da5417"
}
```

- `source` 为 `scheduled`、`manual` 或 `catch_up`。定时以计划 ID 和 UTC 应执行时间为唯一键。补跑保留原 `scheduledAt` 与 `missedRunId`，使用本次确认的当前计划版本。立即运行的 `scheduledAt` 为 `null`。这两种操作都保留计划的下一次时间。
- `plan` 保存领取时的完整计划，`execution` 保存分派时核对的路径、项目和授权交集。`triggeredAt`、`startedAt`、`endedAt` 分别为领取、实测启动、已确认的结束时间。缺少事实时开始、结束及会话标识可以为空。
- `runId` 指向首次真实启动，`activeRunId` 随同一逻辑任务的会话续接更新。历史定位使用该记录的 `conversationId` 和 `runId`。运行或待回应时，关联入口优先定位到 `activeRunId`，可继续处理审批或答复。停止请求对照 `activeRunId`，计划的启停标记不会被写入。
- `state` 支持 `queued`、`dispatching`、`running`、`waiting`、`completed`、`failed`、`skipped`、`missed`、`stopped` 和 `unknown`。`completed` 记录 Agent 的正常结束。`dispatchState` 支持 `queued`、`sending`、`accepted`、`rejected`、`not_dispatched` 和 `unknown`。
- 后端重启后依据 `dispatchReceiptId` 和关联会话的原运行号核对。已经领取且无法确认分派或终态的条目显示 `unknown`。它和仍在途的运行都占据计划的执行位置，直到有可核对的结果。同一计划新的重叠触发形成独立 `skipped` 记录。
- 停机时到期或调度延迟超过 8 秒的计划时间记为 `missed`，需用户发起补跑。补跑指定最近一条的 `missedRunId`。服务继续按原时区计算后续触发。
- 历史游标绑定计划和页尾之前的位置，之后新增的记录不会挤进后续页。记录状态可随执行更新，`limit` 支持 `1` 至 `50`。

## 错误与失败原因

| HTTP | `code` | 含义 |
| --- | --- | --- |
| `400` | `invalid_schedule`、`invalid_schedule_time`、`invalid_timezone` | 频率、日期、当地时间或时区无法使用 |
| `400` | `invalid_schedule_target`、`invalid_schedule_authority` | 计划目标或权限上限字段无效 |
| `400` | `invalid_request_id`、`invalid_missed_run`、`invalid_cursor`、`invalid_limit` | 请求编号、补跑编号或分页参数无效 |
| `403` | `confirmation`、`schedule_authority_exceeded`、`schedule_access_revoked` | 缺少确认、权限超出上限或资源已撤权 |
| `404` | `schedule_not_found`、`schedule_run_not_found` | 对应计划或运行不存在 |
| `409` | `schedule_changed`、`permission_changed`、`missed_changed` | 计划、权限或最近错过记录已变化 |
| `409` | `schedule_checkout_changed`、`schedule_checkout_moved`、`schedule_project_unavailable` | 原检出目录、目录身份或项目归属无法核对 |
| `409` | `schedule_project_changed`、`schedule_conversation_unavailable`、`schedule_binding_pending` | 计划项目归属固定、专属会话暂不可用或绑定恢复中 |
| `409` | `schedule_run_changed`、`schedule_run_inactive` | 停止的目标运行已变化、已经结束或仍待核对 |
| `503` | `schedule_storage_unavailable` | 持久存储暂不可用，原记录保留 |

领取后发生的撤权、目标变化和运行失败写进运行记录的 `reasonCode` 与 `reason`。例如 `schedule_access_revoked` 表示执行前重新核对时已无读取授权，`schedule_dispatch_unknown` 表示原分派仍缺确认。用户可通过关联会话核对实际结果。
