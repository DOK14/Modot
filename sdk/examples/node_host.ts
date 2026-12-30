/** Run from the repository root. Build instructions are in sdk/README.md. */
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { HeadlessServer } from "../typescript";

async function main() {
  const dataDir = await mkdtemp(join(tmpdir(), "modot-sample-"));
  const python = process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");
  try {
    const host = await HeadlessServer.start({ dataDir, python });
    try {
      const client = host.client;
      const service = await client.registerMcp({
        id: "sample", command: python, transport: "stdio", allowWrite: false,
        args: ["-B", resolve("sdk/examples/local_mcp.py")],
      });
      const catalog = await client.request<{ tools: { spec: { name: string } }[] }>({
        method: "POST", path: "/api/v2/plugins/host:sample/tools", body: { server: service.server },
      });
      console.log("MCP tool", catalog.tools[0].spec.name);
      const { id } = await client.createConversation("Local example");
      await client.setHostContext(id, { selection: "Example selection" });
      for await (const event of client.events({ sessionId: id, lastEventId: 0 })) {
        console.log("SSE", event.type);
        break;
      }
      // No plan matches in the fresh directory. No model runs.
      const receipt = await client.triggerEvent({ event: "sample.changed", eventId: "sample-one" });
      console.log("Scheduled runs", receipt.dispatched.length);
    } finally {
      await host.shutdown();
    }
    console.log("Server exited", host.child.exitCode);
  } finally {
    await rm(dataDir, { recursive: true, force: true });
  }
}

main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
