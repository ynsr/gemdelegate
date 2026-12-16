# Public HTTPS Tunnels for GemBridge

`GemBridge` runs locally on `127.0.0.1:8787`. Because Google's Gemini Web backend connects to your MCP endpoint from Google infrastructure over public HTTPS, `GemBridge` requires a public HTTPS ingress URL pointing to `127.0.0.1:8787`.

> **Security requirement:** Any public endpoint exposing `GemBridge` MUST enforce OAuth 2.1 authentication (handled by `GemBridge` itself). Never expose unauthenticated local repo or stdio MCP tools to the public internet, and never commit real hostnames, tailnet names, tokens, or account emails.

## Comparison of Ingress Options (A–F)

| Option | Setup Effort | TLS | Works Behind CGNAT | Static URL | Key Tradeoffs | Fit |
| --- | --- | --- | --- | --- | --- | --- |
| **A. Tailscale Funnel (Default)** | Low | Automatic | Yes | Yes | Ties URL to Tailscale tailnet host; requires Funnel ACL enabled | **Default** |
| **B. Cloudflare Tunnel (`cloudflared`)** | Medium | Automatic | Yes | Yes | Requires domain on Cloudflare; Access/WAF rules must not block Google OAuth/MCP calls | Good alternative |
| **C. ngrok Reserved Domain** | Low | Automatic | Yes | Paid only | Free tier rotates random URLs, breaking OAuth connector registration | Quick testing (paid for static) |
| **D. VPS Reverse Proxy (Caddy/nginx)** | High | Automatic (ACME) | Yes (via tunnel) | Yes | Requires maintaining a VPS + WireGuard / Tailscale / `ssh -R` backhaul | Full control |
| **E. Private-only VPN** | N/A | N/A | N/A | No | **Cannot work alone:** Google's servers cannot reach private/RFC1918/tailnet-only IPs | Unsupported alone |
| **F. Router Port-Forward + DDNS** | Medium | Manual (ACME) | No | With DDNS | Exposes home/office IP, fails behind CGNAT, requires router & cert maintenance | Not recommended |

---

## A. Tailscale Funnel (Default)

Tailscale Funnel exposes local port `8787` over HTTPS with automatic Let's Encrypt certificates and zero open router ports.

1. Enable Funnel in your tailnet ACL policy for your node.
2. Start `GemBridge` on `127.0.0.1:8787`.
3. Expose the local port in the background:

```bash
tailscale funnel --bg 8787
tailscale funnel status
```

Your MCP endpoint URL will follow the form:

```text
https://<your-host>.<your-tailnet>.ts.net/mcp
```

Use only your own placeholder/node hostname in local configs; never store or commit real tailnet hostnames in repositories.

---

## B. Cloudflare Tunnel (`cloudflared`)

Cloudflare Tunnel creates an outbound-only connection from your machine to Cloudflare's edge and routes a custom subdomain to `http://127.0.0.1:8787`.

1. Install `cloudflared` and authenticate with a zone managed by Cloudflare DNS.
2. Create a named tunnel and route `<your-mcp-subdomain>.<your-domain>` to `http://127.0.0.1:8787`.
3. Run the tunnel:

```bash
cloudflared tunnel run <your-tunnel-name>
```

**Caveats:**
- If you attach Cloudflare Access or WAF rules to the hostname, ensure Gemini Web's server-to-server OAuth 2.1 and MCP `POST`/`GET` requests are not intercepted by interactive browser challenges or bot-fight pages.
- Keep `GemBridge`'s built-in OAuth 2.1 enabled as the authoritative auth layer.

---

## C. ngrok Reserved Domain

`ngrok` can forward a static reserved domain to `127.0.0.1:8787` without router changes:

```bash
ngrok http --url=<your-reserved-domain>.ngrok.app 8787
```

**Caveats:**
- Ephemeral free-tier URLs change on restart, which breaks Gemini Web's saved MCP connector URL and OAuth client registrations. Use a reserved static domain if running `ngrok` regularly.

---

## D. VPS Reverse Proxy (Caddy / nginx over WireGuard, Tailscale, or `ssh -R`)

If you already operate a public VPS with a static IP and domain, terminate TLS on the VPS and backhaul traffic to `127.0.0.1:8787` over an encrypted tunnel (WireGuard, private Tailscale, or `ssh -R 8787:127.0.0.1:8787`).

Example Caddy site block on the VPS (assuming backhaul bound to `127.0.0.1:8787` on the VPS):

```caddyfile
<your-mcp-host>.<your-domain> {
    reverse_proxy 127.0.0.1:8787
}
```

**Tradeoffs:**
- Full control over DNS, TLS, IP allowlists, and rate limiting.
- Highest operational overhead (VPS patching, tunnel keepalive/autossh, reverse-proxy timeouts for streaming MCP calls).

---

## E. Private-only VPN (Why It Cannot Work Alone)

A private-only VPN (WireGuard without a public ingress node, Tailscale Serve without Funnel, OpenVPN, or LAN-only addresses) **cannot work by itself** for Gemini Web MCP integration.

- Your local browser talks to `gemini.google.com`, which runs on Google's servers.
- When Gemini calls `@Gembridge` tools (`gmd__report_task_progress`, `gmd__report_task_done`, or workspace tools), **Google's servers** initiate the HTTPS requests to your MCP URL.
- Private tailnet/RFC1918 addresses are unreachable from Google's infrastructure unless paired with a public ingress proxy (Options A–D).

---

## F. Router Port-Forward + Dynamic DNS (DDNS)

Port-forwarding TCP `443` on a home/office router through a reverse proxy to `127.0.0.1:8787` with DDNS avoids third-party tunnel providers, but carries significant drawbacks:

- **CGNAT incompatibility:** Many residential ISPs and mobile/carrier networks use CGNAT, preventing inbound port forwarding altogether.
- **Home IP exposure:** DNS records point directly to your residential/office IP address.
- **Manual TLS/proxy setup:** You must run and maintain a TLS-terminating reverse proxy (e.g., Caddy/nginx + ACME) on port `443` and keep firewall rules tight.
- **Auth requirement:** Never forward port `8787` directly without TLS and `GemBridge`'s OAuth 2.1 enforcement.
