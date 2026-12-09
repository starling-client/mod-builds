# Fold Craft — Host Forge (experimental)

Reuses the existing mod-builds repository and Cloudflare architecture, without modifying Starling's compiler or deploying over its Worker.

- `worker/forge-host.js`: HTTPS control gateway, separate Worker name via `worker/wrangler.forge.toml`.
- `forge-host/`: Rust controller for one preinstalled Forge Java server. It does not implement Minecraft itself. The original Starling compiler is untouched.
- API: GET /health; authenticated GET /v1/host/status, POST /v1/host/start, POST /v1/host/stop.
- The status reports the process state, not Minecraft readiness. No arbitrary commands, uploads or automatic VM provisioning.

## Required deployment

Use a Linux host/container with persistent disk, Java 8 for Forge 1.15.2, installed server and matching mods. Accept the Minecraft EULA yourself if appropriate. Set FORGE_DIR, FORGE_JAR, FORGE_JAVA, FORGE_HEAP_MIB and FORGE_HOST_TOKEN in the host service environment. A random administrator token must be stored privately and entered by the authorized user, never bundled in an APK or committed. Run the Rust controller from forge-host using Cargo on the host. Run it under a dedicated non-root service user, and preserve its lifetime with a service manager. This initial controller does not recover ownership of an existing process after restart.

Expose its loopback HTTP API only via an authenticated HTTPS origin (for example Cloudflare Tunnel with Access service authentication). Configure FORGE_ORIGIN as a Worker secret and optional CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET as secrets. Deploy the separate Worker using the existing project's Wrangler configuration convention. Game traffic needs its own TCP route (Spectrum or direct DNS to the server); HTTPS control is not a Minecraft game connection.

The previous 512 MiB limit was for Starling's build infrastructure, not suitable as an assumed Forge heap. Default here is 3072 MiB Java heap, subject to actual host sizing. Never run a persistent game server on GitHub Actions. No paid resource has been created and no deployment or live game validation has been performed.

Launcher integration pending: authenticated session/token input, display API errors, confirmation for stop, and connection to actual game endpoint. Start/stop only one configured server. 
