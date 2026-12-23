const assert = require("node:assert/strict");
const Module = require("node:module");
const path = require("node:path");

const source = path.resolve(__dirname, "../desktop/renderer-v2/src");
const fromRenderer = Module.createRequire(path.join(source, "main.tsx"));
const { buildSync } = fromRenderer("esbuild");
const React = fromRenderer("react");
const { renderToStaticMarkup } = fromRenderer("react-dom/server");
const { QueryClient, QueryClientProvider } = fromRenderer("@tanstack/react-query");

const filename = path.join(source, "BackgroundTasksDock.tsx");
const { outputFiles } = buildSync({
  entryPoints: [filename],
  bundle: true,
  platform: "node",
  format: "cjs",
  write: false,
  jsx: "automatic",
  loader: { ".css": "empty" },
  external: ["react", "react/jsx-runtime", "@tanstack/react-query", "./UiLanguage", "./client"],
});
const component = new Module(filename, module);
component.require = name => name === "./UiLanguage"
  ? { useUiLanguage: () => ({ t: (label, vars) => label.replace("{n}", vars?.n ?? "") }) }
  : name === "./client"
    ? { api() { throw Error("Background task rendering should not call the API"); } }
    : fromRenderer(name);
component._compile(outputFiles[0].text, filename);
const { BackgroundTasksDock } = component.exports;

const launch = (seq, id, run, command) => ({
  seq, run_id: run, act: "action", role: "executor", tool: "run_project_shell",
  action_id: "shell-" + id, operationId: id.repeat(32), at: 20,
  command, state: "running", backgroundPending: true,
});
const done = (seq, event, state) => ({
  seq, run_id: event.run_id, act: "action", role: event.role, tool: event.tool,
  action_id: event.action_id, operationId: event.operationId, at: 30,
  state, finishedAt: 30, backgroundProcess: true,
});
const render = events => renderToStaticMarkup(
  React.createElement(
    QueryClientProvider,
    { client: new QueryClient() },
    React.createElement(BackgroundTasksDock, {
      conversationId: "chat", events, runId: "last-run", active: false,
    }),
  ),
);

const first = launch(1, "a", "earlier-run", "first command");
const second = launch(2, "b", "last-run", "second command");
const active = render([first, second]);
assert.match(active, /first command/);
assert.match(active, /second command/);
assert.match(active, /aria-expanded="false"/);

const finishedFirst = done(3, first, "completed");
const lateFirstLaunch = { ...first, seq: 4 };
for (const timeline of [[first, second, finishedFirst], [first, second, finishedFirst, lateFirstLaunch]]) {
  const html = render(timeline);
  assert.doesNotMatch(html, /first command/);
  assert.match(html, /second command/);
}
assert.equal(render([first, second, finishedFirst, done(5, second, "failed")]), "");

console.log("Background tasks dock settles each finished command independently, including late launch replay.");
