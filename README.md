# kerch.cloud

## Machines

| | crowclub | slat | blackveil |
| :--- | :--- | :--- | :--- |
| **Role** | Edge (public) | Primary (stateful) | Stateless |
| **Hardware** | Hostinger VPS (KVM), Mumbai | Acer Nitro 5 AN515-45 laptop | Desktop PC |
| **CPU** | AMD EPYC 9354P, 1 vCPU | AMD Ryzen 5 5600H, 6 cores / 12 threads | Intel Pentium G630, 2 cores @ 2.7 GHz |
| **RAM** | 4 GB | 16 GB | 12 GB |
| **Storage** | 50 GB virtual disk | 1 TB Crucial BX500 SATA SSD (system), 256 GB WD SN530 NVMe | 500 GB Seagate Barracuda HDD |
| **GPU** | none | NVIDIA GTX 1650 Mobile, AMD Radeon Vega (integrated) | Intel HD Graphics (integrated) |
| **OS** | Debian 13 | Debian 13 | Debian 13 |

## Hostnames

| Kind | Name | DNS | Served by |
| :--- | :--- | :--- | :--- |
| Private (tailnet only) | `<svc>.p.kerch.cloud` | `*.p` → `100.74.243.115` (slat's Tailscale IP) | slat Traefik, entrypoint `private` (:443, Let's Encrypt wildcard via DNS-01) |
| Public (internet) | `<svc>.kerch.cloud` | `@` and `*` → crowclub's public IP | crowclub Traefik (:443, Let's Encrypt HTTP-01), forwarded to slat's entrypoint `public` (:8080) |

A service can be private only, or both (e.g. `karakeep.p.kerch.cloud` and
`karakeep.kerch.cloud`). Nothing is public by default.

Traffic paths:

- Private: tailnet device → `slat:443` (`private`) → container.
- Public: internet → `crowclub:443` → over the tailnet, plain HTTP inside
  WireGuard → `slat:8080` (`public`) → container. slat trusts crowclub's
  `X-Forwarded-*` headers, so apps see the real client IP.

Services on blackveil are routed through slat's Traefik
(`stacks/slat/traefik/dynamic/blackveil.yaml`), so they follow the same scheme.

Every router on slat must set its entrypoints. A router without one is
attached to both, and a private service would then answer on the public
entrypoint too.

To publish a service on the internet:

1. On slat, add a second router `<svc>-public` with
   ``Host(`<svc>.${DOMAIN}`)`` on entrypoint `public`, without TLS.
2. Add the same hostname to the `home-public` router in
   `stacks/crowclub/traefik/dynamic/home.yaml`.

### Tailscale ACL

The edge must reach home on as little as possible:

- `tag:edge` → `tag:server`: port `8080` only (slat's public entrypoint),
- plus `3552` for the Arcane agent, until the agent connects through Traefik.

The edge has no access to slat's `private` entrypoint (:443).
