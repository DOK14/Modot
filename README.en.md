<div align="center">

<img src="docs/images/modot-mark.svg" alt="Modot" width="68" height="68" />

# Modot

<p align="center"><a href="README.md">简体中文</a> · <strong>English</strong></p>

**Chat, a code workroom, a 4D architecture atlas and 12 official/open-source CLIs in one desktop workbench.**

*A source-available, local-first and vendor-neutral AI engineering agent. See what the model changed and where its context went, and step in whenever you need to.*

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Source--Available%201.1-ff7a1a?style=flat-square" alt="Modot Source-Available License 1.1" /></a>
  <img src="https://img.shields.io/badge/Platform-Windows%20x64%20%7C%20macOS-242433?style=flat-square" alt="Windows x64 and macOS" />
  <img src="https://img.shields.io/badge/CLI%20Hub-12%20Official%20%26%20OSS%20CLIs-ff7a1a?style=flat-square" alt="12 Official and Open-Source CLIs" />
  <img src="https://img.shields.io/badge/Providers-25%2B%20Official%20%26%20Local-242433?style=flat-square" alt="25+ Providers" />
  <img src="https://img.shields.io/badge/Protocol-MCP%20%7C%20Skills%20%7C%20Atlas%204D-242433?style=flat-square" alt="MCP Skills Atlas" />
</p>

<p>
  <a href="#editions--open-source-branches-modot-cli-hub-is-now-open-sourced">Editions & Branches</a> ·
  <a href="#key-features">Features</a> ·
  <a href="#4-modot-cli-hub-orchestrate-12-official--open-source-clis">CLI Hub</a> ·
  <a href="#benchmarks">Benchmarks</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#architecture-and-extensions">Architecture</a>
</p>

**Modot CLI Hub (Now Open-Sourced Here · 12 Official/OSS CLIs):** [Source `clihub` (Win)](https://github.com/DOK14/Modot/tree/clihub) · [`clihub-macos` (Mac)](https://github.com/DOK14/Modot/tree/clihub-macos) · [Download v1.1.16 · Windows x64](https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/Modot-CLI-Hub-1.1.16-x64-Setup.exe) · [SHA256](https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/SHA256SUMS.txt)

**Modot Harness (Standalone Workbench · Default Branch):** [Source `master` (Win)](https://github.com/DOK14/Modot/tree/master) · [`macos` (Mac)](https://github.com/DOK14/Modot/tree/macos) · [Download v1.1.4 · Windows x64](https://github.com/DOK14/Modot/releases/download/v1.1.4/Modot-1.1.4-x64-Setup.exe) · [SHA256](https://github.com/DOK14/Modot/releases/download/v1.1.4/SHA256SUMS.txt)

<br />

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme-hero-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/images/readme-hero-light.png" />
  <img src="docs/images/readme-hero-dark.png" alt="Modot CLI Hub desktop workbench with the floating multi-CLI popover" width="100%" />
</picture>

</div>

---

## Editions & Open-Source Branches (Modot CLI Hub is Now Open-Sourced)

> **Update:** **Modot CLI Hub** — previously distributed only as a binary installer — is now **fully open-sourced right inside this repository** on the `clihub` and `clihub-macos` branches under the same [Modot Source-Available License 1.1](LICENSE).

This repository maintains 4 baseline branches across Windows and macOS. Both editions share the same Workroom, 4D Atlas, built-in browser, and local-first architecture:

| Aspect | **Modot CLI Hub (Now Open-Sourced Here)** | **Modot Harness (Standalone Core)** |
| :--- | :--- | :--- |
| **Source Branches** | Windows: [`clihub`](https://github.com/DOK14/Modot/tree/clihub) · macOS: [`clihub-macos`](https://github.com/DOK14/Modot/tree/clihub-macos) | Windows: [`master`](https://github.com/DOK14/Modot/tree/master) · macOS: [`macos`](https://github.com/DOK14/Modot/tree/macos) |
| **Source & License** | Full source published in this repo ([Modot Source-Available License 1.1](LICENSE)), plus verified installers & `SHA256SUMS.txt` on Releases | Full source published in this repo ([Modot Source-Available License 1.1](LICENSE)); free for personal use, internal org work, and upstream PR contributions |
| **Core Capabilities** | Everything in Harness + **12 built-in official/open-source CLI engines** (Codex / AGY / WorkBuddy / Grok / Claude Code / Cursor / Gemini / Copilot / Kimi / Qwen / OpenCode / Qoder — native subprocesses, zero credential touching) | Standalone desktop agent: 25+ BYO API presets (with OpenAI `/responses`, Gemini `v1beta` & Anthropic `/messages`) and local models, Code Workroom, 4D Atlas, built-in browser, two-tree memory, Skills / MCP / task cores |
| **Multi-Engine Workflow** | Mid-thread hot-swap across CLIs & APIs, accurate per-model reasoning effort rules, scalable floating CLI popover & filters, bidirectional approval cards, 1-prompt parallel Git worktrees, live 5h/weekly quota meter, team routing presets, warm-pool cockpit & Modot Local MCP bridge | Main L0 core + specialist Vision/Atlas secondary cores + child agent delegation |
| **Latest Installer** | **[Modot CLI Hub v1.1.16 (Windows x64)](https://github.com/DOK14/Modot/releases/tag/clihub-v1.1.16)** (ships all 12 CLIs, per-model reasoning efforts, scalable multi-CLI UI & modern wire protocols) | **[Modot Harness v1.1.4 (Windows x64)](https://github.com/DOK14/Modot/releases/tag/v1.1.4)** |

---

## Why Modot?

When you use AI on real engineering work, the model is rarely the bottleneck. The tooling is, because it keeps you outside a black box:

- **A terminal can't show you the whole picture.** After a dozen files change, you still switch back to an IDE to read diffs, trace call chains and dig through logs.
- **Context and compaction are a lucky dip.** Halfway through a chat the agent "forgets" something, and you can't tell which part was silently summarized or what was actually sent to the model.
- **Every model and subscription is siloed.** Strong coding models aren't always the best or cheapest for vision or full-repo mapping, and vendor subscriptions lock you inside separate terminal harnesses.

**Modot hands control back to the developer.** It ties **chat, the code workroom, the 4D architecture atlas, white-box context, 25+ model APIs and 12 official/open-source CLIs** into one native desktop workflow. Chat history and model settings stay on your machine, and inference runs on the local or cloud model you choose. Modot works out of the box, and you can customize anything from a few lines of Markdown to the main agent loop.

---

## Key features

### 1. Chat × Workroom: one checkout, edit what you see

No more jumping between a chat client and an editor. Pick a local project folder for the chat (a plain folder or a dedicated Git worktree), then open the **Workroom** to see the exact files the agent is working on: file tree and diffs on the left, an editor in the middle, and the docked chat with run output on the right.

- **Interrupt at any time:** choose to *wait for the current step*, *interrupt and rethink now*, or *send after this turn*. Pull the model back the moment it drifts instead of waiting out a loop.
- **Chat permissions & bidirectional approval cards:** switch between *Ask for approval*, *Approve for me* and *Full access* to decide when actions outside the project or network access need confirmation; in *Ask* mode, external CLIs also pop up native Modot approval cards before running commands or editing files.
- **Direct access to out-of-project files:** chat bubbles link both project files and external local paths/folders so you can reveal them in Explorer/Finder or open safe archives/data files via right-click (executables remain blocked from auto-running).

<p align="center">
  <img src="docs/images/readme-workroom.png" alt="The Modot workroom with the docked chat" width="100%" />
</p>

---

### 2. Built-in 4D architecture atlas: understand it before you merge it

The worst outcome of vibe coding is code that runs but an architecture nobody understands anymore. Modot ships a **live 4D architecture atlas** built from static analysis of your code and the changes made in real chats:

- **Drill down through four layers:** follow call chains from **4D functional modules → 3D structural submodules → 2D files → 1D functions** straight into the source.
- **Track vibe-coding changes:** each turn records its architectural impact and the before/after behavior, so you don't have to guess side effects from hundreds of diff lines.
- **Plain-language notes from a secondary core:** assign a low-cost model as the *Atlas secondary core*. It writes beginner-friendly module and call explanations in the background without taking compute from the main core.

<p align="center">
  <img src="docs/images/readme-atlas.png" alt="The Modot 4D architecture atlas" width="100%" />
</p>

---

### 3. Mix and match models: modern wire protocols + 30+ provider icons

Modot isn't tied to any single model or cloud plan. It uses a **main core + specialist secondary cores** design, so each job goes to the model that's best at it:

- **25+ official and local provider presets (modern protocols):** native **OpenAI / Azure / xAI Responses API (`/responses`, GPT-6 / GPT-5.4+ ready)**, **Google Gemini `v1beta`**, and **Anthropic Messages API (`/messages`, with Adaptive Thinking & Prompt Caching)** alongside DeepSeek, xAI Grok, Google Gemini, Anthropic Claude, OpenAI, Zhipu GLM, Kimi, Qwen, Doubao, MiniMax, Perplexity, OpenRouter, Mistral, Groq, Ollama, LM Studio and more. Built-in stream continuation deduplication, official vector icons for 30 vendors, and a `Ctrl+K` command palette make switching models as quick as switching tabs.
- **Main core + secondary cores:** by default the **L0 main core** handles everyday chat, coding and execution on its own. Attach specialist **secondary cores / task cores** with their own models when needed, such as the **Vision core** (precise image reading, selection and review), the **Atlas secondary core** (plain-language 4D architecture notes generated in the background without disturbing the main task), or your own core built against the contract.
- **Unified API / external CLI switcher & live quotas:** hot-swap between **Modot API** and **External CLIs** right in the composer, with dynamic per-model reasoning efforts, context windows, and live 5-hour/weekly quota rings.

<p align="center">
  <img src="docs/images/readme-models.png" alt="Unified Modot API and External CLI switcher with per-model reasoning effort and live quota meter" width="100%" />
</p>

---

### 4. Modot CLI Hub: orchestrate 12 official & open-source CLIs

On the [`clihub`](https://github.com/DOK14/Modot/tree/clihub) / [`clihub-macos`](https://github.com/DOK14/Modot/tree/clihub-macos) branches, Modot becomes a unified desktop orchestrator for your existing CLI subscriptions — bringing shared Workroom diffs, approval cards, two-tree memory and cross-engine delegation to every terminal agent:

- **12 built-in official & open-source CLIs + custom CLI form:**
  - **Core 4:** **Codex CLI** (OpenAI, per-model dynamic `low ~ max / ultra / persistent`), **AGY CLI** (Google Antigravity, family-synced tiers + `--effort none..max`), **WorkBuddy / CodeBuddy CLI** (Tencent, `minimal ~ max`), **Grok Build CLI** (xAI, `low ~ xhigh` + quota view)
  - **Tier 1:** **Claude Code** (Anthropic, `low ~ max` + warm pool), **Cursor CLI** (`agent` / `cursor-agent`), **Gemini CLI** (Google OSS, `minimal ~ high`), **GitHub Copilot CLI** (`low ~ max`)
  - **Tier 2:** **Kimi Code CLI** (Moonshot AI, `off / low ~ max`), **Qwen Code CLI** (Alibaba Qwen, `low ~ max`), **OpenCode CLI** (open-source BYOK, `--variant minimal ~ max` + zero-pollution `OPENCODE_CONFIG_CONTENT`), **Qoder CLI** (Alibaba, official iFlow successor)
- **Accurate per-model reasoning effort:** always supports "Follow CLI default" without silent downgrades, dynamically filters allowed effort tiers per model, and avoids vendor flag conflicts.
- **Scalable multi-CLI UI:** the sidebar footer stays a single crisp row of status dots + ready count even with 12+ CLIs installed, opening a 340px floating popover with live quotas and a collapsible grid for uninstalled CLIs; Settings and the composer switcher include `Installed / Uninstalled / All` filters and instant search.
- **Zero credential touching & local session attach:** spawns official CLIs as native subprocesses using each CLI's own local login state (never reading, copying or proxying tokens) and lets you attach existing local CLI sessions read-only to continue them inside Modot.
- **Modot Local MCP bridge & warm process pools:** automatically exposes Modot's Computer Use, built-in browser, 4D Atlas, shared memory, plugins and supervised multi-engine delegation over local MCP; AGY, Codex, WorkBuddy and Claude Code support persistent warm pools with safe cooldown monitoring in the Team Cockpit.

<p align="center">
  <img src="docs/images/readme-clihub.png" alt="Modot CLI Hub settings with 12-CLI filter tabs, per-model reasoning effort and circular quota meters" width="100%" />
</p>

---

### 5. White-box context, two-tree memory and open extensions

| Capability | How Modot does it |
| --- | --- |
| **White-box context and evidence** | Live token breakdown of the system prompt, two-tree memory, tool definitions, attachments and history index. Compaction runs on real pressure and leaves retrievable checkpoints, so the original text and tool receipts are always one click away. Nothing is dropped silently. |
| **Transparent two-tree memory** | Separates **chat-private memory, project conventions and cross-project habits**. What's remembered is what you see, and every entry can be edited or deleted. You can also swap in your own memory store. |
| **Markdown Skills & MCP tools** | Capture a repeatable workflow as a Skill in a few lines of Markdown, connect external tools over the standard MCP protocol, and add standalone plugin pages to the workbench through the page protocol. |
| **Child agents, secondary cores and schedules** | Delegate long research to an independent child agent that reuses the main model, hand image reading or atlas notes to a secondary/task core with its own model, and run recurring checks with the built-in scheduler. |
| **Local-first desktop polish & updates** | Light and dark themes, supervisor tree sidebar (group by project or engine), Windows 11 Mica / native macOS feel, bundled offline Noto Sans SC Variable and Inter fonts, instant English/Chinese switching, and serverless SHA-256 verified in-app updates (strictly isolated between CLI Hub and Harness channels). |

---

## Benchmarks

We'd rather show a reproducible scorecard than a slogan. In a 20-minute time-boxed comparison on a local Windows machine, covering 10 public scoring entries from **SWE-bench-Live Windows**, **Aider Polyglot**, **Terminal-Bench 2.1**, **SWE-bench Pro** and **Princeton HAL Mini**:

| Metric | Modot (default L0 + DeepSeek Flash) | Codex CLI (GPT-6.2 Sol `max`) |
| --- | :---: | :---: |
| **Entries passed / delivered independently (of 10)** | **9 / 10** | 9 / 10 |
| **Total time on the 9 pairs both delivered** | **2,972.67 s (faster on 7/9, −21.3%)** | 3,778.37 s |
| **Public API cost for the same 9 pairs** | **\$0.46 (about 8.7× lower)** | \$3.96 |
| **Terminal-Bench 2.1 · G-code transcription** | **Official score 2/2 after 7 targeted diagnostic runs** | — |

> Full test conditions, per-task timing and token details, redacted raw JSON and rerun scripts are in the **[Modot engineering scorecard](docs/benchmarks/modot-engineering-scorecard.md)**.

### Desktop memory on the same task

On one Windows 11 machine, three desktop clients fixed the same generated file in byte-identical copies of a 626-file project. An independent check confirmed that each changed only that file and that `verify.cmd` went from exit **1 → 0** for all three.

| Desktop client | Fresh launch | Project open | Running the task |
| --- | ---: | ---: | ---: |
| Modot Preview `.1` | 143.1 / 146.2 | 166.9 / 170.3 | **249.1 / 275.2** |
| Codex | 558.2 / 1,628.4 | 1,105.4 / 1,110.0 | 1,340.0 / 1,481.2 |
| WorkBuddy | 1,184.6 / 1,189.5 | 822.3 / 825.8 | 1,405.8 / 1,518.3 |

> Figures are the **median / sampled peak** private working set of each app's whole process tree, in MiB. Each client ran once, with different models, loaded account content and approval settings. Measurement windows and all 320 samples are in the **[full desktop memory experiment](docs/benchmarks/matched-desktop-memory.md)** · [raw samples](docs/benchmarks/matched-desktop-memory.json).

---

## Quick start

### Installers & Source Branches

- **Modot CLI Hub (12 official/open-source CLIs + live quota tracking):**
  - **Windows installer:** download and run **[Modot CLI Hub v1.1.16](https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/Modot-CLI-Hub-1.1.16-x64-Setup.exe)** ([SHA256](https://github.com/DOK14/Modot/releases/download/clihub-v1.1.16/SHA256SUMS.txt) · [Release notes](https://github.com/DOK14/Modot/releases/tag/clihub-v1.1.16)) — ships all 12 CLIs, per-model reasoning efforts, the floating multi-CLI UI, and built-in SHA-256 verified update checks in **Settings → General → Version & Updates**.
  - **macOS / run from source:** clone the repo and switch to `git checkout clihub-macos` (macOS) or `git checkout clihub` (Windows).
- **Modot Harness (standalone BYO API / local models):** download and run the [Modot Harness v1.1.4 installer](https://github.com/DOK14/Modot/releases/download/v1.1.4/Modot-1.1.4-x64-Setup.exe), or run from `master` (Windows) / `macos` (macOS).

Close Modot before upgrading in place; your projects, chats and settings carry over. To verify the files or run from source, see the [installation guide](docs/install.md).

### Get going in 3 steps

1. **Connect a model (or use your signed-in local CLIs):**
   - **Modot CLI Hub users:** if you already have any supported official/OSS CLI signed in (Codex, AGY, WorkBuddy, Grok, Claude Code, Cursor, Gemini, Copilot, Kimi, Qwen, OpenCode, Qoder), the compact status bar in the bottom-left corner auto-detects them and opens a floating panel for quotas, account switching, and session attach — **no API key required to get started**;
   - **BYO API / Modot Harness users:** open **Settings → Providers & API keys** in the bottom-left corner, pick a service (DeepSeek, Gemini, OpenAI, Anthropic, local Ollama/Qwen, etc.), enter your key, fetch models, and set a default.
2. **Bind a project:** click **New chat** and pick a local code folder. A plain folder works; a Git repository also unlocks diffs and worktrees.
3. **Send your first task:** try:
   > `Find this project's entry point, map the core modules it calls with file paths, and stay read-only for now.`

   Then open the **Workroom** on the left to check the source yourself, or the **Atlas** to browse the repository's 4D call chains.

<details>
<summary><strong>Run from source with separate preview data</strong></summary>

- Running from source requires CPython 3.13 (3.10+ compatible) and Node.js 22.12+ (24 recommended). Source previews use a separate data directory by default. See the [installation guide](docs/install.md#run-from-source) for the commands.

</details>

---

## Write your first Skill in one minute

A Skill is a plain Markdown file that teaches the agent your team's conventions or your own habits. Take the bundled release-notes Skill `outline` as an example:

1. Copy the sample package [examples/plugin-catalog/legacy-skill/](examples/plugin-catalog/legacy-skill/) and open [`skills/outline/SKILL.md`](examples/plugin-catalog/legacy-skill/skills/outline/SKILL.md). Keep the name and description in the header, and rewrite the body sections as the release-notes template you prefer.
2. In the Modot sidebar, go to **Plugins → Install plugin**, select your copy, confirm the install and turn on **Enable Skill**.
3. Click **`+`** in the composer (or **Add to current draft** on the Skill's page), add this turn's changes, and the output follows your structure every time.

---

## Architecture and extensions

The Electron desktop shell talks to a Python backend over local IPC. The L0 main loop, external CLI thin adapters, the Workroom, the 4D atlas, two-tree memory and the plugin runtime share one foundation for permissions, grants and evidence receipts:

```mermaid
flowchart LR
    UI["Electron desktop workbench<br/>Chat · Workroom · 4D Atlas · Ctrl+K"] <-->|IPC / Local HTTP| Core["Python L0 Core & CLI Hub"]
    Core -->|Permission-gated| Repo["Project folder / Git worktree"]
    Core <-->|Native subprocess + Local MCP| CLIs["12 Official / OSS CLIs<br/>Codex · AGY · Claude · Cursor · Kimi ..."]
    UI -->|Live view of the same checkout| Repo
    Atlas["4D Atlas & secondary core"] -->|Static analysis + per-turn impact| Repo
    Memory["Two-tree transparent memory"] -->|Injected by scope| Core
    Plugins["Skills · MCP · plugin pages · child agents / Vision core"] <-->|Loaded on demand, delegation receipts| Core
```

### Find the docs and source for what you want to change

| What you want to customize | Design and interface contracts | Start here |
| --- | --- | --- |
| **Default agent (L0)** · main loop, tool set or context strategy | [Modules and source entry points](docs/modules.en.md#configuration-and-extension-points-by-module) | [Main loop](loop/loop.py) |
| **CLI Hub adapters** · add a new CLI or adjust reasoning effort rules | [CLI Hub `clihub` branch](https://github.com/DOK14/Modot/tree/clihub/loop/engines) | `loop/engines/` (12 thin adapters + `GenericCliAdapter`) |
| **Skills and MCP tools** · write a Markdown method or connect a callable tool | [APIs and minimal examples](docs/protocols.en.md) | [Connect a tool](docs/develop-a-tool.en.md) · [Notes plugin](examples/plugin-catalog/studio-v1/) |
| **Workroom and plugin pages** · extend the editor or add a standalone workbench page | [Workrooms and chat](docs/modules.en.md#workrooms-and-chat) · [Plugin page schema](docs/contracts/plugin-data-page-v1.schema.json) | [Example page](examples/plugin-catalog/studio-v1/data-pages/overview.json) |
| **Memory** · choose where memory is stored and what it covers | [Customizing memory](docs/modules.en.md#memory-settings-and-providers) | [Chat notes](examples/memory-notes/README.en.md) |
| **Child agents** · delegate long, independent work with the parent's model | [Worker plugin contract](docs/worker-plugin-contract.en.md) | [Official reference plugins](docs/official-worker-examples.en.md) |
| **Secondary / task cores** · assign a dedicated model for vision, the atlas or other specialist work | [Task-core model selection](docs/adr/0004-task-cores-use-user-selected-models.en.md) | [Vision core preset](examples/worker-vision/README.en.md) |

---

## License and acknowledgements

- Both **Modot Harness** (`master` / `macos`) and **Modot CLI Hub** (`clihub` / `clihub-macos`) source code and official installers hosted in this repository are licensed under the **[Modot Source-Available License 1.1](LICENSE)**. Personal non-commercial use, internal work within organizations (including businesses), and non-commercial upstream PR contributions are free. **Prior written permission from the copyright holder (who reserves the right to approve or refuse requests) is required for external distribution of derivative builds/installers (free or paid), selling/reselling, commercial bundling/hosting, or packaging as a third-party API relay/proxy client, account-pool wrapper, or gray-market tool.** Earlier licenses remain in force solely for prior versions published under them. [Chinese translation](LICENSE.zh-CN.md) · [Previous MIT notice](docs/licenses/previous-modot-mit.txt)
- The bundled offline fonts (Noto Sans SC Variable and Inter Variable, SIL OFL 1.1), vendor vector icons (`@lobehub/icons-static-svg`) and other open-source components are listed in the **[third-party notices](desktop/THIRD_PARTY.md)**.
