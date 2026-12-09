// Separate control plane: never run Forge inside a Worker.
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/health" && request.method === "GET")
      return Response.json({service:"foldcraft-host", protocol:1, configured:!!env.FORGE_ORIGIN});
    const allowed = {"/v1/host/status":"GET","/v1/host/start":"POST","/v1/host/stop":"POST"};
    if (!Object.hasOwn(allowed,url.pathname)) return Response.json({error:"not_found"},{status:404});
    if (allowed[url.pathname] !== request.method) return Response.json({error:"method_not_allowed"},{status:405});
    const auth = request.headers.get("Authorization");
    if (!auth || !auth.startsWith("Bearer ")) return Response.json({error:"unauthorized"},{status:401});
    if (!env.FORGE_ORIGIN) return Response.json({error:"origin_not_configured"},{status:503});
    try {
      const origin = new URL(env.FORGE_ORIGIN);
      if (origin.protocol !== "https:" || origin.username || origin.password) throw Error("invalid origin");
      const headers = new Headers({Authorization:auth,Accept:"application/json"});
      if (env.CF_ACCESS_CLIENT_ID && env.CF_ACCESS_CLIENT_SECRET) {
        headers.set("CF-Access-Client-Id",env.CF_ACCESS_CLIENT_ID);
        headers.set("CF-Access-Client-Secret",env.CF_ACCESS_CLIENT_SECRET);
      }
      const response = await fetch(new URL(url.pathname,origin),{method:request.method,headers,redirect:"manual",signal:AbortSignal.timeout(10000)});
      if (response.status >= 300 && response.status < 400) return Response.json({error:"unexpected_redirect"},{status:502});
      return new Response(response.body,{status:response.status,headers:{"Content-Type":"application/json","Cache-Control":"no-store"}});
    } catch {
      return Response.json({error:"origin_unreachable"},{status:502});
    }
  }
};
