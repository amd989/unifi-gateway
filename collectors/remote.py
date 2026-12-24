# -*- coding: utf-8 -*-
"""Shared pieces for collectors that read a router over its HTTP API from another host.

These collectors run anywhere that can reach the router (typically a container), so nothing about
this host (its MACs, uptime, hostname or psutil counters) may leak into what the controller sees.

- `RemoteHttpClient`: stdlib JSON client. HTTPS by default, certificate checked against the system
  CAs, a CA file, or a pinned SHA-256 fingerprint; credentials never follow a redirect to another
  host; after a connection failure the rest of the cycle fails fast instead of waiting out a timeout
  per endpoint.
- `read_secret()`: a secret from the environment, the config, a file (Docker secrets), or the
  `key=...` / `secret=...` file OPNsense downloads when an API key is created.
- `RemoteCollector`: a BaseCollector that reports the router's identity, keeps retrying the MACs
  until the router has answered, and reports links down once its data is stale.
"""
import base64
import hashlib
import http.client
import json
import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

import tools
from .base import BaseCollector

logger = logging.getLogger('unifi-gateway')

ZERO_MAC = '00:00:00:00:00:00'
_MAC_RE = re.compile(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}')
_FALSE = ('false', 'no', '0', 'off')
_TRUE = ('true', 'yes', '1', 'on', '')


def is_real_mac(mac):
    mac = str(mac or '').lower()
    return bool(_MAC_RE.fullmatch(mac)) and mac != ZERO_MAC


# ── Errors ───────────────────────────────────────────────────────────────

class RemoteApiError(Exception):
    """kind: 'http' (status set), 'auth', 'tls', 'connect', 'timeout', 'redirect', 'json', 'down'."""

    def __init__(self, message, status=None, kind='http'):
        super().__init__(message)
        self.status = status
        self.kind = kind


# ── TLS ──────────────────────────────────────────────────────────────────

def normalize_fingerprint(value):
    """A SHA-256 certificate fingerprint as 64 lowercase hex digits, else None. Accepts colons, and the
    whole line openssl prints ('sha256 Fingerprint=AB:CD:...')."""
    value = str(value or '').rsplit('=', 1)[-1]
    value = re.sub(r'[\s:]', '', value).lower()
    return value if re.fullmatch(r'[0-9a-f]{64}', value) else None


class _NoCrossOriginRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the same scheme/host/port: urllib would otherwise copy the
    Authorization header to wherever the router (or something pretending to be it) points us."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (old.scheme, old.hostname, old.port) != (new.scheme, new.hostname, new.port):
            raise RemoteApiError(f'refused redirect from {old.scheme}://{old.netloc} to '
                                 f'{new.scheme}://{new.netloc}', status=code, kind='redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _https_handler(verify, fingerprint, label):
    if fingerprint:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # replaced by the fingerprint check below

        class PinnedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self):
                super().connect()
                der = self.sock.getpeercert(binary_form=True)
                if not der or hashlib.sha256(der).hexdigest() != fingerprint:
                    self.close()
                    raise ssl.SSLError(f'{label} certificate does not match the pinned SHA-256 fingerprint')

        class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
            def https_open(self, request):
                return self.do_open(PinnedHTTPSConnection, request, context=context)

        return PinnedHTTPSHandler(context=context), context
    if verify is False:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    elif isinstance(verify, str):
        context = ssl.create_default_context(cafile=verify)
    else:
        context = ssl.create_default_context()
    return urllib.request.HTTPSHandler(context=context), context


def _decode(raw):
    """JSON is UTF-8, but a router may pass names through as the bytes someone typed (RouterOS comments and
    DHCP hostnames). One odd name must not cost the whole answer."""
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('cp1252', errors='replace')


# ── HTTP client ──────────────────────────────────────────────────────────

class RemoteHttpClient:
    """Minimal JSON-over-HTTP client for a router API (stdlib only).

    verify: True (system CAs), False (no check), or a path to a CA bundle / the router's certificate.
    fingerprint: SHA-256 of the router's certificate; checked before any credentials are sent.
    """

    def __init__(self, url, auth_header, *, verify=True, fingerprint=None, timeout=10,
                 allow_http=False, label='router'):
        if not url:
            raise ValueError(f'{label} API URL is required')
        parts = urllib.parse.urlsplit(url.strip())
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            raise ValueError(f'{label} API URL {url!r} must look like https://host[:port]')
        if parts.scheme == 'http' and not allow_http:
            raise ValueError(f'{label} API URL {url!r} is plain http: the API key would cross the network '
                             'unencrypted. Use https:// (and pin the certificate if it is self-signed), or set '
                             'allow_http = true if this link is otherwise protected.')
        if parts.scheme == 'http':
            logger.warning('%s API over plain http: credentials are sent unencrypted', label)
        elif fingerprint is None and verify is False:
            logger.warning('%s API certificate is not verified (verify_ssl = false): anyone on the path can '
                           'read the API key. Prefer cert_sha256 to pin a self-signed certificate.', label)
        self.base_url = url.strip().rstrip('/')
        self.label = label
        self.timeout = timeout
        self._headers = {'Authorization': auth_header, 'Accept': 'application/json'}
        https, self._ssl = _https_handler(verify, fingerprint, label)
        self._opener = urllib.request.build_opener(https, _NoCrossOriginRedirect())
        self._down_since_cycle = False

    @staticmethod
    def basic_auth(user, password):
        return 'Basic ' + base64.b64encode(f'{user}:{password}'.encode()).decode()

    def begin_cycle(self):
        """Allow network attempts again (call once per update cycle)."""
        self._down_since_cycle = False

    def get(self, path, params=None):
        return self.request('GET', path, params=params)

    def post(self, path, body=None):
        return self.request('POST', path, body=body)

    def request(self, method, path, params=None, body=None):
        if self._down_since_cycle:
            raise RemoteApiError(f'{method} {path}: {self.label} unreachable this cycle', kind='down')
        url = f'{self.base_url}/{path.lstrip("/")}'
        if params:
            url += '?' + urllib.parse.urlencode(params)
        headers = dict(self._headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except RemoteApiError:
            raise
        except urllib.error.HTTPError as e:
            kind = 'auth' if e.code in (401, 403) else 'http'
            raise RemoteApiError(f'{method} {path}: HTTP {e.code}', status=e.code, kind=kind) from e
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, 'reason', e)
            if isinstance(reason, RemoteApiError):
                raise reason
            if isinstance(reason, ssl.SSLError) or isinstance(e, ssl.SSLError):
                kind = 'tls'
            elif isinstance(reason, TimeoutError) or 'timed out' in str(reason):
                kind = 'timeout'
            else:
                kind = 'connect'
            # Not a per-endpoint problem: don't wait out another timeout on every endpoint this cycle
            self._down_since_cycle = True
            raise RemoteApiError(f'{method} {path}: {reason}', kind=kind) from e
        try:
            return json.loads(_decode(raw))
        except ValueError as e:
            raise RemoteApiError(f'{method} {path}: invalid JSON', kind='json') from e


# ── Config helpers ───────────────────────────────────────────────────────

def config_opt(config, section, key, env=None, default=None):
    """Environment variable first, then [section] key, then default."""
    if env and os.environ.get(env, '').strip():
        return os.environ[env].strip()
    if config.has_section(section) and config.has_option(section, key):
        value = config.get(section, key).strip()
        if value:
            return value
    return default


def parse_key_file(text):
    """The file OPNsense downloads for a new API key: 'key=...' and 'secret=...' lines."""
    found = {}
    for line in str(text).splitlines():
        name, sep, value = line.partition('=')
        if sep and name.strip().lower() in ('key', 'secret'):
            found[name.strip().lower()] = value.strip()
    return found.get('key'), found.get('secret')


def _read_file(path, what):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError as e:
        raise ValueError(f'cannot read {what} from {path}: {e.strerror}') from e


def read_secret(config, section, key, env):
    """`key` from env/config, else from `<key>_file` / `<ENV>_FILE` (e.g. a Docker secret)."""
    value = config_opt(config, section, key, env)
    if value:
        return value
    path = config_opt(config, section, key + '_file', env + '_FILE' if env else None)
    return _read_file(path, key) if path else None


def parse_verify(raw):
    """verify_ssl: true/false, or a path to a CA bundle or the router's own certificate."""
    raw = str(raw if raw is not None else 'true').strip()
    if raw.lower() in _FALSE:
        return False
    if raw.lower() in _TRUE:
        return True
    return raw


def parse_bool(raw, default=False):
    if raw is None:
        return default
    return str(raw).strip().lower() not in _FALSE


# ── Collector base ───────────────────────────────────────────────────────

class RemoteCollector(BaseCollector):
    """BaseCollector for a router read over the network.

    Subclasses implement `_refresh()` (one round of API calls; return True if the router answered)
    and the usual `_get_*` methods, and fill `self._link_status` ({realif-ish: True/False}) through
    `_port_link_up(port)`.
    """

    STALE_AFTER = 90  # seconds without an answer before links are reported down

    def __init__(self, config):
        self._last_ok = None
        self._stale_logged = False
        tools.set_host_provider(uptime_fn=self._router_uptime, hostname_fn=self._router_hostname)
        super().__init__(config)

    # Subclass hooks
    def _refresh(self):
        raise NotImplementedError

    def _router_uptime(self):
        return 0

    def _router_hostname(self):
        return 'gateway'

    def _port_link_up(self, port):
        return True

    def _fill_lan_identity(self):
        """Hook to default lan_ip / lan_mac from the router once it has answered."""

    # Cycle
    def update_oneshot(self):
        self.data['macs'] = {}
        self.update()

    def update(self):
        if self._refresh():
            self._last_ok = time.time()
            if self._stale_logged:
                logger.info('Router API answering again')
                self._stale_logged = False
                self.updated.pop('latency', None)  # measure again now, not in up to 5 minutes
        # MACs are read once on local collectors; here the router may not have answered yet
        if not all(is_real_mac(self.data.get('macs', {}).get(p['ifname'])) for p in self.ports):
            self.data['macs'] = self._get_interface_macs()
        super().update()
        self._fill_lan_identity()
        self.data['link_up'] = self._link_state()

    @property
    def stale(self):
        return self._last_ok is None or time.time() - self._last_ok > self.STALE_AFTER

    def _link_state(self):
        if self.stale:
            if not self._stale_logged:
                if self._last_ok is None:
                    logger.warning('No answer from the router API yet: reporting its links as down')
                else:
                    logger.warning('No answer from the router API for over %ds: reporting its links as down',
                                   self.STALE_AFTER)
                self._stale_logged = True
            for info in self.data.get('ifstat', {}).values():
                info['rx_bps'] = info['tx_bps'] = 0
            self.data['latency'] = 0
            return {p['ifname']: False for p in self.ports}
        return {p['ifname']: bool(self._port_link_up(p)) for p in self.ports}

    def _get_boot_time(self):
        up = self._router_uptime()
        return time.time() - up if up else time.time()
