const forwardedHeaders = [
  "accept",
  "authorization",
  "content-type",
  "origin",
  "user-agent",
  "x-account-token",
  "x-bot-seed-token",
  "x-metrics-token",
];

async function proxy(request: Request): Promise<Response> {
  const incoming = new URL(request.url);
  const target = new URL(process.env.API_ORIGIN || "http://127.0.0.1:4000");
  target.pathname = incoming.pathname;
  target.search = incoming.search;

  const headers = new Headers();
  for (const name of forwardedHeaders) {
    const value = request.headers.get(name);
    if (value !== null) headers.set(name, value);
  }

  try {
    const options = {
      method: request.method,
      headers,
      body: request.body,
      duplex: "half" as const,
      redirect: "manual" as const,
      cache: "no-store" as const,
      signal: AbortSignal.any([request.signal, AbortSignal.timeout(30_000)]),
    };
    const upstream = await fetch(target, options);
    const responseHeaders = new Headers(upstream.headers);
    for (const name of ["connection", "content-encoding", "content-length", "keep-alive", "transfer-encoding"]) {
      responseHeaders.delete(name);
    }
    return new Response(upstream.body, { status: upstream.status, headers: responseHeaders });
  } catch {
    return Response.json({ error: "API unavailable" }, { status: 502 });
  }
}

export {
  proxy as GET,
  proxy as HEAD,
  proxy as POST,
  proxy as PUT,
  proxy as DELETE,
  proxy as PATCH,
  proxy as OPTIONS,
};
