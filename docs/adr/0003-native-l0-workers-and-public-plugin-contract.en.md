---
status: accepted
---

# Task cores share native L0 and official examples use only the public plugin contract

[简体中文](0003-native-l0-workers-and-public-plugin-contract.md)

Task cores use the same native L0 runtime as the main agent. Each has its own history, state, task requirements, and authorization. The planner and scout are official reference plugins that rely exclusively on the public registration, delegation, context, and result interfaces also used by third-party plugins. They work without a dedicated role-driven pipeline or a copy of the agent loop. This keeps default L0 independent and exercises the extension contract through the official examples.

Delegations belong to a logical task. The end of a parent run does not by itself cancel every child task. The host's public contract defines lifetime, stopping, recovery, and result collection. The model decides how to adopt results. The runtime owns actual status, authorization, versioning, persistence, and delivery. Acceptance of the result is a separate step.

Workroom, memory, and task core contributions distinguish reusable behavior from host adapters. The compatibility plan has separate host stages. It starts with implementation and validation in Modot, then prioritizes DSH, followed by Codex. MCP compatibility or a similar manifest does not guarantee that the whole package is portable. Contributions stay within the existing plugin ecosystem and use its installation, registration, storage, and tool systems with a public capability contract.

This decision refines the default L0, authorization and data ownership agreements in [ADR 0002](0002-default-l0-and-extension-contracts.md). It records the design direction. See the [task core architecture](../worker-plugin-architecture.md) and the [implementation specification](../../.scratch/worker-plugin-foundation/spec.md).

For current terminology and specialist model selection, see [ADR 0004](0004-task-cores-use-user-selected-models.en.md). The [examples and verification guide](../official-worker-examples.en.md) covers the current runtime.
