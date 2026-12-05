import { cpSync } from "node:fs";

const standalone = new URL("../.next/standalone/client/", import.meta.url);

cpSync(new URL("../public/", import.meta.url), new URL("public/", standalone), { recursive: true });
cpSync(new URL("../.next/static/", import.meta.url), new URL(".next/static/", standalone), { recursive: true });
