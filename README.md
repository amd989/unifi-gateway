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

Packages are served from [packages.alejandro.md](https://packages.alejandro.md/index.html). One setup script detects your package manager
and adds the repository.

> **Installed from `amd989.github.io/unifi-gateway`?** On Debian, RHEL/Rocky/Fedora and FreeBSD, a normal upgrade
> brings you to the current version and switches you to the new repository. On OpenWRT, run the setup script below.

### Debian (apt)

Debian 12 (bookworm) and 13 (trixie), on amd64, arm64 and armhf:

```bash
curl -fsSL https://packages.alejandro.md/setup.sh | sudo sh
sudo apt install unifi-gateway
```

On other releases, Ubuntu included, download the `.deb` from [Releases](https://github.com/amd989/unifi-gateway/releases).

### RHEL / Rocky / Fedora (dnf)

```bash
curl -fsSL https://packages.alejandro.md/setup.sh | sudo sh
sudo dnf install unifi-gateway
```

### FreeBSD / OPNSense / pfSense (pkg)

As root:

```bash
fetch -qo - https://packages.alejandro.md/setup.sh | sh
pkg install unifi-gateway
```

The FreeBSD repository isn't signed, so `pkg` can't verify its packages.

### OpenWRT

Use 0.5.2 or newer: `opkg` and `apk` reject the packages of earlier releases. They ship pure Python source and take
`python3`, `python3-psutil` and `python3-cryptodome` from the OpenWRT feeds, which keeps the package itself tiny.

```bash
wget -qO - https://packages.alejandro.md/setup.sh | sh

# OpenWRT 25.12+ (apk)
apk add unifi-gateway

# OpenWRT pre-25.12 (opkg)
opkg install unifi-gateway
```

### Docker

```bash
docker pull ghcr.io/amd989/unifi-gateway:latest
docker compose up -d
```

See the [Docker section](#docker) below for details. To run in Docker on a separate machine against an OPNsense
router (no install on the router), see [Deploy with Docker against OPNsense](#deploy-with-docker-against-opnsense-no-install-on-the-router).

### Standalone Binaries

Pre-built binaries are also available from [Releases](https://github.com/amd989/unifi-gateway/releases) if you prefer manual installation.

| Platform | Binary |
|---|---|
| Linux x86_64 | `unifi-gateway-linux-amd64` |
| Linux ARM64 | `unifi-gateway-linux-arm64` |
| Linux ARMv7 | `unifi-gateway-linux-armhf` |
| FreeBSD x86_64 | `unifi-gateway-freebsd-amd64` |

### From Source

```bash
pip install -r requirements.txt
```

## Quick Start

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure

Copy the sample config and edit it:

```bash
cp conf/unifi-gateway.sample.conf conf/unifi-gateway.conf
```

Edit `conf/unifi-gateway.conf`:

```ini
[gateway]
# Map the Gateway Lite's ports to your real system interfaces: eth0 = LAN, eth1 = WAN
ports = [ { "ifname": "eth0", "name": "LAN", "type": "lan", "realif": "br-lan" }, { "ifname": "eth1", "name": "WAN", "type": "wan", "realif": "eth0" } ]

# Your LAN-side IP and MAC (how the controller identifies this device)
lan_ip = 192.168.1.1
lan_mac = aa:bb:cc:dd:ee:ff
```

The `realif` values must match your actual system interface names (check with `ip link` on Linux or `ifconfig` on FreeBSD).
`ifname` is the emulated port, so it stays `eth0` for the LAN and `eth1` for the WAN whatever your interfaces are called.
An existing USG setup (`device = UGW3`) has them the other way round: `eth0` is the WAN and `eth1` the LAN.

### 3. Adopt to controller

```bash
python unifi_gateway.py set-adopt -s http://your-controller:8080/inform
```

The first run sends a discovery inform. Go to the UniFi Controller UI, find the new Gateway Lite, and click **Adopt**. Then run `set-adopt` again to complete the handshake:

```bash
python unifi_gateway.py set-adopt -s http://your-controller:8080/inform
```

### 4. Run

```bash
# Foreground (recommended for initial testing)
python unifi_gateway.py run

# Background daemon (Linux only)
python unifi_gateway.py start

# Stop / restart
python unifi_gateway.py stop
python unifi_gateway.py restart
```

## Platform Setup

### OpenWRT

The daemon works with OpenWRT's default dnsmasq DHCP server. Typical interface mapping:

```ini
ports = [ { "ifname": "eth0", "name": "LAN", "type": "lan", "realif": "br-lan" }, { "ifname": "eth1", "name": "WAN", "type": "wan", "realif": "eth0" } ]
```

DHCP leases are auto-detected at `/tmp/dhcp.leases`.

### OPNSense (FreeBSD)

The daemon auto-detects FreeBSD and uses `arp -an` for the neighbor table, `netstat -rn` for routing. It supports KEA DHCP (OPNSense's default DHCP server) with auto-detection of the lease file at `/var/db/kea/kea-leases4.csv`.

Typical interface mapping (check your interfaces with `ifconfig`):

```ini
ports = [ { "ifname": "eth0", "name": "LAN", "type": "lan", "realif": "vmx1" }, { "ifname": "eth1", "name": "WAN", "type": "wan", "realif": "vmx0" } ]
dhcp_lease_file = /var/db/kea/kea-leases4.csv
dhcp_lease_format = kea
```

Recommended setup using a Python virtual environment:

```bash
python3 -m venv /opt/unifi-gateway/venv
/opt/unifi-gateway/venv/bin/pip install -r requirements.txt
/opt/unifi-gateway/venv/bin/python unifi_gateway.py set-adopt -s http://your-controller:8080/inform
/opt/unifi-gateway/venv/bin/python unifi_gateway.py run
```

### OPNsense, remotely via the REST API

To run the emulator in Docker on another machine and read OPNsense over its API instead of installing it
on the router, see [Deploy with Docker against OPNsense](#deploy-with-docker-against-opnsense-no-install-on-the-router).

### MikroTik RouterOS, remotely via the REST API

RouterOS can't run the daemon itself, so `platform = routeros` runs it on another host (or in a container) and reads
everything from the router's REST API (RouterOS 7.1+). The router keeps doing all routing: the collector only reads,
and controller-pushed config is recorded, never applied to the router.

**1. A read-only user**, allowed only from the daemon host:

```
/user group add name=unifi-gw-ro policy=read,api,rest-api,test,!web,!local,!telnet,!ssh,!ftp,!reboot,!write,!policy,!password,!sniff,!sensitive,!romon,!winbox
/user add name=unifi-gw group=unifi-gw-ro address=<daemon-host-ip>/32 password=<password>
```

`test` is only for `/rest/ping` (WAN latency and loss are measured from the router itself). RouterOS logs every REST
login under the `account` topic; you can send that topic to its own memory action to keep the main log readable.

**2. HTTPS for the API** (`www-ssl`). Plain `http://` (`www`) sends the password in the clear and is refused unless
you set `allow_http = true`. A self-signed certificate is fine when you pin it:

```
/certificate add name=rest-api common-name=192.168.88.1 subject-alt-name=IP:192.168.88.1 key-usage=digital-signature,key-encipherment,tls-server
/certificate sign rest-api
/ip service set www-ssl certificate=rest-api address=<daemon-host-ip>/32 disabled=no
```

Its SHA-256 fingerprint, for `cert_sha256`:

```bash
openssl s_client -connect 192.168.88.1:443 </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256
```

**3. Configure**:

```ini
[gateway]
platform = routeros
ping_target = 1.1.1.1
# realif = RouterOS interface names. "speed" (Mb/s) is optional; without it ethernet ports report the negotiated rate.
ports = [ { "ifname": "eth0", "name": "LAN", "type": "lan", "realif": "bridge" },
          { "ifname": "eth1", "name": "WAN", "type": "wan", "realif": "ether1" } ]

[routeros]
url = https://192.168.88.1
username = unifi-gw
password_file = /run/secrets/routeros-pw
# the self-signed certificate's fingerprint, from step 2
cert_sha256 = AB:CD:...
```

Keep comments on their own lines: the config file doesn't support them after a value. In Docker, use the environment
variables instead:

| `[routeros]` key | Env | Default | Description |
|---|---|---|---|
| `url` | `ROUTEROS_URL` | *(required)* | e.g. `https://192.168.88.1` |
| `username` | `ROUTEROS_USERNAME` | *(required)* | The user from step 1 |
| `password` / `password_file` | `ROUTEROS_PASSWORD` / `ROUTEROS_PASSWORD_FILE` | *(one is required)* | The password, or a file that contains it |
| `cert_sha256` | `ROUTEROS_CERT_SHA256` | | Fingerprint of the router's certificate: trust exactly that one |
| `verify_ssl` | `ROUTEROS_VERIFY_SSL` | `true` | `true`, `false`, or a path to a CA/cert file. Ignored when `cert_sha256` is set |
| `allow_http` | `ROUTEROS_ALLOW_HTTP` | `false` | Accept an `http://` URL, only for a link that is otherwise protected |
| `timeout` | `ROUTEROS_TIMEOUT` | `10` | Seconds per request |
| `latency_source` | `ROUTEROS_LATENCY_SOURCE` | `router` | `router` pings from the router, `host` from the daemon's host |
| `nameservers` | `ROUTEROS_NAMESERVERS` | *(the router's, else its LAN IP)* | Comma-separated |

For a PPPoE WAN, use the PPPoE interface as `realif` and add `"mac"` to that port (the MAC of the ethernet port under
it), because PPPoE interfaces don't have one. The router pings `1.1.1.1` unless `ping_target` is set.

`lan_ip` and `lan_mac` default to the first LAN port's address and MAC once the router answers, so the controller's
topology shows the router as the gateway. Uptime and hostname are the router's (`/system/resource`,
`/system/identity`), not the daemon host's.

Collected per cycle (interfaces are read once and shared): per-port counters and rates, MACs, link state (`running`),
addresses, the WAN default gateway from the **main** routing table only (a VPN table's default route is ignored), bound
DHCP leases and ARP neighbors (the last answer is kept if a call fails), CPU and memory. Negotiated link rates
(`/interface/ethernet/monitor`) are read every minute and DNS servers and hostname hourly. Tested with an RB5009
(RouterOS 7.25) emulated as a Gateway Lite on UniFi Network 10.6 and 11.1.

### pfSense (FreeBSD)

Same as OPNSense but uses ISC dhcpd instead of KEA:

```ini
dhcp_lease_file = /var/dhcpd/var/db/dhcpd.leases
dhcp_lease_format = isc
```

### Generic Linux (Debian, Ubuntu, etc.)

Works out of the box. Uses `/proc/net/dev` for multicast counters, `/proc/net/route` for default gateway, and `/etc/resolv.conf` for nameservers.

## Deploy with Docker against OPNsense (no install on the router)

With `platform = opnsense-api` the emulator reads everything from the OPNsense REST API, so it runs in
a container on any Docker host (NAS, home server, VM, Raspberry Pi, Dokploy) instead of on the router. It only
makes outbound HTTP(S) calls, to the OPNsense API and to the controller's `/inform`, so it needs
**no host networking and no open ports**.

```
 Docker host                      OPNsense                    UniFi Network controller
 unifi-gateway  ──HTTPS GET /api/*──▶  web GUI / API
 container      ──HTTP POST /inform────────────────────────▶  shows a Gateway Lite
```

What you need:

- A Docker host with Compose v2, or a platform like Dokploy or Portainer, that can reach the OPNsense web GUI (its LAN address, e.g. `https://192.168.1.1`) and the controller's inform port (usually `8080`).
- A current OPNsense release. This was developed against the 26.x API; older releases may lack some endpoints (Dnsmasq DHCP leases, for example, only exist since Dnsmasq became a DHCP server). The endpoints used are listed under [OPNsense API reference](#opnsense-api-reference).
- A UniFi Network controller, self-hosted or on a UniFi OS console, with **no real UniFi gateway** adopted on the same site.

**Already running the emulator on the router?** Both would report as the same gateway (they use the LAN's MAC), so
retire the old one first:

1. In the controller, remove (**forget**) the gateway, while the old emulator is still running if possible.
2. Uninstall the old emulator, on OPNsense with `service unifi_gateway stop` and then `pkg delete unifi-gateway`. Only
   disabling the service isn't enough: installing or upgrading the package enables it again. If you run it from source,
   remove whatever starts it.
3. Follow the steps below and adopt the new gateway. If the old one was a USG, also check for a
   [duplicate WAN network](#duplicate-wan-network-after-switching-models).

### 1. Create an API user in OPNsense

1. **System → Access → Users → Add**. Name it, for example, `unifi-gateway`, set a long random password (it is never used to sign in), and save.
2. Edit the user, open **Effective Privileges → Edit**, and add:
   **Status: Interfaces**, **System: Gateways**, **Diagnostics: ARP Table**, **Lobby: Dashboard**,
   **Diagnostics: System Activity**, and the one for your DHCP server: **Services: DHCP: Kea(v4)**
   *or* **Services: Dnsmasq DNS/DHCP: Settings**. Save.
3. Under **API keys**, click **+**. Your browser downloads `apikey.txt`, which contains `key=` and `secret=`. Keep it safe: OPNsense won't show the secret again.

OPNsense privileges are per page, not read-only. The Kea and Gateways privileges also allow changes through
the API, so treat the key like a password. The emulator itself only makes GET requests.

### 2. The compose file

Everything is configured through environment variables, so this one file is the whole deployment. There's no
config file to copy over, and the adoption state goes in a named volume. It's the same as
[`docker-compose.opnsense.yml`](docker-compose.opnsense.yml) in this repo:

```yaml
services:
  unifi-gateway:
    image: ${UNIFI_GW_IMAGE:-ghcr.io/amd989/unifi-gateway:latest}
    # always fetch the newest :latest on (re)deploy instead of reusing the image already on the host
    pull_policy: always
    restart: unless-stopped
    environment:
      # OPNsense API (System > Access > Users > API keys)
      OPNSENSE_API_URL: ${OPNSENSE_API_URL:?OPNSENSE_API_URL is required}
      # Either the apikey.txt OPNsense downloaded, mounted below (preferred: keeps the secret out of the
      # environment), or the key and secret themselves
      OPNSENSE_API_KEY_FILE: ${OPNSENSE_API_KEY_FILE:-}
      OPNSENSE_API_KEY: ${OPNSENSE_API_KEY:-}
      OPNSENSE_API_SECRET: ${OPNSENSE_API_SECRET:-}
      # OPNsense's self-signed certificate: pin its SHA-256 fingerprint (README, step 3)
      OPNSENSE_CERT_SHA256: ${OPNSENSE_CERT_SHA256:-}
      OPNSENSE_VERIFY_SSL: ${OPNSENSE_VERIFY_SSL:-true}
      OPNSENSE_DHCP_BACKEND: ${OPNSENSE_DHCP_BACKEND:-auto}
      OPNSENSE_WAN_GATEWAY: ${OPNSENSE_WAN_GATEWAY:-}
      # Show WireGuard users in UniFi: the OPNsense device, e.g. wg1 (README)
      OPNSENSE_WIREGUARD: ${OPNSENSE_WIREGUARD:-}
      # Show each client's traffic in UniFi: needs NetFlow on OPNsense (README)
      OPNSENSE_CLIENT_TRAFFIC: ${OPNSENSE_CLIENT_TRAFFIC:-}
      # Controller inform URL: the container adopts itself once you click Adopt in the controller
      UNIFI_ADOPT_URL: ${UNIFI_ADOPT_URL:?UNIFI_ADOPT_URL is required}
      # Emulated model: uxg = Gateway Lite (default), usg = UniFi Security Gateway (deprecated).
      # Changing it on an adopted device means adopting again (README, "Choosing the emulated model").
      UNIFI_GW_MODEL: ${UNIFI_GW_MODEL:-}
      UNIFI_GW_DEVICE: ${UNIFI_GW_DEVICE:-}
      UNIFI_GW_DEVICE_DISPLAY: ${UNIFI_GW_DEVICE_DISPLAY:-}
      UNIFI_GW_FIRMWARE: ${UNIFI_GW_FIRMWARE:-}
      # Emulated ports. Default: uxg eth0=LAN (lan), eth1=WAN (wan); usg eth0=WAN, eth1=LAN.
      # lan_ip/lan_mac default to OPNsense's first LAN port.
      UNIFI_GW_PLATFORM: opnsense-api
      UNIFI_GW_PORTS: ${UNIFI_GW_PORTS:-}
      UNIFI_GW_LAN_IP: ${UNIFI_GW_LAN_IP:-}
      UNIFI_GW_LAN_MAC: ${UNIFI_GW_LAN_MAC:-}
      UNIFI_GW_HOSTNAME: ${UNIFI_GW_HOSTNAME:-}
      # Shown as the ISP of the WAN (Gateway Lite only)
      UNIFI_GW_ISP_NAME: ${UNIFI_GW_ISP_NAME:-}
      UNIFI_GW_LOG_LEVEL: ${UNIFI_GW_LOG_LEVEL:-INFO}
      # Adoption state (device key) is written here: keep this volume
      UNIFI_GW_CONFIG: /data/unifi-gateway.conf
    volumes:
      - unifi-gateway-data:/data
      # The API key file (set OPNSENSE_API_KEY_FILE=/run/secrets/opnsense-apikey.txt).
      # Dokploy: add it as a file mount and mount it from ../files instead of ./
      # - ./apikey.txt:/run/secrets/opnsense-apikey.txt:ro
      # Optional, instead of OPNSENSE_CERT_SHA256: verify against the exported certificate
      # (set OPNSENSE_VERIFY_SSL=/certs/opnsense.pem)
      # - ./opnsense.pem:/certs/opnsense.pem:ro

volumes:
  unifi-gateway-data:
```

### 3. The environment variables

Only the URLs, the API key and the certificate fingerprint are needed. This is the content for Dokploy's
**Environment** tab or a `.env` file next to the compose file:

```bash
OPNSENSE_API_URL=https://192.168.1.1
# the apikey.txt from step 1, mounted read-only (uncomment its line under volumes: in the compose file)
OPNSENSE_API_KEY_FILE=/run/secrets/opnsense-apikey.txt
OPNSENSE_CERT_SHA256=<fingerprint, see the certificate note below>
UNIFI_ADOPT_URL=http://192.168.1.10:8080/inform

# Optional
# OPNSENSE_API_KEY=<key>             # instead of OPNSENSE_API_KEY_FILE, with OPNSENSE_API_SECRET=<secret>
# UNIFI_GW_MODEL=usg                 # emulate a USG (deprecated) instead of a Gateway Lite, see below
# OPNSENSE_DHCP_BACKEND=kea          # auto (default), kea, dnsmasq, isc, none
# OPNSENSE_WAN_GATEWAY=WAN_DHCP      # gateway name whose latency is reported
# OPNSENSE_WIREGUARD=wg1             # show WireGuard users in UniFi, see below
# OPNSENSE_CLIENT_TRAFFIC=true       # show each client's traffic in UniFi, see below
# UNIFI_GW_ISP_NAME="Your ISP"       # label shown for the WAN in UniFi
# UNIFI_GW_PORTS='[{"ifname":"eth0","name":"LAN","type":"lan","realif":"opt1"},{"ifname":"eth1","name":"WAN","type":"wan","realif":"wan"}]'
# UNIFI_GW_LAN_MAC=aa:bb:cc:dd:ee:ff # default: read from OPNsense's first LAN port
# UNIFI_GW_IMAGE=ghcr.io/amd989/unifi-gateway:X.Y.Z   # pin a release
# UNIFI_GW_LOG_LEVEL=DEBUG
```

- **Inform URL:** `http://<controller-ip>:8080/inform`, for both a self-hosted Network application and a UniFi OS console.
- **Ports:** by default WAN is OPNsense's `wan` interface and LAN is `lan`. To use other interfaces, set
  `UNIFI_GW_PORTS` and wrap the JSON in single quotes. `realif` is the device (`igc0`, `vlan01`) or identifier
  (`wan`, `lan`, `opt1`) shown in **Interfaces → Overview**; `ifname` is the UniFi side: `eth0` is the Gateway Lite's
  LAN and `eth1` its WAN. VLANs and other LANs don't need a port, see
  [Showing other OPNsense networks](#showing-other-opnsense-networks-vlans-dmz-in-unifi).
- **LAN IP and MAC:** if you don't set them, they're read from OPNsense's first LAN port at start. The controller
  identifies the gateway by that MAC.
- **HTTPS certificate:** OPNsense's web GUI uses a self-signed certificate by default, which fails the default
  `OPNSENSE_VERIFY_SSL=true`. Pin it instead: from the Docker host, run

  ```bash
  openssl s_client -connect 192.168.1.1:443 </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256
  ```

  and set `OPNSENSE_CERT_SHA256` to the fingerprint it prints (the whole line, or just the hex, colons or not). The emulator then talks only to a
  server with exactly that certificate, checked before the API key is sent, and the IP in the URL doesn't have to
  match the certificate. Replace it when the certificate changes (the log says `does not match the pinned
  SHA-256 fingerprint`). Alternatives: export the certificate (**System → Trust → Certificates**), mount it and set
  `OPNSENSE_VERIFY_SSL=/certs/opnsense.pem` (the host in the URL must then match it), or `OPNSENSE_VERIFY_SSL=false`,
  which logs a warning because anyone between the Docker host and the router could read the key.
- **Plain HTTP** (`http://` in `OPNSENSE_API_URL`) is refused, since the key would cross the network unencrypted.
  Set `OPNSENSE_ALLOW_HTTP=true` only if that link is protected some other way.
- **Redirects** to another host or port are refused rather than followed, so the key is never sent to a second
  server. If the log says `refused redirect`, put the final address in `OPNSENSE_API_URL`.
- Any `[opnsense]` option from the [reference](#opnsense-api-reference) that isn't in the compose file can be
  added as an extra line under `environment:`.

#### Choosing the emulated model

`UNIFI_GW_MODEL` picks the hardware the controller sees:

| `UNIFI_GW_MODEL` | Shows up as | Notes |
|---|---|---|
| `uxg` (or `gateway-lite`) *(default)* | Gateway Lite (`UXG`) | UniFi OS gateway, provisioned in the newer "udapi" format. See [How the Gateway Lite emulation works](#how-the-gateway-lite-emulation-works) |
| `usg` *(deprecated)* | UniFi Security Gateway (`UGW3`) | USG config format. UniFi Network 10.6 is the last release line that supports the USG, and this mode will be removed in a later release |

The default only applies to new installs. A deployment already set up as a USG stays one, and logs a deprecation
warning at start, until you [move it](#moving-from-the-usg-to-the-gateway-lite).

The preset sets the device, its display name, a starting firmware version and the default port layout. The
Gateway Lite numbers its ports the other way round: eth0 = LAN, eth1 = WAN. If you set `UNIFI_GW_PORTS` yourself,
follow that layout. A firmware version the controller upgrades the device to is kept across restarts.
`UNIFI_GW_DEVICE`, `UNIFI_GW_DEVICE_DISPLAY` and `UNIFI_GW_FIRMWARE` override the preset, for example to match the
version your controller lists as current, so it doesn't show an Update button. Other model codes are untested.

##### Moving from the USG to the Gateway Lite

The controller can't change an adopted device's model, so the USG has to be removed and the Gateway Lite adopted:

1. In the controller, remove (**forget**) the gateway: open the device, and in its settings choose Forget. Do this
   while the emulator is running, so it receives the reset.
2. Delete the `unifi-gateway-data` volume (Dokploy: the service's volumes; Compose: `docker compose down -v`).
3. Set `UNIFI_GW_MODEL=uxg` (or remove it, if it was `usg`) and deploy again.
4. Adopt the new Gateway Lite in the controller (step 5).
5. Check that the controller didn't create a [second WAN network](#duplicate-wan-network-after-switching-models).

Without Docker: stop the daemon after step 1, set `device`, `device_display`, `firmware` and `ports` as in
[How the Gateway Lite emulation works](#how-the-gateway-lite-emulation-works) (the WAN moves from `eth0` to `eth1`),
set `is_adopted = False`, remove `key` from `[gateway]` and everything under `[provisioned]`, then adopt again.

Network settings such as DHCP ranges are stored in the controller, not in the gateway.

##### Duplicate WAN network after switching models

Removing the USG can leave its WAN network ("Internet 1") behind, and adopting the Gateway Lite then creates a second
one in the same WAN group. It doesn't always happen: some controllers reuse the existing WAN. Look in
**Settings → Internet**. With one WAN there's nothing to do. With a duplicate, the gateway still works and reports data, but:

| Seen with | What you see |
|---|---|
| UniFi Network 10.1.89, self-hosted in Docker | the Internet page lists the same WAN twice, as if load balanced |
| UniFi Network 10.6.109 on UniFi OS Server | the dashboard shows nothing about the gateway and the Internet page is missing: `/proxy/network/v2/api/site/default/aggregated-dashboard` and `.../wan/enriched-configuration` return HTTP 500, and `.../wan/load-balancing/status` lists "Internet 1" twice |

The controller refuses to delete or edit either network (`api.err.NoDelete`, `api.err.NoEdit`), so the old one has to be
removed in its database. Download a controller backup first (Settings → Control Plane → Backups). Your APs and switches
keep working while the controller restarts.

**Docker, with the `linuxserver/unifi-network-application` image and a separate MongoDB container.** Save this as
`unifi-wan.sh` on the Docker host. It reads the database address from the controller's own settings:

<details>
<summary><code>unifi-wan.sh</code></summary>

```sh
#!/bin/sh
# check: list the controller's WAN networks, change nothing
# fix:   back up, stop the controller, remove the WAN a deleted USG left, start the controller
set -eu
CTRL=${CTRL:-unifi-network-application} DB=${DB:-unifi-db}
URI=$(docker exec "$CTRL" sed -n 's/^db\.mongo\.uri=//p' /config/data/system.properties |
  sed -e 's/\\//g' -e 's#@[^@/?]*/#@127.0.0.1:27017/#')
[ -n "$URI" ] || { echo "no database address found in $CTRL"; exit 1; }
run() { docker exec -i "$DB" mongosh "$URI" --quiet --file /dev/stdin; }
check() {
  run <<'JS'
const w = db.networkconf.find({purpose: "wan"}).toArray();
print(w.length + " WAN network(s)");
w.forEach(n => print("-", n.name, "|", n.wan_networkgroup, "| made for", n.routing_table_id ? "the Gateway Lite" : "the old USG"));
JS
}
case "${1:-check}" in
check) check ;;
fix)
  OUT="unifi-before-wan-fix-$(date +%Y%m%d-%H%M%S).gz"
  (umask 077; docker exec "$DB" mongodump --uri="$URI" --quiet --archive --gzip > "$OUT")
  [ -s "$OUT" ] || { echo "backup failed, nothing changed"; exit 1; }
  echo "backup: $OUT"
  trap 'docker start "$CTRL" >/dev/null && echo "controller started"' EXIT
  docker stop -t 60 "$CTRL" >/dev/null && echo "controller stopped"
  run <<'JS'
const w = db.networkconf.find({purpose: "wan", wan_networkgroup: "WAN"}).toArray();
const old = w.filter(n => !n.routing_table_id), cur = w.filter(n => n.routing_table_id);
if (old.length === 1 && cur.length === 1 && String(old[0].site_id) === String(cur[0].site_id))
  print("removed: " + db.networkconf.deleteOne({_id: old[0]._id}).deletedCount);
else
  print("nothing changed: expected 1 old and 1 new WAN, found " + old.length + " and " + cur.length);
JS
  check ;;
*) echo "usage: $0 check|fix"; exit 1 ;;
esac
```

</details>

```bash
sh unifi-wan.sh check   # lists the WAN networks, changes nothing
sh unifi-wan.sh fix     # backs up the database, stops the controller, removes the old WAN, starts the controller
```

If your containers have other names than `unifi-network-application` and `unifi-db`, put them in front:
`CTRL=<controller> DB=<mongodb> sh unifi-wan.sh check`. `fix` only deletes something when it finds exactly one old and
one new WAN. The backup it writes (`unifi-before-wan-fix-*.gz`) contains the controller's settings, so keep it private.

**UniFi OS Server.** On its host:

```bash
cd /
sudo -u uosserver podman exec -it uosserver mongo --port 27117 ace    # or mongosh
```

```js
db.networkconf.find({purpose: "wan"}, {name: 1, wan_networkgroup: 1, routing_table_id: 1})
// two entries in the same wan_networkgroup: the old one (created when the USG was adopted) has no
// routing_table_id, the Gateway Lite's has one. Delete only the old one:
db.networkconf.deleteOne({_id: ObjectId("<id of the old entry>")})
```

Then restart UniFi OS Server (`sudo -u uosserver podman restart uosserver`).

Restoring a controller backup from before the first adoption and adopting again also works, but loses all later
controller changes.

#### Checking the API key

To check the key before deploying, from the Docker host:

```bash
curl -sS -u "<key>:<secret>" https://192.168.1.1/api/diagnostics/system/system_time
# {"uptime":"3 days, 04:12:33",...}   401 = wrong key/secret, 403 = missing privilege
```

Add `-k` if the certificate isn't set up yet.

### 4. Deploy

**Dokploy**

1. In a project, **Create Service → Compose**. As the source, either paste the compose file above (*Raw*), or
   connect this GitHub repository and set **Compose Path** to `./docker-compose.opnsense.yml`.
   The default, `./docker-compose.yml`, is the on-router setup (host networking, local interfaces) and won't
   work here: its log shows `Using platform collector: linux`.
2. In the service's **Environment** tab, paste the variables from step 3 and save.
3. Click **Deploy** and open **Logs**. Continue with step 5.

The service doesn't need a domain or published ports. Dokploy keeps the `unifi-gateway-data` volume across
redeploys.

**Plain Docker Compose** (Portainer stacks work the same way)

```bash
mkdir unifi-gateway && cd unifi-gateway
# save the compose file above as docker-compose.yml, the variables as .env
chmod 600 .env
docker compose up -d && docker compose logs -f
```

### 5. Adopt in the controller

Adoption runs on its own:

1. The container announces itself and logs `Waiting for you to click Adopt in the controller`. It keeps running
   and checks again every 10 seconds.
2. In the controller, a new gateway (a Gateway Lite, or a USG if you chose that) appears as *Pending Adoption*. Click **Adopt**.
3. Within about 10 seconds the log shows `setparam received, device now adopted` and
   `Device adopted, starting inform loop`. The device key is saved in the `unifi-gateway-data` volume.

You can leave `UNIFI_ADOPT_URL` set: once the device is adopted it's ignored.

### 6. Check that it works

A healthy start looks like this:

```
INFO : unifi-gateway build 0468dd5, emulating UXG (Gateway Lite), firmware 6.0.17.36539
INFO : Using platform collector: opnsense-api
INFO : Using OPNsense DHCP backend: kea
INFO : lan_mac not set, using the OPNsense lan MAC aa:bb:cc:dd:ee:ff
INFO : Device adopted, starting inform loop (interval=10s)
```

The informs themselves only show at `UNIFI_GW_LOG_LEVEL=DEBUG`. In the controller, the gateway should show
WAN IP, throughput, latency and clients within a minute.

| Symptom | Cause |
|---|---|
| Gateway Lite adopted and reporting, but the Internet page lists the WAN twice, or there's no Internet page and the dashboard shows nothing about the gateway | a [duplicate WAN network](#duplicate-wan-network-after-switching-models) left over from a USG |
| uptime, traffic or client statistics still empty right after adopting | the controller writes its statistics with a delay: the first ones take about 10 to 15 minutes |
| still shows as a USG after setting `UNIFI_GW_MODEL=uxg` | check the first log line, `unifi-gateway build <sha>, emulating …`. If it says `UGW3` or doesn't appear, the old image or compose file is still in use: redeploy (or update a pasted compose file). If it says `UXG`, the controller still has the adopted USG record for this MAC: forget it and delete the volume (see [Choosing the emulated model](#choosing-the-emulated-model)) |
| the WAN1 panel shows your LAN IP and MAC, or the log warns `The WAN port is eth0, but the controller expects …` | the port layout doesn't match the model: the USG expects the WAN on `eth0`, the Gateway Lite on `eth1`. The default layouts follow `UNIFI_GW_MODEL` by themselves; if you set `UNIFI_GW_PORTS`, put the WAN on the port the model expects |
| `Using platform collector: linux`, then `No [gateway] ports configured` | Dokploy deployed `./docker-compose.yml` instead of `./docker-compose.opnsense.yml`: fix the Compose Path (step 4) |
| deploy fails: `required variable … is missing a value` | `OPNSENSE_API_URL` or `UNIFI_ADOPT_URL` isn't set (step 3) |
| `HTTP 401 - check api_key/api_secret` | wrong key or secret |
| `HTTP 403 - the API user lacks the privilege` | add the privilege for the endpoint named in the log (step 1) |
| `CERTIFICATE_VERIFY_FAILED` / hostname mismatch | see the certificate note in step 3 |
| `does not match the pinned SHA-256 fingerprint` | OPNsense's certificate changed (renewed or replaced): get the new fingerprint (step 3) |
| `is plain http` at start | use `https://`, or see the plain HTTP note in step 3 |
| `refused redirect` | `OPNSENSE_API_URL` points at an address that redirects elsewhere: use the final one |
| `OPNsense API key and secret are required` / `is not an OPNsense API key file` | the key file isn't mounted at `OPNSENSE_API_KEY_FILE`, or it isn't the `apikey.txt` from step 1 |
| `No answer from the router API for over 90s` (or `… yet`): `reporting its links as down` | OPNsense isn't reachable; the controller shows the gateway's ports down until it is. Clients and the last addresses are kept |
| `LAN MAC not known yet` at first start | OPNsense wasn't reachable yet; adoption waits for it instead of adopting a zero MAC |
| `timed out` / `Connection refused` to OPNsense | wrong URL or port, or a firewall rule between the Docker host and the GUI |
| `Could not determine MAC for eth0 (…)` | a `realif` in `UNIFI_GW_PORTS` doesn't match a device or identifier from Interfaces → Overview |
| `Authentication failed -- wrong authkey or device removed from controller?`, or inform errors after you removed the device in the controller | the device was removed while the container wasn't running, so it never got the reset and its adoption state is stale: delete the `unifi-gateway-data` volume (Dokploy: the service's volumes; Compose: `docker compose down -v`) and deploy again to re-adopt. All other settings come from the environment, so nothing else is lost |
| no clients listed | missing DHCP or ARP privilege, or the DHCP backend isn't detected: set `OPNSENSE_DHCP_BACKEND=kea` or `dnsmasq` |
| WAN latency 0 | gateway monitoring is off in OPNsense (System → Gateways), or set `OPNSENSE_WAN_GATEWAY` to the gateway name |

### 7. Updating and pinning

Dokploy: click **Deploy** again, which pulls the image anew. Compose: `docker compose pull && docker compose up -d`.

Tags: `:latest` is the newest release, `:X.Y.Z` / `:X.Y` a specific one. To pin a version, set
`UNIFI_GW_IMAGE=ghcr.io/amd989/unifi-gateway:X.Y.Z`.

Updating or recreating the container keeps the device adopted, as long as the `unifi-gateway-data` volume stays.

Not included: speed tests started from the controller need `speedtest-cli`, which the image doesn't contain.
They're logged as unavailable.

### OPNsense API reference

| Data | Endpoint | Privilege |
|---|---|---|
| Interfaces, MACs, IPv4 and global IPv6 addresses, gateways, link speed, counters | `/api/interfaces/overview/interfaces_info/1` | Status: Interfaces |
| WAN latency and packet loss (dpinger) | `/api/routes/gateway/status` | System: Gateways |
| Neighbors | `/api/diagnostics/interface/get_arp` | Diagnostics: ARP Table |
| DHCP leases (Kea / Dnsmasq / ISC plugin) | `/api/kea/leases4/search`, `/api/dnsmasq/leases/search`, `/api/dhcpv4/leases/search_lease` (or `searchLease` on older releases) | Services: DHCP: Kea(v4) / Services: Dnsmasq DNS/DHCP: Settings / the ISC DHCPv4 leases page |
| Client names from Kea reservations, for leases without a hostname (every 5 min) | `/api/kea/dhcpv4/search_reservation` | Services: DHCP: Kea(v4) |
| Uptime, memory, hostname | `/api/diagnostics/system/system_time`, `system_resources`, `system_information` | Lobby: Dashboard |
| CPU (sampled every `cpu_interval`, default 60 s) | `/api/diagnostics/activity/get_activity` | Diagnostics: System Activity |
| WireGuard users (only with `wireguard` set) | `/api/wireguard/service/show` | the WireGuard *status* page |
| Traffic per client (only with `client_traffic` on) | `/api/diagnostics/networkinsight/get_metadata`, `top/FlowSourceAddrTotals/…` | Diagnostics: Network Insight |

OPNsense privileges are per page, not read-only: some of these (Kea, Gateways) also allow changes through
the API. Only grant the DHCP privilege for the server you use, and keep the key secret.
A 401 or 403 is logged as an error naming the endpoint.

Options go in an `[opnsense]` section (see `conf/unifi-gateway.opnsense.sample.conf`) or environment variables:

| Key | Env | Default | Description |
|---|---|---|---|
| `api_url` | `OPNSENSE_API_URL` | *(required)* | e.g. `https://192.168.1.1` |
| `api_key_file` | `OPNSENSE_API_KEY_FILE` | | The `apikey.txt` OPNsense downloads (`key=` and `secret=` lines) |
| `api_key` / `api_secret` | `OPNSENSE_API_KEY` / `OPNSENSE_API_SECRET` | | API key pair, instead of `api_key_file` |
| `api_secret_file` | `OPNSENSE_API_SECRET_FILE` | | Read the secret alone from a file (Docker secrets), with `api_key` |
| `cert_sha256` | `OPNSENSE_CERT_SHA256` | | SHA-256 fingerprint of OPNsense's certificate: trust exactly that one (for the self-signed GUI cert) |
| `verify_ssl` | `OPNSENSE_VERIFY_SSL` | `true` | `true`, `false` (logs a warning), or a path to a CA/cert file. Ignored when `cert_sha256` is set |
| `allow_http` | `OPNSENSE_ALLOW_HTTP` | `false` | Accept an `http://` URL (the key is then sent unencrypted) |
| `timeout` | `OPNSENSE_TIMEOUT` | `10` | HTTP timeout in seconds. After a connection failure the rest of that cycle's calls are skipped |
| `dhcp_backend` | `OPNSENSE_DHCP_BACKEND` | `auto` | `auto`, `kea`, `dnsmasq`, `isc`, `none` |
| `wan_gateway` | `OPNSENSE_WAN_GATEWAY` | *(WAN's gateway)* | Gateway name whose dpinger delay is the reported latency |
| `latency_source` | | `gateway` | `gateway` (dpinger) or `ping` (from the container) |
| `nameservers` | `OPNSENSE_NAMESERVERS` | *(DNS received on WAN, else LAN IP)* | Comma-separated |
| `wireguard` | `OPNSENSE_WIREGUARD` | *(off)* | WireGuard devices whose users to show, e.g. `wg1` or `wg1,wg2`. Each is matched to the UniFi server with the same port; `wg1=2` picks UniFi's server 2 instead. See [below](#showing-opnsense-wireguard-users-in-unifi) |
| `client_traffic` | `OPNSENSE_CLIENT_TRAFFIC` | `false` | Show each client's traffic, from OPNsense's NetFlow data. See [below](#showing-client-traffic-in-unifi) |
| `cpu_interval` | | `60` | Seconds between CPU samples (runs `top` on OPNsense for ~2 s); `0` disables |

#### Showing other OPNsense networks (VLANs, DMZ) in UniFi

Clients are listed under the LAN until UniFi knows their network. Create it in UniFi (Settings → Networks → Create
New, with automatic settings off) with **the same subnet as in OPNsense**. The emulator finds it by that subnet, logs
`Showing OPNsense … as network … in UniFi`, and reports its clients, leases and traffic there. Nothing needs
configuring in the emulator, and nothing you set in UniFi (VLAN ID, DHCP, isolation) is applied to OPNsense.

Clients whose subnet matches no network in UniFi stay listed under the LAN.

#### Showing OPNsense WireGuard users in UniFi

Optional, and only for the Gateway Lite model. The peers connected to OPNsense's WireGuard appear as VPN clients in
the controller. It's a display only: **nothing you change in UniFi reaches OPNsense**.

1. In OPNsense, give the emulator's user the WireGuard **status** privilege. Don't add the WireGuard settings
   privileges: those pages expose private keys and can be changed through the API.
2. Set `OPNSENSE_WIREGUARD=wg1` (the device is listed under VPN → WireGuard → Status; separate several with commas)
   and deploy. UniFi only offers WireGuard once this is done.
3. In UniFi, go to Settings → VPN → VPN Server → Create New and choose **WireGuard**. It's a placeholder to show the
   users under. The log says what to enter (`UniFi has no WireGuard server on port …`):
   - **Name**: anything, for example `OPNsense VPN`.
   - **Port**: the same as in OPNsense. This is how the two are matched.
   - **Advanced → Manual → subnet**: the same as in OPNsense.
   - **Add Client**: UniFi requires at least one. Enter one of your real peers, with the same name and tunnel address
     as in OPNsense. Leave the key UniFi generates. The other peers appear by themselves when they connect.

The client files UniFi generates for this server don't work: keep managing peers in OPNsense. The client you entered is
always listed, and shows as offline while that peer isn't connected.

A peer counts as connected while OPNsense reports it `online`, or had a handshake in the last 3 minutes. WireGuard
keeps no session start, so the uptime counts from when the emulator first saw the peer connected.

#### Showing client traffic in UniFi

Optional, and only for the Gateway Lite model. UniFi's client list shows each client's download, upload and usage, taken
from OPNsense's NetFlow data.

**Without it, every client shows 0 bps, WiFi clients included.** While a UniFi OS gateway such as the Gateway Lite is
connected, UniFi takes live speeds from the gateway only, even for clients of your access points. WiFi details (band,
channel, signal) still come from the access point.

1. In OPNsense, go to Reporting → NetFlow:
   - **Listening interfaces**: the WAN and every network whose clients you want to see.
   - **WAN interfaces**: the WAN. Without this, downloads are counted for the router instead of the client.
   - **Capture local**: on.

   NetFlow uses some CPU and disk space on the router.
2. Give the emulator's user the **Diagnostics: Network Insight** privilege. It shows which addresses your clients talk
   to; the emulator only reads the totals per client. The *Netflow configuration* privilege isn't needed.
3. Set `OPNSENSE_CLIENT_TRAFFIC=true` and deploy.

What to expect:

- **Usage is right, speed is an average.** OPNsense processes the data every few minutes, and the emulator spreads it
  over 5 minutes. A long transfer is only recorded when it ends, or after NetFlow's *active timeout* (30 minutes by
  default), so its speed shows up late.
- Counting starts when the emulator starts. Traffic recorded while it was stopped isn't added.
- Only IPv4, and only traffic that goes through OPNsense: two devices on the same network talk to each other directly.
- If the log says `OPNsense has recorded no NetFlow data`, check step 1.


## Docker

### Build and run

```bash
docker build -t unifi-gateway .
docker run -d --name unifi-gateway --network host \
  -v $(pwd)/conf:/app/conf \
  unifi-gateway
```

### Docker Compose

```bash
docker compose up -d
```

For automatic adoption on first start, set the `UNIFI_ADOPT_URL` environment variable in `docker-compose.yml`:

```yaml
environment:
  - UNIFI_ADOPT_URL=http://your-controller:8080/inform
```

The container then waits until you click **Adopt** in the controller, checking every 10 seconds.

**Note:** this setup runs the emulator *on the router itself*, so `network_mode: host` is required for the daemon to read the host's real network interfaces. For OPNsense you can instead run it on any Docker host without host networking, see [Deploy with Docker against OPNsense](#deploy-with-docker-against-opnsense-no-install-on-the-router). This only works on **Linux** — Docker Desktop on Windows/macOS does not support host networking.

## Service Management

Packages automatically install and enable the service. After configuring, just start it:

| Platform | Start | Logs |
|---|---|---|
| systemd (Debian/Ubuntu/RHEL) | `sudo systemctl start unifi-gateway` | `journalctl -u unifi-gateway -f` |
| rc.d (FreeBSD/OPNSense) | `sudo service unifi_gateway start` | `tail -f /var/log/unifi-gateway.log` |
| procd (OpenWRT) | `/etc/init.d/unifi-gateway start` | `logread -e unifi-gateway` |

Updates are handled by your package manager: `apt upgrade`, `dnf upgrade`, or `pkg upgrade`. On OpenWRT, use
`apk upgrade unifi-gateway` (25.12+) or `opkg upgrade unifi-gateway`.

## Configuration Reference

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `UNIFI_GW_CONFIG` | `conf/unifi-gateway.conf` | Path to config file |
| `UNIFI_GW_LOG_LEVEL` | `DEBUG` | Log level (DEBUG, INFO, WARNING, ERROR) |
| `UNIFI_GW_LOG_FILE` | *(stderr)* | Log to file instead of stderr |
| `UNIFI_GW_UNHANDLED_LOG` | `unhandled_commands.json` next to the config file | Where controller requests the daemon doesn't act on are recorded. The file can contain secrets |
| `UNIFI_ADOPT_URL` | *(none)* | Controller inform URL for automatic adoption on start |
| `UNIFI_ADOPT_KEY` | *(none)* | Auth key for auto-adoption (optional, rarely needed) |
| `UNIFI_GW_MODEL` | `uxg` for new installs | Emulated model preset: `uxg` (Gateway Lite) or `usg` (deprecated). Sets `device`, `device_display`, a starting `firmware` (kept once the controller upgrades it) and the default port layout |
| `UNIFI_GW_PLATFORM`, `UNIFI_GW_PORTS`, `UNIFI_GW_LAN_IP`, `UNIFI_GW_LAN_MAC`, `UNIFI_GW_HOSTNAME`, `UNIFI_GW_DEVICE`, `UNIFI_GW_DEVICE_DISPLAY`, `UNIFI_GW_FIRMWARE`, `UNIFI_GW_PING_TARGET`, `UNIFI_GW_ISP_NAME`, `UNIFI_GW_EXTRA_INFORM`, `UNIFI_GW_DISABLE_BROADCAST` | *(none)* | Override the matching `[gateway]`/`[global]` key on every start; blank values are ignored. With these, no config file is needed: a missing one is created with defaults. Adoption state (`is_adopted`, keys, `[provisioned]`) always stays with the daemon |

### Config File (`conf/unifi-gateway.conf`)

#### `[global]`

| Key | Default | Description |
|---|---|---|
| `pid_file` | `unifi-gateway.pid` | PID file path for daemon mode |
| `disable_broadcast` | `True` | Disable UDP multicast discovery |

#### `[gateway]`

| Key | Default | Description |
|---|---|---|
| `ports` | *(required)* | JSON list mapping UniFi ports to real interfaces. Optional per port: `mac` (overrides detection, e.g. for PPPoE interfaces without a MAC) |
| `lan_ip` | *(required)* | LAN IP address |
| `lan_mac` | *(required)* | LAN MAC address |
| `firmware` | `6.0.17.36539` | Reported firmware version |
| `device` | `UXG` | Device model string. `UGW3` (USG) is deprecated. An adopted config without this key is taken as a USG |
| `device_display` | `Gateway Lite` | Display name |
| `use_aes_gcm` | `False` | Use AES-GCM encryption (set by controller) |
| `hostname` | *(auto-detected)* | Override reported hostname |
| `dhcp_lease_file` | *(auto-detected)* | Path to DHCP lease file |
| `dhcp_lease_format` | `dnsmasq` | Lease format: `dnsmasq`, `isc`, or `kea` |
| `ping_target` | `ping.ubnt.com` | Host for latency measurement |
| `isp_name` | *(none)* | ISP shown for the WAN in UniFi (Gateway Lite only). It's only a label: nothing is looked up online |
| `speedtest_file` | `./speedtest.json` | Path to speedtest results JSON |
| `platform` | `auto` | Collector: `auto`, `linux`, `openwrt`, `opnsense`, `opnsense-api` and `routeros` (remote, see above), `pfsense`, `freebsd`. Also sent as the platform string in discovery broadcasts |
| `extra_inform` | *(none)* | JSON object merged into every complete inform last (testing/overrides). An invalid value is logged and ignored |

#### `[openwrt]`: DHCP from the controller (optional, off by default)

On OpenWrt, the daemon can apply the DHCP settings you make in the UniFi controller to `/etc/config/dhcp`:
the pool (start, size, lease time) and IPv4 reservations (fixed IPs) of **one** subnet. It reads the controller's
`system_cfg` in either format: the USG tree, or the udapi format a UXG (Gateway Lite) receives. Everything else the
controller sends (firewall, VLANs, other networks, DHCP options) is ignored.

| Key | Default | Description |
|---|---|---|
| `dhcp_sync_enabled` | `False` | Turn the sync on |
| `dhcp_sync_mode` | `apply` | `apply`, or `dry-run` to only log the planned changes |
| `dhcp_sync_network` | *(required)* | The one subnet that may be changed, e.g. `192.168.0.0/24`. It must match OpenWrt's `network.lan` address |
| `dhcp_sync_max_changes` | `128` | Refuse a run that would change more than this |
| `dhcp_config_path` | `/etc/config/dhcp` | UCI DHCP file |
| `dhcp_backup_dir` | `/etc/unifi-gateway/backups` | Copies of the DHCP file before each change (last 10 kept) |
| `dhcp_state_file` | `/etc/unifi-gateway/dhcp-sync-state.json` | Summary of the last applied run |
| `dhcp_controller_url` | *(none)* | e.g. `https://192.168.1.10:8443` (must be `https://`). With the credentials file, reservation names come from the controller's client list |
| `dhcp_controller_credentials_file` | *(none)* | JSON `{"username": ..., "password": ...}` for a controller account; keep it `chmod 600` |
| `dhcp_controller_site` | `default` | Controller site name |
| `dhcp_controller_cert_sha256` | *(none)* | SHA-256 fingerprint of the controller's certificate (hex, colons optional). Use this for the usual self-signed certificate |
| `dhcp_controller_ca_file` | *(none)* | CA bundle to verify the controller's certificate. Without this and without a fingerprint, the system CAs are used |

How it stays safe:
- **Ownership:** reservations it creates or takes over are marked `unifi_managed '1'` and `unifi_mac`. Only those are
  changed or deleted.
- **Hand-made entries:** these are never touched. A reservation from the controller that conflicts with one aborts
  the run.
- **Rollback:** if `dnsmasq` doesn't accept the result, the previous file is restored.
- **Names:** first the controller's local DNS record, then the client's name in the controller, then `host-<mac>`.
  An existing reservation keeps its current name.
- **Placeholder:** the controller's built-in placeholder lease (`00:00:00:00:00:00` → `192.168.1.20`) is skipped.
- **Start with a test run:** begin with `dhcp_sync_mode = dry-run` and read the planned changes in the log.

**Controller client names (optional).** The controller's certificate is always checked before the credentials are
sent. A standalone controller usually has a self-signed certificate, so pin it. Get its fingerprint with:

```bash
openssl s_client -connect 192.168.1.10:8443 </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256
```

and set `dhcp_controller_cert_sha256` to the value after `Fingerprint=`. When the controller gets a new
certificate, update the fingerprint. Until then the lookup logs a warning and new reservations are named
`host-<mac>`; existing ones keep their names.

The lookup uses the standalone Network application's API (`/api/login`, `/api/s/<site>/...`). UniFi OS consoles
(UDM, Cloud Key Gen2+, UniFi OS Server) use other paths, so there the lookup fails and names fall back to the DNS
records and `host-<mac>`.

#### `[provisioned]`

Populated automatically by the controller after adoption. Do not edit manually.

## How the Gateway Lite emulation works

By default (`device = UXG`) the daemon poses as a UniFi Gateway Lite, a supported UniFi OS gateway, and the controller provisions it with the UniFi OS ("udapi")
config format instead of the USG one.

In Docker, the default `UNIFI_GW_MODEL` does all of this (see [Choosing the emulated model](#choosing-the-emulated-model)).
In a config file:

```ini
[gateway]
device = UXG
device_display = Gateway Lite
# use the version the controller lists as current for UXG, or it shows an Update button
firmware = 6.0.17.36539
# Gateway Lite ports: eth0 = LAN, eth1 = WAN (optional per port: "mac", "port_idx", "media", "speed" in Mb/s)
ports = [ { "ifname": "eth0", "name": "LAN", "type": "lan", "realif": "br-lan" },
          { "ifname": "eth1", "name": "WAN", "type": "wan", "realif": "wan" } ]
```

For any model that isn't `UGW*`, the complete inform also carries:

- `port_table`: one entry per configured port with `port_idx` and `name` = the emulated ifname, plus live counters
  and rates (`rx_bytes-r`/`tx_bytes-r` in bytes/s, `rx_rate`/`tx_rate` in bits/s). Without it the controller logs
  `Could not find port information for NetworkConf interface eth1` and sends no interfaces or DHCP config. The WAN
  entry becomes the controller's WAN stats (throughput, "Down/Up Activity"). Speed is the detected link speed
  (psutil), or the port's `speed`; the media follows from it (`FE`, `GE`, `2.5GE`, `10GE`) unless `media` is set.
- `port_table[].mac_table` on the LAN port: the connected clients. The controller reads the USG's `host_table` for the
  USG only; without this list it shows every client as offline.
- `uptime_stats.WAN`: uptime, availability and latency from the ping to `ping_target`. The controller marks the
  WAN online when `uptime > 0`, and takes latency/availability from the first `alerting_monitors` entry. The UI's
  "Connection" is Excellent at availability 100 and latency < 50 ms, and Failed when those values are missing.
- `udapi_version.versionDetail`: the udapi features the "firmware" supports (`services/dhcpServers`, `interfaces`,
  `vlans`, ...). It affects which config sections the controller sends: with every feature reported (together with
  `udapi_caps`), Network 10.6.109 added sections such as `sla/monitors` and `firewall/mangle`. It isn't a strict
  filter, though: some, such as `firewall/nat`, are sent even when not listed. For features left out the controller
  logs `UDAPI feature … is defined, but is not supported by firmware`.
- `leaseExpiry` per `ipv4_active_leases` entry, and `active_dhcp_lease_count` on the LAN `network_table` entry.

The config arrives as `setparam` → `system_cfg`, a JSON string `{"udapi": {...}, "ubntconf": "..."}`.
`udapi.services.dhcpServers[]` holds each network's pool, lease time, DNS, domain, options and
`staticLeases[{"id": MAC, "addresses": [IP]}]`. It's recorded in `unhandled_commands.json` and contains secrets
(tokens, certificates, password hashes). Moving an existing USG to UXG means forgetting the device and adopting
it again.

Tested against self-hosted UniFi Network 10.1.89 and 10.6.109. It has also been used on UniFi OS Server with 10.6.109,
where a [duplicate WAN network](#duplicate-wan-network-after-switching-models) had to be removed. On Network 11,
only the RouterOS collector has been used (11.1).

## Speed Test

The controller can trigger speed tests. Install `speedtest-cli` for this to work:

```bash
pip install speedtest-cli
```

Results are saved to `speedtest.json` and reported in the next inform cycle.

## Architecture

| Module | Purpose |
|---|---|
| `unifi_gateway.py` | Entry point, inform loop, controller response handling, adoption |
| `unifi_protocol.py` | TNBU binary protocol: AES-CBC/GCM encryption, zlib/snappy compression, JSON payload construction |
| `collectors/` | Data collection: one collector per platform (Linux, OpenWrt, FreeBSD, OPNsense, pfSense) on a shared psutil base, and `opnsense-api`, which reads OPNsense over its REST API from another host |
| `provisioners/` | Applies controller settings to the router: the optional [OpenWrt DHCP sync](#openwrt-dhcp-from-the-controller-optional-off-by-default) |
| `datacollector.py` | Compatibility wrapper around `collectors/` |
| `tools.py` | Helper functions for building `if_table` and `network_table` structures |
| `tlv.py` | TLV encoding for UDP discovery packets |
| `daemon.py` | Unix daemon (double-fork, PID file) |

## License

MIT — see [LICENSE](LICENSE).

## Acknowledgments

This project builds upon and was inspired by:

- [stephanlascar/unifi-gateway](https://github.com/stephanlascar/unifi-gateway) — original UniFi Gateway emulator
- [qvr/unifi-gateway](https://github.com/qvr/unifi-gateway) — Python 3 port, FreeBSD support, AES-GCM encryption

Protocol documentation:

- [jk-5/unifi-inform-protocol](https://github.com/jk-5/unifi-inform-protocol)
- [fxkr/unifi-protocol-reverse-engineering](https://github.com/fxkr/unifi-protocol-reverse-engineering)
