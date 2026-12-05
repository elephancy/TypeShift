import { readFile } from "node:fs/promises";
import { pool } from "./pool.js";

export async function migrateDatabase(): Promise<void> {
  const sql = await readFile(new URL("../../schema.sql", import.meta.url), "utf8");
  await pool.query("SELECT pg_advisory_xact_lock(615442019); " + sql);
}
