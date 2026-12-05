import { constants } from "node:fs";
import { access, mkdir, open, readFile, rm } from "node:fs/promises";
import { resolve } from "node:path";
import type { PoolClient } from "pg";
import { config } from "../config.js";
import { pool } from "../db/pool.js";

function replayPath(key: string) {
  if (!/^shared\/[A-Za-z0-9_-]{1,80}\.json$/.test(key)) throw new Error("Invalid replay storage key");
  return resolve(config.replayStorageDir, key);
}

export async function ensureReplayStorage() {
  const directory = resolve(config.replayStorageDir, "shared");
  await mkdir(directory, { recursive: true, mode: 0o750 });
  await access(directory, constants.W_OK);
}

export async function writeReplay(id: string, replay: Record<string, unknown>) {
  const key = `shared/${id}.json`;
  const path = replayPath(key);
  await ensureReplayStorage();
  const file = await open(path, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL, 0o600);
  try {
    try {
      await file.writeFile(JSON.stringify(replay), "utf8");
      await file.sync();
    } finally {
      await file.close();
    }
  } catch (error) {
    await rm(path, { force: true });
    throw error;
  }
  return key;
}

export async function readReplay(key: string): Promise<Record<string, unknown>> {
  return JSON.parse(await readFile(replayPath(key), "utf8")) as Record<string, unknown>;
}

export async function queueReplayDeletions(client: PoolClient, accountId: string) {
  await client.query(
    `WITH removed AS (
       DELETE FROM shared_replays WHERE account_id = $1 RETURNING replay_key
     )
     INSERT INTO replay_file_deletions (replay_key)
     SELECT replay_key FROM removed WHERE replay_key IS NOT NULL
     ON CONFLICT DO NOTHING`,
    [accountId],
  );
}

export async function deleteQueuedReplayFiles() {
  const result = await pool.query<{ replay_key: string }>(
    "SELECT replay_key FROM replay_file_deletions ORDER BY replay_key LIMIT 100",
  );
  for (const { replay_key } of result.rows) {
    await rm(replayPath(replay_key), { force: true });
    await pool.query("DELETE FROM replay_file_deletions WHERE replay_key = $1", [replay_key]);
  }
}
