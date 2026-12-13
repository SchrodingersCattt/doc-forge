"use strict";

const fs = require("fs");
const path = require("path");
const katex = require(path.join(__dirname, "katex.min.js"));

const tex = fs.readFileSync(0, "utf8");
const display = process.argv[2] === "display";

try {
  process.stdout.write(katex.renderToString(tex, {
    throwOnError: true,
    output: "mathml",
    displayMode: display,
    strict: "warn",
  }));
} catch (error) {
  const message = error && error.message ? error.message : String(error);
  process.stderr.write(message.split("\n", 1)[0]);
  process.exit(1);
}
