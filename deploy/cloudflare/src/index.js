import { DurableObject } from "cloudflare:workers";

// Everything the server answers. Other paths (mostly bots) are refused here
// so they don't wake the container, which is what costs money.
const PATHS = /^\/(mcp|authorize|token|register|login|\.well-known\/oauth-[\w/-]+)$/;

// Settings passed through to the container when they are set on the Worker.
const PASSED_THROUGH = [
  "CM365_OAUTH_SECRET",
  "CM365_OAUTH_ALLOWED_USERS",
  "CM365_OAUTH_REDIRECT_URIS",
  "CM365_BASE_URL",
  "CM365_MATCH_TYPE",
];

const PORT = 8080;
const CLIENT_IP_HEADER = "X-CM365-Client-IP";
const SLEEP_AFTER_MS = 10 * 60 * 1000;
const START_TIMEOUT_MS = 30 * 1000;

export class McpServer extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    if (ctx.container.running) {
      // This object restarted while its container kept going.
      ctx.blockConcurrencyWhile(() =>
        ctx.container.setInactivityTimeout(SLEEP_AFTER_MS),
      );
    }
  }

  async fetch(request) {
    const url = new URL(request.url);
    // Requests that arrive together share one start.
    this.starting ??= this.ensureStarted(url.origin).finally(() => {
      this.starting = undefined;
    });
    await this.starting;

    url.protocol = "http:";
    url.host = "container";
    const forwarded = new Request(url, request);
    // Always overwritten, so visitors can't fake it. Used to limit sign-ins.
    forwarded.headers.set(
      CLIENT_IP_HEADER,
      request.headers.get("CF-Connecting-IP") ?? "",
    );
    return this.ctx.container.getTcpPort(PORT).fetch(forwarded);
  }

  async ensureStarted(origin) {
    const { container } = this.ctx;
    if (container.running && this.ready) return;
    this.ready = false;
    await this.stopIfOutdated();

    const env = await this.containerEnv(origin);
    const deadline = Date.now() + START_TIMEOUT_MS;
    while (Date.now() < deadline) {
      try {
        // Checked on every pass, so a failed start is tried again.
        if (!container.running) await this.start(env);
        const response = await container
          .getTcpPort(PORT)
          .fetch("http://container/.well-known/oauth-authorization-server", {
            signal: AbortSignal.timeout(2000),
          });
        await response.body?.cancel();
        if (response.ok) {
          this.ready = true;
          return;
        }
      } catch {
        // Not listening yet.
      }
      await scheduler.wait(100);
    }
    throw new Error("The MCP server did not start in time");
  }

  // Deploying restarts this object (within 5 minutes if it is in use) but not
  // its container, which would keep running the old image and settings for as
  // long as requests keep coming.
  async stopIfOutdated() {
    const { container, storage } = this.ctx;
    const version = this.env.VERSION.id;
    if (container.running && (await storage.get("version")) !== version) {
      console.log("Replacing the container after a deployment");
      await container.destroy();
    }
    await storage.put("version", version);
  }

  async start(env) {
    const { container } = this.ctx;
    container.start({
      image: container.images.base,
      instance: "basic",
      enableInternet: true,
      env,
    });
    this.ctx.waitUntil(
      container.monitor().then(
        () => console.log("Container stopped"),
        (error) => console.error("Container failed:", error),
      ),
    );
    await container.setInactivityTimeout(SLEEP_AFTER_MS);
  }

  async containerEnv(origin) {
    const vars = {
      PORT: String(PORT),
      TZ: this.env.TIMEZONE || "Europe/London",
      // Cloudflare only routes this Worker's own hostnames here, so the
      // request's origin can be trusted.
      CM365_PUBLIC_URL: this.env.CM365_PUBLIC_URL || origin,
      CM365_OAUTH_SECRET: await this.oauthSecret(),
      CM365_CLIENT_IP_HEADER: CLIENT_IP_HEADER,
    };
    for (const name of PASSED_THROUGH) {
      if (this.env[name]) vars[name] = this.env[name];
    }
    return vars;
  }

  // The key that protects sign-ins. It has to survive the container going to
  // sleep, so it lives in this object's own storage. Setting
  // CM365_OAUTH_SECRET on the Worker overrides it.
  async oauthSecret() {
    let secret = await this.ctx.storage.get("oauthSecret");
    if (!secret) {
      const bytes = crypto.getRandomValues(new Uint8Array(32));
      secret = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
      await this.ctx.storage.put("oauthSecret", secret);
    }
    return secret;
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (!PATHS.test(url.pathname)) {
      return new Response("Not found\n", { status: 404 });
    }
    if (url.protocol === "http:" && url.hostname.endsWith(".workers.dev")) {
      url.protocol = "https:";
      return Response.redirect(url.href, 308);
    }
    // A GET opens a stream for messages the server starts itself. This server
    // never does, and an idle stream would keep the container running.
    // Requests without a token go through, to get the 401 that starts sign-in.
    if (
      url.pathname === "/mcp" &&
      request.method === "GET" &&
      request.headers.has("Authorization")
    ) {
      return new Response(null, { status: 405, headers: { Allow: "POST" } });
    }
    try {
      return await env.MCP_SERVER.getByName("server").fetch(request);
    } catch (error) {
      console.error("Request failed:", error);
      return new Response("The server is starting. Please try again.\n", {
        status: 503,
        headers: { "Retry-After": "5" },
      });
    }
  },
};
