# Security policy

## Reporting a vulnerability
Please **don't open a public issue** for security problems. Use GitHub's private reporting:
**Security → Report a vulnerability** on this repository. You'll get a reply as soon as possible,
and a fix or mitigation will be published with credit (unless you prefer otherwise).

## What's in scope
- Ways to call the MCP endpoint without the token, or to learn the token
- Ways to make the server read or write files outside its data folder, or run commands
  (the `maintenance` tool only runs a fixed allow-list of actions)
- Leaking cookies, tokens or other secrets through tool output, logs or errors
- Denial of service that bypasses the rate limit or the time budget

## Hardening tips for operators
- Treat the connector URL (`/<token>/mcp`) like a password. To rotate the token, delete `token` from
  `config.json` (or change `REEL_TOKEN`) and restart, then update the URL in Claude.
- Keep the server bound to `127.0.0.1` and publish it only through an HTTPS tunnel or reverse proxy.
- Use a secondary Instagram account for the cookies, and keep `rate_limit_per_hour` modest.
- Keep yt-dlp up to date (`maintenance(update_ytdlp)`).
