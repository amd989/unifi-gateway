# UniFi Gateway Emulator  [![Build & Release](https://github.com/amd989/unifi-gateway/actions/workflows/release.yml/badge.svg)](https://github.com/amd989/unifi-gateway/actions/workflows/release.yml)

A Python 3 daemon that emulates a Ubiquiti UniFi gateway (a Gateway Lite, `UXG`) to a UniFi Controller. This allows non-Ubiquiti routers (OpenWRT, OPNSense, pfSense, or any Linux/FreeBSD router) to appear in the UniFi Controller UI and report network statistics.

## How It Works

The daemon runs alongside your non-Ubiquiti router and periodically sends "inform" packets to your UniFi Controller — the same binary protocol that real UniFi devices use. The controller sees a Gateway Lite and displays its stats (interfaces, traffic, connected clients, routes, etc.) in the dashboard.

Your UniFi APs, switches, and other devices continue connecting to the controller normally. This project fills the "gateway" slot so the controller has a complete view of your network topology.

```
┌──────────────────┐     inform (HTTP POST)     ┌───────────────────┐
│  This Daemon     │ ─────────────────────────► │  UniFi Controller │
│  (emulates UXG)  │                            │                   │
└────────┬─────────┘                            │  Sees complete    │
         │ reads stats from                     │  network topology │
┌────────▼─────────┐                            │                   │
│  Your Router     │     UniFi APs/Switches ──► │                   │
│  (OPNSense/etc)  │     also inform normally   └───────────────────┘
└──────────────────┘
```

## Requirements

- A running UniFi Controller (self-hosted or Cloud Key)
- Network access from the daemon to the controller's `/inform` endpoint

## Installation

There are two ways to run it:

- **On the router**, from a package. Follow the steps below.
- **On another machine, in Docker**, reading OPNsense over its REST API. Nothing is installed on the router. Follow
  [OPNsense with Docker](https://github.com/amd989/unifi-gateway/wiki/OPNsense-with-Docker). MikroTik routers work the
  same way over RouterOS's REST API: see [MikroTik RouterOS](https://github.com/amd989/unifi-gateway/wiki/MikroTik-RouterOS).

On Debian 12/13, RHEL, Rocky or Fedora:

```bash
curl -fsSL https://packages.alejandro.md/setup.sh | sudo sh
sudo apt install unifi-gateway    # or: sudo dnf install unifi-gateway
```

On FreeBSD, OPNSense or pfSense, as root:

```bash
fetch -qo - https://packages.alejandro.md/setup.sh | sh
pkg install unifi-gateway
```

On OpenWRT:

```bash
wget -qO - https://packages.alejandro.md/setup.sh | sh
apk add unifi-gateway             # before 25.12: opkg install unifi-gateway
```

The [Installation](https://github.com/amd989/unifi-gateway/wiki/Installation) page covers Ubuntu, standalone binaries, running from source, updating, and
moving from the old package repository. To run a container on the router itself, see [Docker](https://github.com/amd989/unifi-gateway/wiki/Docker).

## Quick Start

1. Edit `/etc/unifi-gateway/unifi-gateway.conf` (`/usr/local/etc/unifi-gateway/unifi-gateway.conf` on FreeBSD, OPNSense
   and pfSense). Set `realif` to your real interface names, and your router's LAN IP and MAC:

   ```ini
   [gateway]
   # eth0 = LAN and eth1 = WAN are the Gateway Lite's ports: only change realif
   ports = [ { "ifname": "eth0", "name": "LAN", "type": "lan", "realif": "br-lan" }, { "ifname": "eth1", "name": "WAN", "type": "wan", "realif": "eth0" } ]
   lan_ip = 192.168.1.1
   lan_mac = aa:bb:cc:dd:ee:ff
   ```

2. Announce it to the controller, with the config path from step 1. Leave out `sudo` if you're already root:

   ```bash
   sudo env UNIFI_GW_CONFIG=/etc/unifi-gateway/unifi-gateway.conf unifi-gateway set-adopt -s http://your-controller:8080/inform
   ```

3. In the UniFi Controller, find the new Gateway Lite and click **Adopt**. Then run the command from step 2 again.
4. Start the service:

   | Platform | Start |
   |---|---|
   | Debian, RHEL, Rocky, Fedora | `sudo systemctl start unifi-gateway` |
   | FreeBSD, OPNSense, pfSense | `service unifi_gateway start` |
   | OpenWRT | `/etc/init.d/unifi-gateway start` |

[Getting Started](https://github.com/amd989/unifi-gateway/wiki/Getting-Started) has the details, with interface and DHCP settings for each platform.

## Documentation

The full documentation is in the [wiki](https://github.com/amd989/unifi-gateway/wiki):

| Topic | Page |
|---|---|
| Deploy with Docker against OPNsense | [OPNsense with Docker](https://github.com/amd989/unifi-gateway/wiki/OPNsense-with-Docker) |
| Show VLANs, WireGuard users and client traffic from OPNsense | [OPNsense Networks, VPN and Traffic](https://github.com/amd989/unifi-gateway/wiki/OPNsense-Networks-VPN-and-Traffic) |
| OPNsense endpoints, privileges and options | [OPNsense API Reference](https://github.com/amd989/unifi-gateway/wiki/OPNsense-API-Reference) |
| Apply the controller's DHCP settings to OpenWrt | [OpenWrt DHCP Sync](https://github.com/amd989/unifi-gateway/wiki/OpenWrt-DHCP-Sync) |
| Environment variables and config file | [Configuration Reference](https://github.com/amd989/unifi-gateway/wiki/Configuration-Reference) |
| Choosing the emulated model, moving from the USG to the Gateway Lite | [Emulated Model](https://github.com/amd989/unifi-gateway/wiki/Emulated-Model) |
| Something doesn't work | [Troubleshooting](https://github.com/amd989/unifi-gateway/wiki/Troubleshooting) |
| WAN listed twice after replacing a USG | [Duplicate WAN Network](https://github.com/amd989/unifi-gateway/wiki/Duplicate-WAN-Network) |
| How the Gateway Lite emulation works, code overview | [How It Works](https://github.com/amd989/unifi-gateway/wiki/How-It-Works) |

## License

MIT — see [LICENSE](LICENSE).

## Acknowledgments

This project builds upon and was inspired by:

- [stephanlascar/unifi-gateway](https://github.com/stephanlascar/unifi-gateway) — original UniFi Gateway emulator
- [qvr/unifi-gateway](https://github.com/qvr/unifi-gateway) — Python 3 port, FreeBSD support, AES-GCM encryption

Protocol documentation:

- [jk-5/unifi-inform-protocol](https://github.com/jk-5/unifi-inform-protocol)
- [fxkr/unifi-protocol-reverse-engineering](https://github.com/fxkr/unifi-protocol-reverse-engineering)
