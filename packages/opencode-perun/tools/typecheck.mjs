#!/usr/bin/env node
/**
 * Type gate: the two halves against the host's *real* types.
 *
 * `check-syntax.mjs` proves a file can be stripped; this proves it is correct.
 * The difference is not academic — `justify: "space-between"` in the panel is a
 * valid-looking string that the contract spells `"between"`, and the type checker
 * is the only thing here that noticed.
 *
 * The host types (`@opencode/plugin`, and the GUI contract inside it) are not a
 * dependency of this package on purpose: the desktop app provides them at runtime,
 * and installing them beside `gui/` would put a `node_modules` tree inside a plugin
 * folder the app watches and hashes. So they live outside, and this script points
 * TypeScript at them:
 *
 *   node tools/typecheck.mjs --install     fetch the host types into the default dir
 *   node tools/typecheck.mjs               check, if they are already there
 *   node tools/typecheck.mjs --types D:\x  use a copy you keep elsewhere
 *
 * With no host types installed this prints what to run and exits 0, so a fresh
 * clone is never blocked by a network.
 */

import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

const root = new URL("..", import.meta.url).pathname
  .replace(/^\/([A-Za-z]:)/, "$1")
  .replace(/\/+$/, "");
const argv = process.argv.slice(2);
const flag = (name) => {
  const at = argv.indexOf(name);
  return at >= 0 ? argv[at + 1] : undefined;
};
const install = argv.includes("--install");
const typesDir =
  flag("--types") ??
  process.env.PERUN_OPENCODE_TYPES ??
  join(tmpdir(), "opencode", "typecheck");

const plugin = join(typesDir, "node_modules", "@opencode", "plugin");
const tsc = join(typesDir, "node_modules", "typescript", "bin", "tsc");

if (install) {
  await mkdir(typesDir, { recursive: true });
  if (!existsSync(join(typesDir, "package.json"))) {
    await writeFile(
      join(typesDir, "package.json"),
      JSON.stringify({ name: "perun-plugin-types", private: true, type: "module" }, null, 2),
      "utf8",
    );
  }
  console.log(`installing host types into ${typesDir}`);
  execFileSync("npm", ["install", "--no-audit", "--no-fund", "typescript@5", "@opencode/plugin@2.6.7"], {
    cwd: typesDir,
    stdio: "inherit",
    shell: process.platform === "win32",
  });
}

if (!existsSync(plugin) || !existsSync(tsc)) {
  console.log(
    "host types not installed; skipping the type gate.\n" +
      `  node tools/typecheck.mjs --install   (installs into ${typesDir})`,
  );
  process.exit(0);
}

const shared = {
  target: "ES2022",
  module: "ESNext",
  moduleResolution: "Bundler",
  allowImportingTsExtensions: true,
  noEmit: true,
  strict: true,
  esModuleInterop: true,
  skipLibCheck: true,
  lib: ["ES2023"],
};

/** The server half, the CLI harness and the tests: node types plus the plugin API. */
const serverConfig = {
  compilerOptions: {
    ...shared,
    types: ["node"],
    baseUrl: typesDir.replace(/\\/g, "/"),
    paths: {
      "@opencode/plugin": ["./node_modules/@opencode/plugin/dist/promise/index.d.ts"],
      "@opencode/plugin/rpc": ["./node_modules/@opencode/plugin/dist/rpc.d.ts"],
    },
  },
  include: [`${root}/src/**/*.ts`, `${root}/bin/**/*.ts`, `${root}/test/**/*.ts`],
};

/**
 * The window half, against the GUI contract the app ships. Separate config because
 * it must *not* see node types: a GUI file importing `node:fs` has to be a type
 * error, not a runtime surprise (see the contract test).
 */
const guiConfig = {
  compilerOptions: {
    target: "ES2021",
    module: "Preserve",
    moduleResolution: "Bundler",
    noEmit: true,
    strict: true,
    esModuleInterop: true,
    skipLibCheck: true,
    lib: ["ES2023"],
    types: [],
    baseUrl: typesDir.replace(/\\/g, "/"),
    paths: {
      "@opencode/plugin": ["./node_modules/@opencode/plugin/gui-experimental/types/plugin.d.ts"],
      "@opencode/ui": ["./node_modules/@opencode/plugin/gui-experimental/types/ui.d.ts"],
    },
  },
  files: [join(plugin, "gui-experimental", "opencode.d.ts")],
  include: [`${root}/gui/**/*.ts`],
};

let failed = 0;
for (const [name, config] of [
  ["server", serverConfig],
  ["gui", guiConfig],
]) {
  const path = join(typesDir, `tsconfig.perun-${name}.json`);
  await writeFile(path, JSON.stringify(config, null, 2), "utf8");
  try {
    execFileSync(process.execPath, [tsc, "-p", path], { stdio: "pipe", encoding: "utf8" });
    console.log(`${name} half: typechecks clean`);
  } catch (error) {
    failed += 1;
    console.error(`${name} half: type errors\n${error.stdout ?? ""}${error.stderr ?? ""}`);
  }
}
process.exit(failed ? 1 : 0);
