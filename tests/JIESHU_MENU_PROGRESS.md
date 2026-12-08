# jieshu Chinese menu development

- Baseline c7b6bd9. First integrated release bc68ec5 was deployed by its immutable Git commit to both authorized test servers.
- Debian 13 VPS: fresh VLESS application state, menu requested one domain, default node name retained. Pinned enrollment command replayed from a subsequent SSH session.
- Debian 12 NAT: fresh wg-exit application state. Standard two-command flow reached the actual NAT egress. Repeated NAT enrollment returned the identical completion command. Repeated VPS finish rechecked health.
- With a second live WireGuard identity in a network namespace on the authorized VPS, the same NAT allocated a unique address without restarting wg-exit. Both peers handshook and confirmed actual NAT egress.
- VLESS daily statistics, VLESS abuse audit, WG-NAT node creation tool and portbw installed on the VPS. SOCKS5 and daily statistics installed on the NAT.
- First lab pass found stale WireGuard test state from earlier experiments. Archived it and added preflight for overlapping interfaces. Also hardened resumable NAT initialization and prevent a package-managed 3proxy default daemon from starting during fresh combination install.
- Pending: menu operations, actual interruption/retry, unchanged-version handling, and recheck the revised release. No production deployment.
