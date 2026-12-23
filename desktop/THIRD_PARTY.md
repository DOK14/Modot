# Local experimental distribution

This private build includes Electron 45.0.0 (with its original LICENSE and
LICENSES.chromium.html), CPython 3.13 (python/LICENSE.txt), pywinpty 3.1.2,
debugpy 1.8.22, Pillow 12.3.0 and pypdf 6.21.4. Each Python distribution's
original metadata/license files remain under python/Lib/site-packages.
The SSH repository reader uses Dulwich 1.2.21 (Apache-2.0 option) and
urllib3 2.8.0 (MIT). Their distribution license files are copied with the packages.
MinGit retains its original git/LICENSE.txt and component notices. The signed Dokan 2 x64 installer is included for project commands. Component pins, licenses and the corresponding source bundle are documented in [Windows components](installer/WINDOWS-COMPONENTS.md).

Renderer dependency versions and upstream license identifiers are recorded in
desktop/renderer-v2/package-lock.json; desktop build tools in
desktop/package-lock.json. A generated release-manifest.json records SHA-256
for every staged file. Runtime and build output are never committed.

Upstreams: https://github.com/electron/electron,
https://github.com/python/cpython, https://github.com/andfoy/pywinpty,
https://github.com/microsoft/debugpy, https://github.com/python-pillow/Pillow,
https://github.com/py-pdf/pypdf, https://github.com/git-for-windows/git.

Local Pilot installers use the existing Modot Pilot application identity.

Syntax highlighting uses the locked Shiki packages with the MIT-licensed
GitHub Light and Dark themes and a local chat palette. The legacy renderer
uses its local highlighter. C++ source uses the C grammar in this build.
Upstream grammar and theme notices are under licenses/renderer/@shikijs.
Time zone data and PyYAML carry their distribution notices in site-packages.

The optional TS/JS workroom plugin reads Node.js declarations from
@types/node and undici-types (both MIT). The release carries the locked
declarations and their original licenses under workroom-typescript-libs.

The native Atlas uses the TypeScript compiler pinned in renderer-v2/package-lock.json.
Its compiler, standard declarations, license and third-party notices are staged
under backend/atlas-core/compiler.

Bundled desktop UI webfonts under desktop/renderer-v2/public/fonts include Inter
Variable (SIL Open Font License 1.1; notice at desktop/renderer-v2/public/fonts/inter/LICENSE)
and Noto Sans SC Variable from @fontsource-variable/noto-sans-sc@5.3.2
(SIL Open Font License 1.1; notice at desktop/renderer-v2/public/fonts/noto-sans-sc/LICENSE).

Offline AI/LLM provider vector brand icons in desktop/renderer-v2/src/modelBrandPaths.ts
are sourced from @lobehub/icons-static-svg 1.107.0 (MIT License).
