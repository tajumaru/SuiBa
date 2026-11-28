import { afterEach, expect, it } from "vitest";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import { DatabaseSync } from "node:sqlite";
import { initialize, verify } from "../docker/vps-data.mjs";

const folders: string[] = [];
afterEach(() => {
  for (const path of folders.splice(0)) rmSync(path, { recursive: true, force: true });
});

function fixture() {
  const folder = mkdtempSync(join(tmpdir(), "suiba-verify-"));
  folders.push(folder);
  const root = join(folder, "bot.sqlite");
  initialize(root, "NEW-PAPER-LEDGER");
  return { folder, root };
}

function diagnose(root: string) {
  const result = spawnSync(process.execPath, [
    "--import", "tsx", "docker/verify-diagnosis.mjs", root,
  ], { encoding: "utf8" });
  expect(result.status, result.stderr).toBe(0);
  expect(result.stdout.trimEnd().split("\n")).toHaveLength(1);
  return JSON.parse(result.stdout);
}

it("reports the verify token and up to 16 safe unknown DB names", () => {
  const { folder, root } = fixture();
  expect(diagnose(root)).toEqual({ error: null, name: null, unknown_files: [] });
  const safe = Array.from({ length: 18 }, (_, index) =>
    `orphan-${String(index).padStart(2, "0")}.sqlite`,
  );
  for (const name of [...safe, "bad name.sqlite", "a".repeat(122) + ".sqlite"]) {
    writeFileSync(join(folder, name), "");
  }
  expect(diagnose(root)).toEqual({
    error: "VPS_UNKNOWN_DATABASE",
    name: null,
    unknown_files: safe.slice(0, 16),
  });
});

it("withholds non-VPS exception details while still reporting unknown DB names", () => {
  const { folder, root } = fixture();
  rmSync(root + ".lifecycle.json");
  writeFileSync(join(folder, "orphan.sqlite"), "");
  expect(diagnose(root)).toEqual({ error: null, name: null, unknown_files: ["orphan.sqlite"] });
});

it.each([
  ["unsafe.sqlite", "unsafe.sqlite"],
  ["unsafe:extra.sqlite", null],
  ["a".repeat(122) + ".sqlite", null],
])("validates the filename in a colon-delimited error for %s", (entry, name) => {
  const { folder, root } = fixture();
  mkdirSync(join(folder, entry));
  expect(diagnose(root)).toEqual({
    error: "VPS_UNSAFE_BACKUP_ENTRY",
    name,
    unknown_files: name === null ? [] : [name],
  });
});

function dataHelper(root: string, ...args: string[]) {
  return spawnSync(process.execPath, ["--import", "tsx", "docker/vps-data.mjs", ...args], {
    encoding: "utf8",
    env: { ...process.env, DATABASE_PATH: root },
  });
}

it("verifies a running lifecycle only in the requested mode and records the run on closeout", () => {
  const { root } = fixture();
  const lifecycle = root + ".lifecycle.json";
  writeFileSync(lifecycle, JSON.stringify({ version: 1, mode: "PAPER", state: "running" }));
  expect(() => verify(root)).toThrow("VPS_UNCLEAN_SHUTDOWN");
  const partial = dataHelper(root, "verify-without-lifecycle");
  expect(partial.status, partial.stderr).toBe(0);
  const runId = "a".repeat(32);
  const record = dataHelper(root, "crash-closeout", runId);
  expect(record.status, record.stderr).toBe(0);
  expect(JSON.parse(readFileSync(lifecycle, "utf8"))).toMatchObject({
    mode: "PAPER",
    state: "clean",
    bootId: `crash-closeout:${runId}`,
  });
  expect(() => verify(root)).not.toThrow();
});

it.each([
  ["runtime row", "UPDATE bot_runtime_state SET json = '{\"running\":true}' WHERE key = 'runtime'", "VPS_RUNTIME_NOT_STOPPED"],
  ["integrity", "CREATE TABLE parent (id INTEGER PRIMARY KEY); CREATE TABLE child (id INTEGER REFERENCES parent(id)); INSERT INTO child VALUES (1)", "VPS_INTEGRITY_FAILED"],
])("refuses to record a clean lifecycle when the %s check fails", (_case, sql, error) => {
  const { root } = fixture();
  const lifecycle = root + ".lifecycle.json";
  const running = JSON.stringify({ version: 1, mode: "PAPER", state: "running" });
  writeFileSync(lifecycle, running);
  const db = new DatabaseSync(root, { enableForeignKeyConstraints: false });
  try {
    db.exec(sql);
  } finally {
    db.close();
  }
  expect(() => verify(root, { excludeLifecycle: true })).toThrow(error);
  const record = dataHelper(root, "crash-closeout", "a".repeat(32));
  expect(record.status).toBe(1);
  expect(record.stderr).toContain(error);
  expect(readFileSync(lifecycle, "utf8")).toBe(running);
});
