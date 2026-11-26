const { copyFileSync, mkdirSync } = require("node:fs");
const { dirname, join } = require("node:path");

const source = dirname(require.resolve("entities/decode"));
const target = join(__dirname, "../out/entities");
mkdirSync(join(target, "generated"), { recursive: true });
for (const file of ["decode.js", "decode-codepoint.js", "generated/decode-data-html.js", "generated/decode-data-xml.js"]) {
  copyFileSync(join(source, file), join(target, file));
}
copyFileSync(join(source, "../../LICENSE"), join(target, "LICENSE"));
