# Scout

[简体中文](README.md)

Give the Scout a question that could change the next decision and can be answered independently. For example, while the parent agent changes an export interface, the Scout can check whether the old CLI passes the format explicitly. Use `question` for the question to answer, `scope` for the callers or files to investigate, and `tried` for known findings and their sources. Each observation should state its source and the revision it applies to. The parent agent decides how to use it.

In the example, the CLI evidence is enough to support keeping the old calling convention. If the Scout has more independent research to do, it can use `submit_worker_result` to submit that evidence with its revision first, then make another submission with a new `submission_key` when it finds something new. Reuse the original key when retrying the same result. Ordinary progress stays in the child conversation. Once the parent receives a result ID, it decides whether to read the result.

On the Modot Plugins page, choose this directory, review the preview, and install the package. In the package details, enable child agent contributions. On the next turn, call `inspect_worker_plugins` from the `plugins` tool group and use the returned `worker` identifier. You can install and run the Scout independently.

The [example](example.json) contains a valid pair of `input` and `output` values. The [manifest](plugin.json) defines the method and structure for a read-only investigation. The parent passes `kind: "report"`, the question and scope, the approaches already tried, and the explicitly selected resources. The child instance gets its derived resource IDs from its own run context. When reading real code, replace the example's `example-v1` with the `revision` of the file you read. If answering the question requires running a probe and the delegation grants only read access, return empty `findings` and list what still needs verification in `unknowns`.

To build your own version, copy the directory and change the package name, contribution name, schemas, and method. Make sure the result distinguishes observations from inferences. Test the read-only boundary in a temporary project with uncommitted changes. Modify a source file and confirm that the parent can still tell which earlier revision the result refers to.

The guides describe how workers register, fail, resume, and are cleaned up. [Development and verification guide](../../docs/official-worker-examples.en.md)
