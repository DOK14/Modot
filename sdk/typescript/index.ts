/** Node 18+ entry point. Browsers import ./transport directly. */
import { spawn, type ChildProcess } from "node:child_process";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { HttpTransport, ModotError, type StreamOptions, type WorkbenchRequest } from "./transport";
import type {
  ApprovalDecision, Conversation, EventReceipt, EventTrigger, HostContext, HostMcpRegistration,
  HostMcpService, HostShutdown,
} from "./contracts";

export * from "./contracts";
export * from "./transport";

const threads = "/api/v2/conversations/threads";
const slot = (id: string) => threads + "/" + encodeURIComponent(id) + "/host-context";

export class ModotClient {
  constructor(readonly transport: HttpTransport) {}

  async request<T>(request: WorkbenchRequest): Promise<T> {
    const { status, body } = await this.transport.request(request);
    if (status < 200 || status >= 300 || body.ok === false) throw new ModotError(status, body);
    return body;
  }

  async registerMcp(body: HostMcpRegistration) {
    return (await this.request<{ server: HostMcpService }>({
      method: "POST", path: "/api/v2/host/mcp-servers", body,
    })).server;
  }

  createConversation(title: string, options: Record<string, unknown> = {}) {
    return this.request<Conversation>({ method: "POST", path: threads, body: { ...options, title } });
  }

  setHostContext(id: string, context: Record<string, unknown>, options: { merge?: boolean; entries?: unknown[] } = {}) {
    return this.request<HostContext>({ method: "PUT", path: slot(id), body: { ...options, context } });
  }

  getHostContext(id: string) {
    return this.request<HostContext>({ path: slot(id) });
  }

  clearHostContext(id: string) {
    return this.request<HostContext>({ method: "DELETE", path: slot(id) });
  }

  triggerEvent(body: EventTrigger) {
    return this.request<EventReceipt>({ method: "POST", path: "/api/v2/events/trigger", body });
  }

  decideApproval(requestId: string, body: ApprovalDecision) {
    const path = "/api/v2/permissions/requests/" + encodeURIComponent(requestId) + "/decide";
    return this.request<{ ok: boolean }>({ method: "POST", path, body });
  }

  events(options?: StreamOptions) {
    return this.transport.events(options);
  }

  shutdown() {
    return this.request<HostShutdown>({
      method: "POST", path: "/api/v2/lifecycle", body: { action: "shutdown", confirm: true },
    });
  }
}

type LaunchOptions = { dataDir: string; server?: string; python?: string; timeoutMs?: number };
const running = (child: ChildProcess) => child.pid && child.exitCode === null && child.signalCode === null;

async function cleanup(child: ChildProcess | undefined, runtime: string) {
  if (child && running(child)) {
    const exited = new Promise(resolve => child.once("exit", resolve));
    child.kill("SIGKILL");
    await exited;
  }
  await rm(runtime, { recursive: true, force: true });
}

export class HeadlessServer {
  private constructor(
    readonly child: ChildProcess, readonly client: ModotClient, readonly instanceId: string,
    readonly readyPath: string, private readonly timeoutMs: number,
  ) {}

  static async start({ dataDir, server = "bin/server.py", python = process.env.PYTHON || "python",
                       timeoutMs = 30000 }: LaunchOptions) {
    const runtime = await mkdtemp(join(tmpdir(), "modot-sdk-"));
    const readyPath = join(runtime, "ready.json");
    let child: ChildProcess | undefined;
    try {
      const env: NodeJS.ProcessEnv = { ...process.env, PYTHONUTF8: "1" };
      delete env.HARNESS_TOKEN;
      child = spawn(python, [
        "-B", resolve(server), "--headless", "--port", "0", "--ready-file", readyPath,
        "--data-dir", resolve(dataDir), "--parent-pid", String(process.pid),
      ], { cwd: dirname(dirname(resolve(server))), env, stdio: ["ignore", "ignore", "inherit"], windowsHide: true });
      let failure: Error | undefined;
      child.once("error", e => { failure = e; });
      const deadline = Date.now() + timeoutMs;
      let ready;
      for (;;) {
        if (failure) throw failure;
        if (child.exitCode !== null || child.signalCode !== null) throw new Error("Server exited before readiness");
        if (Date.now() >= deadline) throw new Error("Timed out waiting for headless server");
        try {
          ready = JSON.parse(await readFile(readyPath, "utf8"));
          break;
        } catch (e) {
          if ((e as NodeJS.ErrnoException).code !== "ENOENT") throw e;
          await sleep(40);
        }
      }
      if (ready.pid !== child.pid || ready.protocol !== "v2" || ready.host !== "127.0.0.1") {
        throw new Error("Unexpected readiness metadata");
      }
      const token = (await readFile(ready.tokenPath, "utf8")).trim();
      const client = new ModotClient(new HttpTransport("http://127.0.0.1:" + ready.port, token));
      return new HeadlessServer(child, client, ready.instanceId, readyPath, timeoutMs);
    } catch (e) {
      await cleanup(child, runtime);
      throw e;
    }
  }

  async shutdown() {
    try {
      if (!running(this.child)) return;
      const result = await this.client.shutdown();
      if (!result.serverShuttingDown) throw new Error("Server did not accept shutdown");
      const deadline = Date.now() + this.timeoutMs;
      while (running(this.child)) {
        if (Date.now() >= deadline) throw new Error("Timed out waiting for server exit");
        await sleep(40);
      }
      if (this.child.exitCode !== 0) throw new Error("Headless server exited abnormally");
      return result;
    } finally {
      await cleanup(this.child, dirname(this.readyPath));
    }
  }
}
