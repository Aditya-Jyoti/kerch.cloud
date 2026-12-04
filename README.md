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

## Tailscale ACL

Besides the edge → slat:8080 rule, the tailnet policy must allow
**blackveil → slat tcp/11434** (Ollama, used by `stacks/blackveil/brain`).
