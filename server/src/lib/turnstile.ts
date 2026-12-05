import { config } from "../config.js";

export async function verifyTurnstile(token?: string, ip?: string) {
  const secret = config.TURNSTILE_SECRET_KEY;
  if (!secret && config.NODE_ENV !== "production") return null;
  if (!secret) return { status: 503, error: "Turnstile is unavailable" };
  if (!token) return { status: 400, error: "Turnstile verification is required" };

  try {
    const body = new URLSearchParams({ secret, response: token });
    if (ip) body.set("remoteip", ip);
    const response = await fetch("https://challenges.cloudflare.com/turnstile/v0/siteverify", {
      method: "POST",
      body,
      signal: AbortSignal.timeout(5_000),
    });
    if (response.ok) {
      const result = await response.json() as { success?: boolean };
      return result.success === true ? null : { status: 403, error: "Turnstile verification failed" };
    }
  } catch {
    return { status: 503, error: "Turnstile is unavailable" };
  }
  return { status: 503, error: "Turnstile is unavailable" };
}
