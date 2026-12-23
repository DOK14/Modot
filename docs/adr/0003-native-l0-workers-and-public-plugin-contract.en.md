---
status: accepted
---

# Task cores share native L0 and official examples use only the public plugin contract

[简体中文](0003-native-l0-workers-and-public-plugin-contract.md)

Task cores use the same native L0 runtime as the main agent. Each has its own history, state, task requirements, and authorization. The planner and scout are official reference plugins that rely exclusively on the public registration, delegation, context, and result interfaces also used by third-party plugins. They work without a dedicated role-driven pipeline or a copy of the agent loop. This keeps default L0 independent and exercises the extension contract through the official examples.

Delegations belong to a logical task. The end of a parent run does not by itself cancel every child task. The host's public contract defines lifetime, stopping, recovery, and result collection. The model decides how to adopt results. The runtime owns actual status, authorization, versioning, persistence, and delivery. Acceptance of the result is a separate step.

Workroom, memory, and task core contributions distinguish reusable behavior from host adapters. The compatibility plan has separate host stages. It starts with implementation and validation in Modot, then prioritizes DSH, followed by Codex. MCP compatibility or a similar manifest does not guarantee that the whole package is portable. Contributions stay within the existing plugin ecosystem and use its installation, registration, storage, and tool systems with a public capability contract.

See [the module guide](../modules.en.md#task-cores-and-delegation) for runtime boundaries, [ADR 0004](0004-task-cores-use-user-selected-models.en.md) for current terminology and specialist model selection, and the [examples and verification guide](../official-worker-examples.en.md).
