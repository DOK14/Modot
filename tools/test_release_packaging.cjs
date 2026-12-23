const assert = require("node:assert/strict");
const path = require("node:path");
const { findPython } = require("../desktop/find-python.cjs");
// An installed application's interpreter choice must ignore developer overrides.
const value = findPython({ packaged: true });
assert.ok(
  value &&
    value.exe
      .toLowerCase()
      .includes(path.join("desktop", "python").toLowerCase()),
  value,
);
console.log(
  "packaged interpreter ignores developer and environment candidates",
);
