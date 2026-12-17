# Marshal Pull (Claude Desktop extension)

Claude Desktop chat can't write files to your computer, and opening Marshal's download links
in a browser stops at a Save As dialog. This extension adds one local tool, `save_files`: Claude
passes it the `raw_url` links from Marshal's `get_file_link`, and the files are saved straight
into a folder you choose, as `<download folder>/<case>/<original path>`.

## Install

1. Build the bundle (a zip with `manifest.json` at the top): `./build.sh` → `marshal-pull.mcpb`.
2. Copy it to the computer running Claude Desktop and double-click it (or Settings → Extensions →
   Install extension).
3. Fill in the settings:
   - **Marshal server URL**, e.g. `https://mcp.yourdomain.com`
   - **Marshal access token** (`marshal token` on the Marshal host)
   - **Cloudflare Access service token** ID and secret, only if Marshal is behind Cloudflare
     Access (Zero Trust → Access → Service credentials; then allow it with a *Service Auth*
     policy on the web-UI application, not on the `/mcp` one)
   - **Download folder**

Claude Desktop stores the token fields in the operating system's credential store.

## Security

- Credentials go only to the configured server, and only over HTTPS. Links on any other host,
  or not under `/files/`, are refused, and redirects are not followed.
- Discovery file names are untrusted: every path part is cleaned for Windows and macOS, `..` is
  refused, and the result must stay inside the download folder.
- Files are written to a temporary name, checked (size, and Marshal's SHA-256 when it has one),
  then renamed. Existing files are never overwritten; a different file with the same name is
  saved as `name (1).ext`.
- Behind Cloudflare Access, each download needs both the service token (to pass Cloudflare) and
  the Marshal token (to pass Marshal).
