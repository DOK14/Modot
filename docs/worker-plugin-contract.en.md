# Public worker plugin contract `modot.worker/1-draft`

[简体中文](worker-plugin-contract.md)

The current implementation uses `modot.worker/1-draft`. Third-party packages, [official examples, and the Vision Core preset](official-worker-examples.en.md) use the same native L0 runtime and public draft contract. A stable version of the contract still requires lifecycle verification. For the architecture, see [Task cores and delegation](modules.en.md#task-cores-and-delegation) and the [private repository design notes](worker-plugin-architecture.md). For the machine-readable declaration, see the [schema](schemas/worker-plugin-v1.schema.json).

## 1. Package declaration and registration

Add a `workers` array to the existing `plugin.json`, with up to eight entries per package. The host uses its existing preview, fingerprint verification, retained package copies, installation and uninstallation, authorization snapshots, and scoped tool registration. It does not scan or execute Python or JavaScript in the package. The `method` field supplies instructions for the delegated task.

```json
{
  "name": "example-research",
  "version": "0.1.0",
  "workers": [{
    "name": "investigate",
    "protocol": "modot.worker/1-draft",
    "description": "Investigate an authorized question and report the evidence and any open points.",
    "method": "Stay within the question and scope provided by the parent. Cite actual sources for your conclusions and explain where evidence is missing.",
    "requires": ["native-l0", "independent-history", "structured-result"],
    "optional": ["messages"],
    "inputSchema": {
      "type": "object", "properties": {"question": {"type": "string"}},
      "required": ["question"], "additionalProperties": false
    },
    "outputSchema": {
      "type": "object", "properties": {"finding": {"type": "string"}},
      "required": ["finding"], "additionalProperties": false
    }
  }]
}
```

Installed packages start with `workersEnabled=false`. The plugin details page offers **Enable child agent contributions** or **Enable task core contributions**, depending on the declaration. You can also enable the built-in Vision Core in model settings. The existing host API accepts `POST /api/v2/plugins/{id}` with `expectedRevision`, `workersEnabled`, and `confirm:true` when enabling contributions. An enablement takes effect in the next turn's authorization snapshot. Disabling, uninstalling, or changing the authorization revision blocks subsequent calls immediately. Package files stay immutable. An upgrade installs a version with a different fingerprint.

Preview and installation check `requires` and the protocol version. Discovery puts unsupported optional features in `unavailableOptional`. The host supports `native-l0`, `independent-history`, `messages`, `resume`, `cancel`, `structured-result`, `read-code`, `isolated-write`, `isolated-check`, `cross-parent-run`, and `automatic-wakeup`. Each execution must also meet its resource, parent authorization, lifecycle, and isolation requirements.

The input schema must have an object at the root. Input and output schemas support `type`, `properties`, `required`, `additionalProperties` (boolean only), `items`, `enum`, `description`, and applicable lower and upper bounds for lengths, counts, and values. Extra object properties are disallowed by default. The host rejects unknown keywords, external references, and schemas more than eight levels deep.

## 2. Model selection and identity

A contribution without `modelRole` runs as a child agent using the parent core's main model configuration. A contribution that declares `modelRole: "vision"` runs as a task core using the Vision Core connection selected in model settings. The host checks the provider and model ID, or the endpoint and model ID for compatible endpoints. Dispatch binds the current endpoint and model. Later requests recheck the binding and authorization. The host returns an error when the model is unset, matches the parent core's model, or the connection has changed.

Tool registration follows the current request scope. When approved worker contributions are available, the parent L0 receives discovery, delegation, and management tools directly. Other plugin tools are available on demand through the `plugins` tool group. Discovery returns package identity, capabilities, and input and output schemas. Only the delegated instance receives the full `method` text. The package's `plugin.json` and the install preview API retain the complete declaration.

| Tool | Parameters | What it does |
| --- | --- | --- |
| `inspect_worker_plugins` | None | Returns contributions authorized this turn, the exact worker key, protocol, input and output schemas, and capability differences. `core_type` is `sub_agent` or `task_core`. For a task core, it also reports availability and the current model. |
| `delegate_plugin_worker` | `worker`, `request_key`, `input`, `resource_ids`, `kind`. Optional `expected_revision`, `model_calls`. | Accepts `report` or `code` as `kind`. Saves the delegation immediately and returns the delegation and asynchronous operation IDs. `code` requires existing write permission and the current project revision, and uses the child task's isolated copy. |
| `manage_plugin_worker` | `delegation_id`, `action`, and the additional fields listed below. | Queries status, sends messages, resumes, cancels, reads results, and records dispositions. A query can explicitly wait. |
| `submit_worker_result` | `submission_key`, `data`. | Available only to the delegated plugin instance. Validates `data` against the contribution's `outputSchema`. Saving a result neither ends the run nor marks the parent task complete. |

The host exposes `worker-discover`, `worker-delegate`, and `worker-manage` through its existing `/api/agent-tools` endpoint. It issues a capability token for each run and uses existing action IDs and request receipts. Plugin developers use the package declaration and tools above. The existing authenticated interface is the only entry point for these operations.

| Identifier | Origin and purpose |
| --- | --- |
| `worker` | The `plugin_id/name` returned by discovery. The package's display name is not a route. |
| `delegation_id` | The 32-character ID of the existing child task record. It stays the same throughout the delegation. |
| `operation_id` | A `wop-…` ID. Each explicit resume creates a new one. Asynchronous queries use `delegation_id`. |
| `child_session_id` / `child_run_id` | The independent history container and one actual execution. A resume keeps the session and starts a new run. |
| `logical_task_id` / `demand_revision` | The parent's logical task and its requirements revision at delegation time. Results retain the revision they apply to. |
| `result_id` | A `wres-…` ID for an immutable result version. Result requests require this ID. |
| `actionId` | The existing tool pipeline produces this ID as evidence of the tool action. |

The same `request_key` with an identical specification within one parent run returns the original delegation, without allocating budget, creating a session, or dispatching again. A changed specification returns `request_changed`. Delegations have separate histories. Display names are for display only.

## 3. Messages, resume, and cancellation

| `action` | Additional fields | Behavior |
| --- | --- | --- |
| `query` | Optional `wait_ms` (0–30000, default 0). | Returns actual status, current operation, child run, result summary, and message count. Waiting ends when a result is saved, the run reaches a terminal state, the parent run stops, or the wait expires. |
| `message` | `request_key`, `text`. | Adds material to an active delegation. It enters child history the next time the runtime assembles a model request. An in-flight request remains as sent. |
| `resume` | `request_key`, `text`. | Explicitly resumes the same child session and isolated directory after verifying the prior process exited and history is available. History, usage, and results are preserved. |
| `cancel` | None. | Requests a stop idempotently. `stopping` and `unknown` are distinct from a confirmed exit. The existing budget reservation is released after exit is confirmed. |
| `result` | `result_id`. | Reads the original structured result and leaves its disposition alone. |
| `receipt` | `request_key`, `result_id`, `disposition`. | Records the parent's `accepted`, `partial`, `rejected`, or `deferred` decision. Merging, acceptance checks, and scheduling take separate operations. |

An operation rejects fields that do not belong to it. For `message`, `resume`, and `receipt`, `request_key` is deduplicated across the delegation. Reusing a key with different content is rejected. A late resume cannot restart a cancelled delegation. Resume also fails if the first launch left no verifiable history or a process is still active or unidentified. Create another delegation when you need a new task.

Use **Delegation lifetime** in the chat's run preferences to decide what happens after the parent run ends. The host freezes the choice for the delegation and returns the effective setting in `lifetime`.

| `workerContinuation` | After the parent run is saved successfully | Late results |
| --- | --- | --- |
| `parent-run` (default) | Ends active delegations. | Previously submitted records remain available for review. |
| `manual` | The local backend keeps the existing child process running. | Delivered when the same logical task is resumed manually. |
| `wake` | Same process lifetime as `manual`. | Automatically resumes the parent task once when the conditions are met. |

Cross-run capabilities are named `cross-parent-run` and `automatic-wakeup`. A delegation is rejected when a required capability falls outside the current authorization. Reusing the same delegation key and specification within a logical task returns the original delegation. When requirements change, the result shows both its original requirements revision and the current one. Results from isolated writes record the candidate revision. Reports from the live directory are marked `live-read` and retain a caller-supplied revision when available. The executing agent decides whether to recheck. A new task uses a new task ID.

Automatic wakeup requires a successfully exited parent, the same task and requirements revision, still-valid original permissions and run settings, and an undelivered result. Queued user input has priority. Each original parent run can be resumed automatically at most once. Delegations started by the resumed run use manual result collection. Runs with call or turn limits also use manual collection so a new run cannot reset those limits. Stopping or archiving the chat ends active delegations and prevents them from waking it.

## 4. Result storage, delivery, and adoption

The host atomically saves the result to the existing child task record before returning the tool receipt. An operation that repeats the same `submission_key` with identical data returns the original `result_id`. Changed content is rejected. Different operations produce new results and preserve older versions.

Storage, inclusion in a request, and the parent's disposition each have their own record.

1. `results[].data`, the source action and run, the hash, and the requirements revision record that the result was saved.
2. `delivery.readActionId` records the parent's read request. Model delivery has separate evidence.
3. `delivery.notifiedIn` records that the parent request contained a notification identifying the result. `delivery.includedIn` records that the full structured result entered the parent request in a real tool receipt. Truncating or storing an oversized receipt separately leaves the full-delivery field unset. These fields record request contents. Network success, model comprehension, and adoption are separate.
4. `disposition` records an explicit adoption decision from the parent and its source action. It is `null` until recorded.

A child run can finish without submitting a result. When that happens, a query returns `result_status=not_submitted`; free-form text does not substitute for a schema-validated result. If the process crashes after storage and before request assembly, recovery can present unconfirmed notifications again. Once the request has been recorded, provider and history handling deal with network errors through the existing path, without replaying model calls or other side effects.

For verbatim writes, the parent core can assemble an ordered sequence in `parts` on `write_project_file`. Each element supplies parent-authored `text` or a `delegation_id` and `result_id` for the read result's `data.transcription`. After reviewing a portion, the parent can use the zero-based, end-exclusive character range `start` through `end` to choose corresponding passages from different versions. Each write must reference at least one result. Supply either `parts` or the whole-file `text`.

Reading the current verbatim candidate also returns `writeParts`, which the parent typically passes to the write tool after accepting it. When a `receipt` has recorded adoption and exactly one candidate is available, the parent can omit the body and the host uses that revision directly. Submitting the previously read text as-is also preserves its provenance and keeps the final newline as supplied. When creating a verbatim file, if plain body text differs from a current, previously read single-line candidate by only a few characters, the write returns the differing positions and asks the caller to choose source fragments. The parent can record `rejected` if the candidate does not apply.

After a review yields new evidence, the parent can use the original candidate's opening and closing ranges and substitute only the middle range from the new result. The candidate's `partial` and uncertainty annotations help identify what needs review. The parent chooses which text to adopt.

A reference must match the current parent task and requirements revision. The host checks current read permission for the source and write permission for the target and writes against the current file revision. A rejected result requires a new adoption decision before reuse. The body is encoded as UTF-8 in fragment order, with line breaks supplied explicitly by the fragments. After the write, the host checks the file bytes. The receipt's `resultSources` links the file revision to the result revisions and character ranges used.

Each delegation can retain up to 64 supplementary messages, 32 structured results, and 128 write deduplication records, all subject to the existing 512 KiB child task record capacity. Input is limited to 8 KiB and a single result to 32 KiB. If storage is full, the host returns an error and keeps existing evidence. Model call counts have a separate budget. Use the existing evidence or artifact tools for large bodies and reference them in the structured result.

## 5. Context, permissions, and recovery

Child instances use the same `NativeEntry`, `ExecutorCore`, tool discovery, compaction, and storage, and retain the 131072 configuration. When configured for unlimited calls, the delegated instance uses the existing budget representation. Resuming preserves the calls already used. Each delegated instance has its own history and starts with only the explicitly selected inputs and resources. `PromptFragments` registers the method as plugin material. The input identifies its source as the parent's breakdown of the task. Supplemental material is attributed to the action that supplied it and does not grant user permissions.

Ordinary `report` work uses read-only resources. `code` work uses the existing isolated copy and current-revision protection. Actions that require `isolated-write` or `isolated-check` are rejected if the contribution did not declare the capability. The shared runtime checks all resource access, writes, and execution. Publishing a result leaves the main checkout intact. Integration uses the existing `prepare/apply_subtask_integration` operations with the same conflict and local-change protection. Child instances cannot delegate recursively, install or manage plugins, or inherit the parent's plugin connections.

Each call rechecks authorization and whether the contribution is enabled. Background workers also request a stop when access is revoked. Existing results and history are retained. Reading checks the owning logical task and current permission to read the resource. A handle retained after disabling a contribution cannot be used to write or publish.

Recovery after a forced exit checks `runtime.json`, `session.json`, and the delegation record. It restores a confirmed terminal state and shows `unknown` when the terminal state is unavailable. Previously submitted results remain readable by their original `result_id`. An automatic resume first records a claim under the parent's launch lock. A forced exit between claiming and launching leaves the task available for manual resume. Explicitly resuming a child run requires the original authorization, the same requirements revision, a confirmed prior process exit, and verifiable history.

## 6. Errors and developer verification

| Category | Representative codes | How to respond |
| --- | --- | --- |
| Declaration and data | `worker_protocol`, `worker_schema`, `worker_manifest`, `worker_data`, `worker_arguments` | Check the declaration and parameters. Keep permissions unchanged. |
| Capability and authorization | `worker_capability`, `plugin_denied`, `worker_revoked`, `resource_denied`, `resource_revoked` | Recheck current authorization. Previously issued handles cannot bypass it. |
| Deduplication and state | `request_changed`, `worker_active`, `worker_inactive`, `worker_cancelled`, `worker_unknown` | Query the original ID before deciding whether to retry. |
| Identity and lifetime | `worker_owner`, `worker_result`, `worker_lifetime`, `parent_owner_lost` | Check ownership, the ID type, and the supported operation. |
| Capacity and budget | `worker_capacity`, `task_record_large`, `insufficient_budget` | Preserve the evidence and use a supported explicit operation. |

The declaration above is a minimal data-only package for testing. The [contract tests](../tools/test_worker_plugins.py) and [Electron acceptance tests](../tools/accept_worker_contract.cjs) exercise the same public installation, registration and delegation interfaces. Implementation coverage for the contract and cross-run behavior is recorded in the [P1 report](../.scratch/worker-plugin-foundation/report-p1.md) and [P3 report](../.scratch/worker-plugin-foundation/report-p3.md). For package examples, see the [Planner](../examples/worker-planner/README.en.md) and [Scout](../examples/worker-scout/README.en.md).
