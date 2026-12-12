# Stack layout

Marshal is a single stack: ingest, search/MCP, and the native review UI on one host.

| Role | Surface | Default URL |
|------|---------|-------------|
| MCP for Cowork / Computer | Marshal | `http://<host>:7340/mcp` |
| Case review UI | Marshal web app | `http://<host>:7340/` |
| File open / download | Marshal | `http://<host>:7340/files/…` · `/view/…` |
| Health / APIs | Marshal | `http://<host>:7340/health` · `/api/…` |

Human browse, case overview, document categories, and the document viewer live in this repo (`web/app.html`). Specialized defense viewers (for example a synced bodycam timeline) should also be served from Marshal, not a separate review product.

Every request needs the Marshal access token (`marshal token`; see the README's Security section). Still keep the port off the public internet; prefer Tailscale or a Cloudflare Tunnel. Optional helpers: [`tools/networking/`](../tools/networking/README.md).
