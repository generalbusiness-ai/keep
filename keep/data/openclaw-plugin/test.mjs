/**
 * Exercise the shipped TypeScript using the same locked compiler as build.mjs.
 * Only the OpenClaw runtime and synchronous Keep startup probes are stubbed.
 */
import { build } from "esbuild";
import { createRequire } from "node:module";
import { mkdtempSync, rmdirSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";

const bundle = await build({
  entryPoints: ["src/index.test.ts"],
  bundle: true,
  write: false,
  platform: "node",
  format: "cjs",
  plugins: [{
    name: "local-plugin-fixture",
    setup(build) {
      build.onResolve({ filter: /^openclaw\/plugin-sdk\/core$/ }, () => (
        { path: "core", namespace: "fixture" }
      ));
      build.onResolve({ filter: /^child_process$/ }, ({ importer }) => {
        if (importer === path.resolve("src/index.ts")) {
          return { path: "startup", namespace: "fixture" };
        }
      });
      build.onLoad({ filter: /.*/, namespace: "fixture" }, ({ path }) => ({
        contents: path === "core"
          ? "export function delegateCompactionToRuntime() {}"
          : `export function execFileSync(cmd, args) {
              if (cmd !== 'keep' || args[0] !== 'config') throw Error('unexpected startup command');
              return args[1] === 'max_inline_length' ? '2000' : 'local';
            }`,
      }));
    },
  }],
});

// Run inside Node's test process so assertion failures set the exit code.
const directory = mkdtempSync(path.join(tmpdir(), "keep-plugin-test-"));
const filename = path.join(directory, "tests.cjs");
try {
  writeFileSync(filename, bundle.outputFiles[0].contents);
  createRequire(import.meta.url)(filename);
} finally {
  unlinkSync(filename);
  rmdirSync(directory);
}
