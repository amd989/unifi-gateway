# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

This is a Python 3 daemon that emulates a Ubiquiti UniFi gateway (Gateway Lite, `UXG`, by default; the USG, `UGW3`, is deprecated) to a UniFi Controller. It allows non-Ubiquiti routers (OpenWRT, OPNSense, pfSense, etc.) to report network stats to the UniFi Controller UI.

Inspired by [stephanlascar/unifi-gateway](https://github.com/stephanlascar/unifi-gateway) and [qvr/unifi-gateway](https://github.com/qvr/unifi-gateway).

## Running

```bash
# Install dependencies
pip install -r requirements.txt

# First-time adoption to controller
python unifi_gateway.py set-adopt -s http://your.controller/inform

# Run in foreground (for development/debugging)
python unifi_gateway.py run

# Run as background daemon (Linux only)
python unifi_gateway.py start

# Stop / restart daemon
python unifi_gateway.py stop
python unifi_gateway.py restart

# Docker
docker compose up -d
```

## Documentation

The README covers only what the project is, installation and a quick start. Everything else (setup guides, options, troubleshooting, protocol notes) is in the [wiki](https://github.com/amd989/unifi-gateway/wiki), a separate git repository: `https://github.com/amd989/unifi-gateway.wiki.git`. Document a new feature or option on its wiki page, and add new pages to `Home.md` and `_Sidebar.md`. Log messages, `docker-compose.opnsense.yml` and the sample configs link to wiki pages by name, so update them when renaming a page.

## Architecture

The codebase uses psutil for cross-platform data collection (Linux + FreeBSD). Tests live in `tests/` using pytest.

**Core modules:**

- `unifi_gateway.py` — Entry point and main loop. Subclasses `Daemon`, handles the inform loop (periodic POSTs to the controller), processes controller responses (`noop`, `setparam`, `reboot`, `cmd`, `upgrade`, `setdefault`). Manages adoption workflow and config persistence. Supports graceful shutdown via SIGTERM/SIGINT. Configurable via environment variables.
- `unifi_protocol.py` — Implements the UniFi inform binary protocol. Handles AES-CBC and AES-GCM encryption/decryption, zlib/snappy compression, and builds the JSON inform payload (partial for unadopted, complete for adopted devices). Uses `MASTER_KEY` for unadopted communication, then switches to device-specific authkey after adoption.
- `collectors/` — Platform-aware data collection package with class hierarchy:
  - `base.py` — `BaseCollector`: cross-platform logic via psutil (interface stats, IPs, MACs, CPU/mem, DHCP lease parsing for dnsmasq/ISC/KEA formats, DNS nameservers, latency, speedtest). Subclasses override `_get_default_gateway()` and `_get_neighbors_raw()`.
  - `linux.py` — `LinuxCollector`: `/proc/net/dev` multicast, `/sys/class/net/` MAC fallback, `/proc/net/route` gateway, `ip neigh` neighbor table.
  - `freebsd.py` — `FreeBSDCollector`: `netstat -rn` gateway, `arp -an` neighbor table.
  - `opnsense.py` — `OPNSenseCollector(FreeBSDCollector)`: OPNSense REST API integration (ARP, Netflow, config push).
  - `openwrt.py` — `OpenWRTCollector(LinuxCollector)`: ubus/LuCI RPC integration (leases, host hints, conntrack).
  - `pfsense.py` — `PfSenseCollector(FreeBSDCollector)`: pfSense API integration.
  - `remote.py` — shared base for collectors that read a router over its HTTP API from another host. `RemoteHttpClient` (HTTPS only unless `allow_http`, CA file or SHA-256 certificate pin, no cross-host redirects, fail-fast for the rest of a cycle after a connection error), `read_secret()` / `parse_key_file()` (env, config, `*_FILE`, OPNsense's `apikey.txt`), and `RemoteCollector(BaseCollector)`: registers the router's uptime/hostname with `tools.set_host_provider()`, retries MACs until the router answers, and sets `data['link_up']` (all down once data is older than `STALE_AFTER`). Tests: `tests/test_remote_collector.py`.
  - `opnsense_api.py` — `OPNsenseApiCollector(RemoteCollector)` (`platform = opnsense-api`): reads everything over the OPNsense REST API (`[opnsense]` section / `OPNSENSE_*` env vars) so it can run in a container without host networking. Optional `[opnsense] wireguard` (`wg1`, matched by port to the WireGuard servers in `provisioned/system_cfg`) fills `data['vpn']`, which the UXG inform sends as `vpn` (a plain list of `{id: /vpn/wireguard/servers/N, interface: wgsrvN, remotes: [...]}`) together with the `vpn/wireguard/servers` claim in `versionDetail`. Tests: `tests/test_opnsense_api_collector.py`, `tests/test_opnsense_wireguard.py`. Networks created in UniFi (bridges in `system_cfg`) are matched to OPNsense interfaces by subnet (`data['networks']`) and sent as extra `network_table` entries with their own `host_table`. Tests: `tests/test_opnsense_networks.py`. Optional `[opnsense] client_traffic` turns OPNsense's NetFlow totals (Network Insight, `FlowSourceAddrTotals`) into growing per-MAC counters (`data['client_traffic']`), sent as `rx_bytes` (download) / `tx_bytes` in the LAN port's `mac_table`. Flows are recorded late (up to NetFlow's active timeout), so totals are read over a moving 40-50 minute window and new bytes are released over 5 minutes. With a UniFi OS gateway connected, the controller takes live client speeds only from this table, also for WiFi clients (they show 0 bps without it); access points only add usage. Tests: `tests/test_opnsense_client_traffic.py`.
  - `routeros.py` — `RouterOSCollector(RemoteCollector)` (`platform = routeros`, never auto-detected): reads a MikroTik RouterOS 7 router over its REST API (`[routeros]` section / `ROUTEROS_*` env vars), read-only (GETs plus the `interface/ethernet/monitor` and `ping` commands, which RouterOS takes as POST). `/interface` is read once per cycle in `_refresh()`; addresses, leases and neighbors keep their last answer when a call fails; the default gateway comes from the `main` routing table only; uptime/hostname are the router's. Sample: `conf/unifi-gateway.routeros.sample.conf`. Tests: `tests/test_routeros_collector.py`.
  - `__init__.py` — `create_collector(config)` factory with auto-detection (`platform = auto | linux | opnsense | openwrt | pfsense | freebsd`; `opnsense-api` and `routeros` only when set).
- `datacollector.py` — Backward-compatibility shim, delegates to `collectors.create_collector()`.
- `provisioners/openwrt_dhcp.py` — Optional `[openwrt]` DHCP sync (off by default): on `setparam` → `system_cfg`, applies the controller's DHCP pool and IPv4 reservations (USG or udapi format) for one subnet to OpenWrt `/etc/config/dhcp` via one `uci batch`, touching only entries it marks `unifi_managed`. Wired in `UnifiGateway._handle_response`. Tests: `tests/test_openwrt_dhcp.py`.
- `tools.py` — Helper functions for building `if_table` and `network_table` structures that the controller expects, plus conversion utilities (MAC/IP string-to-array, netmask-to-CIDR, uptime via psutil).
- `tlv.py` — TLV (Type-Length-Value) encoding for UDP broadcast discovery messages.
- `daemon.py` — Generic Unix daemon class (double-fork, PID file management).

**Config:** `conf/unifi-gateway.conf` — INI format with `[global]`, `[gateway]`, and `[provisioned]` sections. The `ports` field maps emulated UniFi interface names (`eth0`/`eth1`/`eth2`) to real system interfaces via `realif`. Config is modified at runtime by controller responses and saved back. Optional keys: `hostname`, `dhcp_lease_file`, `dhcp_lease_format`, `ping_target`, `speedtest_file`, `platform`, `extra_inform` (JSON merged into the inform).

**UniFi OS gateway models:** `device` values not starting with `UGW` (e.g. `UXG` = Gateway Lite) make `_create_complete_inform` add `port_table` (built from `ports` with live counters) and `udapi_version.versionDetail` (`UDAPI_VERSION_DETAIL`). The controller then provisions udapi config instead of the USG config. See the wiki page [How It Works](https://github.com/amd989/unifi-gateway/wiki/How-It-Works).

**Environment variables:** `UNIFI_GW_CONFIG` (config path), `UNIFI_GW_LOG_LEVEL` (DEBUG/INFO/WARNING/ERROR), `UNIFI_GW_LOG_FILE` (log to file). `UNIFI_GW_<KEY>` overrides deployment keys (`ENV_CONFIG_KEYS` in `unifi_gateway.py`: platform, ports, lan_ip, lan_mac, …) via `apply_env_config()`, which also fills `CONFIG_DEFAULTS` so a container runs without a config file (`docker-compose.opnsense.yml`). Adoption state is never taken from the environment.

**Key protocol detail:** The inform packet format is `TNBU` magic + version + MAC + flags + IV + payload version + payload length + encrypted/compressed JSON payload. Flags indicate encryption type (CBC vs GCM) and compression (zlib vs snappy).

**Packaging:** Most platforms (Debian, RHEL, FreeBSD) ship a PyInstaller binary. OpenWRT packages (`pkg/openwrt/`) ship pure Python source instead, depending on `python3`, `python3-psutil`, and `python3-cryptodome` (PyCryptodome) from the OpenWRT feeds. This keeps `.ipk`/`.apk` packages tiny for flash-constrained devices. A wrapper at `/usr/bin/unifi-gateway` invokes the Python source at `/usr/lib/unifi-gateway/`. Both `opkg` (pre-25.12, a gzipped tar, not `ar`) and `apk` (25.12+, apk-tools 3 format via `apk mkpkg`) packages are built. `pkg/openwrt/test-install.sh` installs them on real OpenWRT images; CI and the release run it.

**Old package repository:** `amd989.github.io/unifi-gateway` (the `gh-pages` branch) got one last release, 0.5.2, whose packages switch the machine to packages.alejandro.md: `debian/postinst`, `pkg/freebsd/+POST_INSTALL`, and `Recommends: alejandro-md-release` in the rpm. Keep the branch and its Pages site up, and those steps in the packages, for machines that upgrade late. Nothing publishes there anymore; don't change its `Origin` (apt refuses that).

**Unhandled command log:** `conf/unhandled_commands.json` records controller operations we don't act on (unknown response types, commands, setparam keys, mgmt_cfg keys). This serves as a living TODO for missing features.

**Dynamic DNS is not worth reporting:** the controller accepts `ddns-status` (`{service: [{host_name, ip, status, mtime}]}`, matched to the Dynamic DNS entries created in UniFi), but the Network 10.6 web interface never displays it; only the old interface requested it (`stat/dynamicdns`). Reading it from OPNsense also needs a privilege that can return the DNS provider's password. Before adding a field to the inform, check that the current interface shows it.
