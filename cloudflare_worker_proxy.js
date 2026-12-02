/**
 * Free Cloudflare Worker Relay Proxy for Coraline Book Tracker.
 *
 * Deploy at https://dash.cloudflare.com -> Workers & Pages -> Create Worker,
 * optionally set Variable/Secret `PROXY_SECRET`, then add:
 *   CF_WORKER_PROXY_URL=https://<your-worker>.workers.dev
 *   CF_WORKER_SECRET=<your PROXY_SECRET>
 * to GitHub Actions Secrets so Azure datacenter IP blocks on EU sites can be relayed cleanly.
 */
export default {
  async fetch(request, env) {
    const urlObj = new URL(request.url);
    const targetUrl = urlObj.searchParams.get("url");

    if (!targetUrl) {
      return new Response("Coraline Tracker Relay OK. Pass ?url=https://...", { status: 200 });
    }

    if (env.PROXY_SECRET) {
      const provided = request.headers.get("X-Proxy-Secret");
      if (provided !== env.PROXY_SECRET) {
        return new Response("Forbidden", { status: 403 });
      }
    }

    const headers = new Headers();
    headers.set(
      "User-Agent",
      request.headers.get("User-Agent") ||
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15"
    );
    headers.set(
      "Accept",
      request.headers.get("Accept") || "text/html,application/xhtml+xml,application/json,*/*;q=0.8"
    );
    headers.set(
      "Accept-Language",
      request.headers.get("Accept-Language") || "ru-RU,ru;q=0.9,de-DE;q=0.8,pl-PL;q=0.7,en;q=0.6"
    );

    try {
      const response = await fetch(targetUrl, {
        method: "GET",
        headers,
        redirect: "follow",
      });

      const respHeaders = new Headers(response.headers);
      respHeaders.set("Access-Control-Allow-Origin", "*");
      return new Response(response.body, {
        status: response.status,
        headers: respHeaders,
      });
    } catch (err) {
      return new Response(JSON.stringify({ error: String(err) }), {
        status: 502,
        headers: { "Content-Type": "application/json" },
      });
    }
  },
};
