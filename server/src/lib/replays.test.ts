import assert from "node:assert/strict";
import { mkdtempDisposable, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { config } from "../config.js";
import { readReplay, writeReplay } from "./replays.js";

test("replay storage is readable by its database key and keeps existing files intact", async (t) => {
  const { path: directory, remove } = await mkdtempDisposable(join(tmpdir(), "typeshift-replays-"));
  const original = config.replayStorageDir;
  config.replayStorageDir = directory;
  t.after(async () => {
    config.replayStorageDir = original;
    await remove();
  });

  const payload = { keys: ["a", "ø"] };
  const key = await writeReplay("public-id", payload);
  assert.equal(key, "shared/public-id.json");
  assert.equal(await readFile(join(directory, key), "utf8"), JSON.stringify(payload));
  assert.deepEqual(await readReplay(key), payload);
  await assert.rejects(writeReplay("public-id", {}), { code: "EEXIST" });
  await assert.rejects(readReplay("shared/../private.json"), /Invalid replay storage key/);
  assert.deepEqual(await readReplay(key), payload);
});
