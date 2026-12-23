/**
 * End-to-end tests for zero-server app self-updater (desktop/app-updater.cjs)
 * and release manifest generator (desktop/scripts/generate-update-manifest.cjs).
 */
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");

const {
  compareSemver,
  assertTrustedUrl,
  extractTagVersionForChannel,
  createUpdater,
  resolveProductIdentity,
} = require("../desktop/app-updater.cjs");
const { buildManifest } = require("../desktop/scripts/generate-update-manifest.cjs");

function sha256(buf) {
  return crypto.createHash("sha256").update(buf).digest("hex");
}

function startServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      resolve({
        server,
        baseUrl: `http://127.0.0.1:${port}`,
        close: () => new Promise((done) => server.close(done)),
      });
    });
  });
}

async function main() {
  const prevAllowLocal = process.env.MODOT_UPDATE_ALLOW_LOCALHOST;
  const prevEnvManifest = process.env.MODOT_UPDATE_MANIFEST_URL;
  process.env.MODOT_UPDATE_ALLOW_LOCALHOST = "1";
  delete process.env.MODOT_UPDATE_MANIFEST_URL;

  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "modot-updater-test-"));

  try {
    // 1. Semver comparison & channel tag isolation
    assert.equal(compareSemver("1.1.16", "1.1.15"), 1);
    assert.equal(compareSemver("1.1.16", "1.1.16"), 0);
    assert.equal(compareSemver("1.1.15", "1.1.16"), -1);
    assert.equal(compareSemver("1.2.0", "1.2.0-beta.1"), 1);
    assert.equal(compareSemver("v1.2.0", "clihub-v1.1.9"), 1);

    assert.equal(extractTagVersionForChannel("clihub-v1.1.16", "clihub"), "1.1.16");
    assert.equal(extractTagVersionForChannel("harness-v1.1.5", "clihub"), null);
    assert.equal(extractTagVersionForChannel("v1.1.5", "clihub"), null);
    assert.equal(extractTagVersionForChannel("clihub-v1.1.16", "harness"), null);
    assert.equal(extractTagVersionForChannel("harness-v1.1.5", "harness"), "1.1.5");
    assert.equal(extractTagVersionForChannel("v1.1.5", "harness"), "1.1.5");

    // 2. Trusted URL guard rejects non-HTTPS remote & untrusted hosts
    assert.throws(() => assertTrustedUrl("http://example.com/setup.exe"), /HTTPS/);
    assert.throws(() => assertTrustedUrl("https://evil.example.com/setup.exe"), /白名单/);
    assert.doesNotThrow(() =>
      assertTrustedUrl("https://github.com/DOK14/Modot/releases/download/clihub-v1.1.17/Modot-CLI-Hub-1.1.17-x64-Setup.exe"),
    );

    // 3. Spin up local mock server serving manifests, installers, and GitHub Releases API
    const goodPayload = Buffer.from("FAKE-NSIS-INSTALLER-PAYLOAD-1.1.17-OK");
    const goodHash = sha256(goodPayload);
    const badPayload = Buffer.from("CORRUPTED-DOWNLOAD-BYTES");
    let serveCorrupt = false;
    let serveWrongChannel = false;
    let manifestFailPrimary = false;

    const mock = await startServer((req, res) => {
      if (req.url === "/updates/clihub-primary.json") {
        if (manifestFailPrimary) {
          res.writeHead(503);
          res.end("unavailable");
          return;
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            schemaVersion: 1,
            channel: serveWrongChannel ? "harness" : "clihub",
            productName: "Modot CLI Hub",
            version: "1.1.17",
            tag: "clihub-v1.1.17",
            publishedAt: "2026-12-22T04:00:00Z",
            releaseUrl: "https://github.com/DOK14/Modot/releases/tag/clihub-v1.1.17",
            notes: "- 修复自动压缩稳定性\n- 新增自检更新",
            platforms: {
              "win32-x64": {
                fileName: "Modot-CLI-Hub-1.1.17-x64-Setup.exe",
                url: `${mock.baseUrl}/downloads/Modot-CLI-Hub-1.1.17-x64-Setup.exe`,
                mirrors: [],
                sha256: goodHash,
                size: goodPayload.length,
              },
            },
          }),
        );
        return;
      }
      if (req.url === "/downloads/Modot-CLI-Hub-1.1.17-x64-Setup.exe") {
        const data = serveCorrupt ? badPayload : goodPayload;
        res.writeHead(200, { "Content-Length": String(data.length) });
        res.end(data);
        return;
      }
      if (req.url === "/repos/DOK14/Modot/releases?per_page=25") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify([
            {
              tag_name: "clihub-v1.1.18",
              draft: false,
              prerelease: false,
              published_at: "2026-12-23T00:00:00Z",
              html_url: "https://github.com/DOK14/Modot/releases/tag/clihub-v1.1.18",
              body: "CLI Hub 1.1.18 release notes",
              assets: [
                {
                  name: "Modot-CLI-Hub-1.1.18-x64-Setup.exe",
                  browser_download_url: `${mock.baseUrl}/downloads/Modot-CLI-Hub-1.1.17-x64-Setup.exe`,
                  size: goodPayload.length,
                },
              ],
            },
            {
              tag_name: "harness-v1.2.0",
              draft: false,
              prerelease: false,
              published_at: "2026-12-23T00:00:00Z",
              html_url: "https://github.com/DOK14/Modot/releases/tag/harness-v1.2.0",
              body: "Harness 1.2.0 open source notes",
              assets: [
                {
                  name: "Modot-Harness-1.2.0-arm64.dmg",
                  browser_download_url: `${mock.baseUrl}/downloads/Modot-CLI-Hub-1.1.17-x64-Setup.exe`,
                  size: goodPayload.length,
                },
              ],
            },
          ]),
        );
        return;
      }
      res.writeHead(404);
      res.end("not found");
    });

    try {
      // 4. Test CLI Hub channel check, SHA-256 rejection, valid download & install trigger
      const cliDesktopDir = path.join(tmpRoot, "cli-desktop");
      const cliUserData = path.join(tmpRoot, "cli-userdata");
      fs.mkdirSync(cliDesktopDir, { recursive: true });
      fs.writeFileSync(
        path.join(cliDesktopDir, "package.json"),
        JSON.stringify({
          name: "modot-cli-hub",
          productName: "Modot CLI Hub",
          appId: "org.modot.clihub.desktop",
          version: "1.1.16",
          updateChannel: "clihub",
          updateConfig: {
            repo: "DOK14/Modot",
            manifestUrls: [`${mock.baseUrl}/updates/clihub-primary.json`],
          },
        }),
      );

      let openedInstallPath = "";
      const states = [];
      const updater = createUpdater({
        desktopDir: cliDesktopDir,
        userDataDir: cliUserData,
        platform: "win32",
        arch: "x64",
        githubApiBaseUrl: mock.baseUrl,
        openPath: async (p) => {
          openedInstallPath = p;
          return "";
        },
        onStateChange: (s) => states.push(s.status),
      });

      assert.equal(updater.identity.channel, "clihub");
      assert.equal(updater.identity.version, "1.1.16");

      // 4a. Wrong-channel manifest MUST be rejected (falls back to GitHub API here or errors)
      serveWrongChannel = true;
      const fallbackCheck = await updater.check({ manual: true });
      assert.equal(fallbackCheck.status, "available");
      assert.equal(fallbackCheck.latest.version, "1.1.18", "Primary harness manifest rejected; fell back to clihub API release");
      assert.equal(fallbackCheck.source, "github-releases-api");
      serveWrongChannel = false;

      // 4b. Valid primary manifest detects v1.1.17
      const checked = await updater.check({ manual: true });
      assert.equal(checked.status, "available");
      assert.equal(checked.latest.version, "1.1.17");
      assert.equal(checked.asset.sha256, goodHash);

      // 4c. Corrupted download MUST fail SHA-256 verification and delete partial file
      serveCorrupt = true;
      const corruptRes = await updater.download();
      assert.equal(corruptRes.status, "error");
      assert.match(corruptRes.error, /SHA-256/);
      assert.equal(fs.existsSync(path.join(cliUserData, "updates", "Modot-CLI-Hub-1.1.17-x64-Setup.exe")), false);
      serveCorrupt = false;

      // 4d. Valid download succeeds, passes SHA-256, and install() launches verified file
      const okRes = await updater.download();
      assert.equal(okRes.status, "downloaded");
      assert.equal(okRes.downloadedSha256, goodHash);
      assert.ok(fs.existsSync(okRes.downloadedPath));

      const instRes = await updater.install();
      assert.equal(instRes.ok, true);
      assert.equal(openedInstallPath, okRes.downloadedPath);

      // 4e. Preferences persist across restarts (autoCheck & dismissedVersion)
      updater.setAutoCheck(false);
      updater.dismiss("1.1.17");
      const reloaded = createUpdater({
        desktopDir: cliDesktopDir,
        userDataDir: cliUserData,
        platform: "win32",
        arch: "x64",
      });
      assert.equal(reloaded.status().autoCheck, false);
      assert.equal(reloaded.status().dismissedVersion, "1.1.17");
      updater.dispose();
      reloaded.dispose();

      // 5. Test Harness channel strictly ignores clihub-v1.1.18 and picks harness-v1.2.0
      const harnessDir = path.join(tmpRoot, "harness-desktop");
      const harnessUserData = path.join(tmpRoot, "harness-userdata");
      fs.mkdirSync(harnessDir, { recursive: true });
      fs.writeFileSync(
        path.join(harnessDir, "package.json"),
        JSON.stringify({
          name: "modot-local",
          productName: "Modot Harness",
          version: "1.1.4",
          updateChannel: "harness",
          updateConfig: {
            repo: "DOK14/Modot",
            manifestUrls: [`${mock.baseUrl}/updates/missing.json`],
          },
        }),
      );
      const harnessUpdater = createUpdater({
        desktopDir: harnessDir,
        userDataDir: harnessUserData,
        platform: "darwin",
        arch: "arm64",
        githubApiBaseUrl: mock.baseUrl,
      });
      const harnessCheck = await harnessUpdater.check({ manual: true });
      assert.equal(harnessCheck.status, "available");
      assert.equal(harnessCheck.latest.version, "1.2.0");
      assert.equal(harnessCheck.asset.fileName, "Modot-Harness-1.2.0-arm64.dmg");
      harnessUpdater.dispose();

      // 6. Test generate-update-manifest.cjs builds valid manifest and merges platforms for same version
      const fakeExe = path.join(tmpRoot, "Modot-CLI-Hub-1.1.16-x64-Setup.exe");
      const fakeDmg = path.join(tmpRoot, "Modot-CLI-Hub-1.1.16-arm64.dmg");
      fs.writeFileSync(fakeExe, goodPayload);
      fs.writeFileSync(fakeDmg, Buffer.from("FAKE-DMG"));

      const mWin = buildManifest({
        channel: "clihub",
        version: "1.1.16",
        notes: "Release 1.1.16",
        artifacts: { "win32-x64": { filePath: fakeExe } },
      });
      assert.equal(mWin.tag, "clihub-v1.1.16");
      assert.equal(mWin.platforms["win32-x64"].sha256, goodHash);

      const mBoth = buildManifest({
        channel: "clihub",
        version: "1.1.16",
        notes: "Release 1.1.16",
        artifacts: { "darwin-arm64": { filePath: fakeDmg } },
        existingManifest: mWin,
      });
      assert.ok(mBoth.platforms["win32-x64"], "Same-version platform merge preserves win32-x64");
      assert.ok(mBoth.platforms["darwin-arm64"], "Same-version platform merge adds darwin-arm64");

      // 7. Verify default repo identity resolves cleanly on pure desktop dir
      const id = resolveProductIdentity(harnessDir);
      assert.equal(id.channel, "harness");
      assert.equal(id.repo, "DOK14/Modot");
    } finally {
      await mock.close();
    }

    console.log("PASS app-updater & update-manifest tests (7/7)");
  } finally {
    if (prevAllowLocal === undefined) delete process.env.MODOT_UPDATE_ALLOW_LOCALHOST;
    else process.env.MODOT_UPDATE_ALLOW_LOCALHOST = prevAllowLocal;
    if (prevEnvManifest === undefined) delete process.env.MODOT_UPDATE_MANIFEST_URL;
    else process.env.MODOT_UPDATE_MANIFEST_URL = prevEnvManifest;
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
