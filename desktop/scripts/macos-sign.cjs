// Sign from leaves to root. Never follow framework aliases or Python symlinks.
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

function isMachO(file) {
  const header = Buffer.alloc(8);
  const fd = fs.openSync(file, "r");
  try {
    if (fs.readSync(fd, header) < 8) return false;
  } finally {
    fs.closeSync(fd);
  }
  const magic = header.readUInt32BE();
  // Thin and universal executables, including .so modules with no execute bit.
  if (magic === 0xcafebabe || magic === 0xcafebabf)
    return header.readUInt32BE(4) < 32; // exclude Java class files
  return magic === 0xcffaedfe || magic === 0xfeedfacf;
}

function signingOrder(appPath) {
  const targets = [];
  function visit(dir) {
    for (const item of fs.readdirSync(dir, { withFileTypes: true })) {
      const file = path.join(dir, item.name);
      if (item.isDirectory()) visit(file);
      else if (item.isFile() && isMachO(file)) targets.push(file);
    }
    if (/\.(app|framework|xpc|appex)$/.test(dir)) targets.push(dir);
  }
  visit(appPath);
  return targets;
}

function sign(appPath) {
  const targets = signingOrder(appPath);
  for (const file of targets)
    execFileSync("/usr/bin/codesign", ["--force", "--sign", "-", "--timestamp=none", file], {stdio: "inherit"});
  verify(appPath);
}

function verify(appPath) {
  execFileSync("/usr/bin/codesign", ["--verify", "--deep", "--strict", "--verbose=2", appPath], {stdio: "inherit"});
}

module.exports = { signingOrder, sign, verify };
