# API reference and minimal examples

[简体中文](protocols.md)

The desktop renderer calls a local HTTP backend through a restricted preload and IPC bridge. The public release uses port 18791 by default. The source preview uses port 18798. The host keeps a connection token for each data directory, and the server checks access permissions and resource scope. The source includes the project's JSON Schema and type generator. [Desktop bridge](../desktop/bridge-v2.cjs) · [Server entry point](../bin/server.py) · [Workroom protocol](../harness/workbench-v2.schema.json)

| Interface | Request and result | Runnable or machine-readable reference |
| --- | --- | --- |
| Host connection | GET `/api/health` checks connectivity. GET `/api/v2/bootstrap` returns Workbench state. The desktop bridge sends the local token with protected requests. | [workbench.py](../loop/workbench.py) · [TypeScript generator](../tools/generate_workbench_protocol.py) |
| Conversations | POST `/api/v2/conversations/threads` creates a conversation. Use its ID to query it or send a message. Runs, tool actions, and user-visible messages are stored separately. | [Conversation API tests](../tools/test_conversations.py) · [Projection and evidence](../loop/evidence.py) |
| Workroom and conversations | GET `/api/v2/workroom?conversationId={id}` returns the code roots and scope revision available to the current conversation. POST `/api/v2/workroom/open` takes the conversation ID, resource ID, and scope revision and opens the selected checkout. | [Checkout binding](../loop/project_workroom.py) · [Workroom schema](../harness/workbench-v2.schema.json) |
| Attachments | POST the filename and Base64 content to `/api/v2/conversations/threads/{id}/attachments` to obtain an attachment ID. Use the reference to read a spreadsheet sheet or row range, an image, or video frames at selected times. Access must be checked again after removal. | [Attachment protocol tests](../tools/test_attachments.py) · [Sheet and row locators](../tools/test_documents.py) · [Frame locators](../tools/test_video_attachments.py) |
| Plugins and tools | `plugin.json` declares contributions, and the MCP manifest declares services. Installation, enablement, and individual executions each have their own state. The actual tool output retains its action ID. | [Read-only MCP example](../examples/plugin-catalog/studio-v1/mcp.json) · [Service implementation](../examples/plugin-catalog/studio-v1/notes.py) · [First tool guide](develop-a-tool.en.md) |
| Standalone pages | Versioned data describes each page. The package identity and page key together distinguish pages with the same name. | [Page schema](../docs/contracts/plugin-data-page-v1.schema.json) · [Example page](../examples/plugin-catalog/studio-v1/data-pages/overview.json) |
| Worker plugins | A worker declares `modot.worker/1-draft`, its required capabilities, and the shape of its inputs and outputs. The host manages delegation and cleanup. | [Worker plugin contract](worker-plugin-contract.en.md) · [Schema](schemas/worker-plugin-v1.schema.json) · [Planner example](../examples/worker-planner/plugin.json) |
| Memory providers and conversation context | GET `/api/v2/plugins/memory` returns installed providers and the active selection. POST `providerId`, `expectedRevision`, and the confirmation field to change the selection. The conversation's `/memory` endpoint reads the memories selected for that conversation's scope. | [Memory adapter](../loop/memory_providers.py) · [Conversation notes](../examples/memory-notes/plugin.json) · [Switching and revocation tests](../tools/test_memory_providers.py) |
| Scheduling and editor hosts | Schedules and apps use their respective registration interfaces. A formatting preview is tied to the draft revision. | [Scheduling routes](../loop/scheduled_tasks.py) · [Formatting slot tests](../tools/test_app_formatting_slot.py) |

A minimal attachment payload is `{"name":"sample.csv","data":"YSxiCjEsMgo="}`. It contains a two-column CSV. After importing it, use the returned attachment ID and the locator `sheet-1-row-2` to read the data row. Action completion, file access, and inclusion of an image in the current model request can each be verified independently.

From the repository root, run the following commands with the Python environment set up in the development guide. They check that the generated Workroom protocol matches the source and exercise the attachment entry point. [Development guide](frontend-preview.md)

```powershell
python tools/generate_workbench_protocol.py --check
python -m unittest tools.test_documents tools.test_image_event_cards tools.test_attachments
```
