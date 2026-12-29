#!/usr/bin/env node
/**
 * Syntax gate for every TypeScript file in the package.
 *
 * There is no `typescript` dependency here (the OpenCode host strips types at
 * load), so this uses Node's own type stripper: a file that cannot be stripped
 * to valid JavaScript cannot be loaded by the host either.
 */

import { readdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import { stripTypeScriptTypes } from "node:module";

const root = new URL("..", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1");
const files = [];
for (const dir of ["src", "gui", "bin", "test"]) {
  try {
    for (const entry of await readdir(join(root, dir), { recursive: true })) {
      if (/\.(ts|tsx)$/.test(entry)) files.push(join(root, dir, entry));
    }
  } catch {
    /* optional directory */
  }
}

let failed = 0;
for (const file of files) {
  const source = await readFile(file, "utf8");
  try {
    stripTypeScriptTypes(source, { mode: "strip" });
  } catch (error) {
    failed += 1;
    console.error(`FAIL ${file}\n  ${error.message}`);
  }
}
console.log(`${files.length - failed}/${files.length} files strip cleanly`);
process.exit(failed ? 1 : 0);
