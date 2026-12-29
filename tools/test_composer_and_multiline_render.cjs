/**
 * Regression tests for:
 *  - Bug 2: Composer Alt+Enter (Option+Enter on macOS) must insert a newline at selection instead of sending.
 *  - Bug 3: Multiline user messages must preserve single line breaks when rendered via <Message preserveLineBreaks />.
 */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const vm = require("node:vm");

const renderer = path.resolve(__dirname, "../desktop/renderer-v2");
const deps = createRequire(path.join(renderer, "package.json"));
const { transformSync } = deps("esbuild");
const React = deps("react");
const { renderToStaticMarkup } = deps("react-dom/server");
const loadPlugin = (name) => import(pathToFileURL(deps.resolve(name)).href);

function load(file, imports) {
  const module = { exports: {} };
  const source = fs.readFileSync(path.join(renderer, "src", file), "utf8");
  const { code } = transformSync(source, {
    loader: file.endsWith("tsx") ? "tsx" : "ts",
    format: "cjs",
    jsx: "automatic",
  });
  vm.runInNewContext(
    code,
    {
      module,
      exports: module.exports,
      structuredClone,
      URL,
      performance,
      requestAnimationFrame: (fn) => fn(),
      require(name) {
        if (name in imports) return imports[name];
        throw Error("Unexpected import: " + name);
      },
    },
    { filename: file },
  );
  return module.exports;
}

async function main() {
  const [{ unified }, { default: gfm }, { default: parse }, { default: Markdown }] =
    await Promise.all(["unified", "remark-gfm", "remark-parse", "react-markdown"].map(loadPlugin));

  const stream = load("streamingMarkdown.ts", {
    unified: { unified },
    "remark-gfm": gfm,
    "remark-parse": parse,
  });
  const openers = load("resourceOpeners.ts", {});
  const runtime = deps("react/jsx-runtime");
  const actions = { activate: () => {}, showMenu: () => {} };

  const { Message } = load("Message.tsx", {
    react: React,
    "react/jsx-runtime": runtime,
    "react-markdown": Markdown,
    "remark-gfm": gfm,
    "./client": {
      api: () => Promise.reject(new Error("Unexpected api call in render test")),
      APIError: class APIError extends Error {
        constructor(message, code = "") {
          super(message);
          this.code = code;
        }
      },
    },
    "./CopyActionButton": { CopyActionButton: () => null },
    "./UiLanguage": { useUiLanguage: () => ({ locale: "zh-CN", t: (msg) => msg }) },
    "./mediaStream": {
      isStreamableVideoPath: () => false,
      requestLinkedVideoTicket: () => Promise.reject(new Error("Unexpected video ticket request in render test")),
    },
    "./MarkdownBlock": {
      MarkdownBlock: ({ source }) => React.createElement("div", { "data-markdown-block": true }, source),
    },
    "./UiIcon": { UiIcon: ({ name }) => React.createElement("span", { "data-icon": name }) },
    "./VideoPlayer": { VideoPlayer: () => null },
    "./streamingMarkdown": stream,
    "./draftFade": load("draftFade.ts", {}),
    "./resourceOpeners": openers,
    "./replyFiles": load("replyFiles.ts", {
      "./resourceOpeners": openers,
      "./editorSnippets": load("editorSnippets.ts", {}),
    }),
    "./MessageArtifact": { MessageArtifact: ({ label }) => React.createElement("span", null, label) },
    "./MermaidDiagram": { MermaidDiagram: ({ source }) => React.createElement("div", null, source) },
    "./ResourceLinks": {
      fileQuery: () => "",
      ResourceLinkOwner: React.createContext(undefined),
      useResourceLinks: () => actions,
    },
    "./FileTypeIcon": { FileTypeIcon: ({ path: p }) => React.createElement("i", { "data-file": p }) },
    "./AnswerCitation": { AnswerCitationLink: ({ id }) => React.createElement("button", { "data-citation": id }) },
    "./CodeBlock": { CodeBlock: ({ text }) => React.createElement("pre", null, text) },
    "./message-reading.css": {},
  });

  // ── Bug 3: Multiline user message rendering ────────────────────────────
  const multilineUser = "第一行内容\n第二行内容\n第三行内容";
  const userHtml = renderToStaticMarkup(
    React.createElement(Message, { text: multilineUser, preserveLineBreaks: true }),
  );
  assert.equal(
    (userHtml.match(/<br\s*\/?>/g) || []).length,
    2,
    `Expected 2 <br> tags for 3-line user message, got: ${userHtml}`,
  );
  assert.match(userHtml, /第一行内容<br\s*\/?>\s*第二行内容<br\s*\/?>\s*第三行内容/);

  // Explicit Markdown hard breaks (two trailing spaces + \n) must not double up <br>.
  const explicitBreakHtml = renderToStaticMarkup(
    React.createElement(Message, { text: "行一  \n行二", preserveLineBreaks: true }),
  );
  assert.equal(
    (explicitBreakHtml.match(/<br\s*\/?>/g) || []).length,
    1,
    `Explicit hard break must produce exactly 1 <br>, got: ${explicitBreakHtml}`,
  );

  // Code blocks and inline code inside multiline user messages stay untouched (no <br> injected).
  const userWithCode = "说明一\n说明二\n\n```js\nconst a = 1;\nconst b = 2;\n```\n\n结尾行一\n结尾行二";
  const userWithCodeHtml = renderToStaticMarkup(
    React.createElement(Message, { text: userWithCode, preserveLineBreaks: true }),
  );
  assert.match(userWithCodeHtml, /说明一<br\s*\/?>\s*说明二/);
  assert.match(userWithCodeHtml, /结尾行一<br\s*\/?>\s*结尾行二/);
  assert.match(userWithCodeHtml, /<pre>const a = 1;\nconst b = 2;<\/pre>/);

  // Default assistant rendering (preserveLineBreaks omitted/false) stays standard CommonMark.
  const assistantHtml = renderToStaticMarkup(React.createElement(Message, { text: multilineUser }));
  assert.equal(
    (assistantHtml.match(/<br\s*\/?>/g) || []).length,
    0,
    `Default assistant Message must preserve standard CommonMark soft breaks, got: ${assistantHtml}`,
  );

  // Verify ConversationTimeline user bubbles wire preserveLineBreaks.
  const timelineSource = fs.readFileSync(path.join(renderer, "src/ConversationTimeline.tsx"), "utf8");
  assert.match(
    timelineSource,
    /<Message\s+text=\{message\.text\}\s+preserveLineBreaks\s*\/>/,
    "PendingMessageBubble must pass preserveLineBreaks to <Message>",
  );
  assert.match(
    timelineSource,
    /<Message\s+text=\{text\}\s+preserveLineBreaks\s*\/>/,
    "UserMessageBody must pass preserveLineBreaks to <Message>",
  );

  // ── Bug 2: Composer Alt+Enter newline shortcut ─────────────────────────
  const shortcutsPath = path.join(renderer, "src/composerShortcuts.ts");
  assert.ok(fs.existsSync(shortcutsPath), "Expected shared composerShortcuts.ts helper");
  const { handleComposerEnterKey } = load("composerShortcuts.ts", {});

  function makeEvent(overrides = {}) {
    let prevented = false;
    const target = {
      value: overrides.value ?? "hello world",
      selectionStart: overrides.selectionStart ?? 5,
      selectionEnd: overrides.selectionEnd ?? 5,
      setSelectionRange(start, end) {
        this.selectionStart = start;
        this.selectionEnd = end;
      },
    };
    return {
      key: "Enter",
      shiftKey: false,
      altKey: false,
      ctrlKey: false,
      metaKey: false,
      keyCode: 13,
      nativeEvent: { isComposing: false },
      currentTarget: target,
      preventDefault() {
        prevented = true;
      },
      get defaultPrevented() {
        return prevented;
      },
      ...overrides,
    };
  }

  // 1) Alt+Enter inserts '\n' at caret, prevents default, and does NOT call onSend.
  let sentCount = 0;
  let updated = null;
  const altEv = makeEvent({ altKey: true, value: "第一行第二行", selectionStart: 3, selectionEnd: 3 });
  const altResult = handleComposerEnterKey(altEv, {
    value: "第一行第二行",
    composing: false,
    onChange: (next) => {
      updated = next;
    },
    onSend: () => {
      sentCount += 1;
    },
  });
  assert.equal(altResult, "newline");
  assert.equal(altEv.defaultPrevented, true);
  assert.equal(sentCount, 0, "Alt+Enter must NEVER send");
  assert.equal(updated, "第一行\n第二行");
  assert.equal(altEv.currentTarget.selectionStart, 4);
  assert.equal(altEv.currentTarget.selectionEnd, 4);

  // 2) Alt+Enter replaces highlighted selection with '\n'.
  updated = null;
  const selEv = makeEvent({ altKey: true, value: "abcXYZdef", selectionStart: 3, selectionEnd: 6 });
  handleComposerEnterKey(selEv, {
    value: "abcXYZdef",
    composing: false,
    onChange: (next) => {
      updated = next;
    },
    onSend: () => {
      sentCount += 1;
    },
  });
  assert.equal(updated, "abc\ndef");
  assert.equal(selEv.currentTarget.selectionStart, 4);

  // 3) Shift+Enter lets native textarea insert newline without sending or preventDefault.
  const shiftEv = makeEvent({ shiftKey: true });
  const shiftResult = handleComposerEnterKey(shiftEv, {
    value: "abc",
    composing: false,
    onChange: () => {
      throw Error("Shift+Enter should use native newline");
    },
    onSend: () => {
      sentCount += 1;
    },
  });
  assert.equal(shiftResult, "native-newline");
  assert.equal(shiftEv.defaultPrevented, false);
  assert.equal(sentCount, 0);

  // 4) Plain Enter prevents default and triggers onSend.
  const enterEv = makeEvent({});
  const enterResult = handleComposerEnterKey(enterEv, {
    value: "abc",
    composing: false,
    onChange: () => {},
    onSend: () => {
      sentCount += 1;
    },
  });
  assert.equal(enterResult, "send");
  assert.equal(enterEv.defaultPrevented, true);
  assert.equal(sentCount, 1);

  // 5) IME composing Enter does nothing.
  const imeEv = makeEvent({ nativeEvent: { isComposing: true } });
  assert.equal(
    handleComposerEnterKey(imeEv, {
      value: "abc",
      composing: false,
      onChange: () => {},
      onSend: () => {
        sentCount += 1;
      },
    }),
    "ignored",
  );
  assert.equal(sentCount, 1);

  // 6) Verify all 3 chat composers wire handleComposerEnterKey.
  for (const file of ["AgentHome.tsx", "NewConversationSetup.tsx", "AtlasSidecar.tsx"]) {
    const src = fs.readFileSync(path.join(renderer, "src", file), "utf8");
    assert.match(src, /handleComposerEnterKey/, `${file} must wire handleComposerEnterKey`);
  }

  console.log("PASS composer Alt+Enter & multiline user message render tests");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
