# Planner

[简体中文](README.md)

When the parent agent needs to compare two approaches or identify dependencies for its next step, it can give the Planner the facts it already has. It can do this at the start of a task or while the task is underway. Each call has its own native L0 history.

On the Modot Plugins page, choose this directory, review the preview, and install the package. In the package details, enable child agent contributions. On the next turn, call `inspect_worker_plugins` from the `plugins` tool group and use the returned `worker` identifier. You can install and enable the Planner independently of the Scout.

The [example](example.json) contains a valid pair of `input` and `output` values. The [manifest](plugin.json) defines the full method and field constraints. The parent delegates with `kind: "report"`. Use `resource_ids: []` when the known facts are enough, or pass only the resources needed to read the relevant files. The Planner returns options, the reasoning behind them, and unresolved questions through `submit_worker_result`. If information is missing, it may return empty `options` and list the gaps. The parent agent manages the main task queue, decides whether to adopt the result, and handles acceptance.

To build your own version, copy this directory and replace the package and contribution names. Adapt the method and both schemas to the task, then update the example. Preview and install the package with its new fingerprint. Use a fixed task to confirm that you can retrieve the result, then disable the contribution and check that it disappears from the catalog.

See the delegation examples for resuming, canceling, recording a disposition, and handling errors. [Development and verification guide](../../docs/official-worker-examples.en.md)
