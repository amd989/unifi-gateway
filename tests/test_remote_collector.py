# -*- coding: utf-8 -*-
"""Tests for the shared remote-API layer (collectors/remote.py), against real local HTTP(S) servers."""
import configparser
import hashlib
import http.server
import shutil
import ssl
import subprocess
import threading

import pytest

from collectors.remote import (
    RemoteApiError, RemoteHttpClient, normalize_fingerprint, parse_key_file, parse_verify, read_secret,
)

AUTH = RemoteHttpClient.basic_auth('key', 'secret')


class _Handler(http.server.BaseHTTPRequestHandler):
    """Records each request's path and Authorization header; routes come from the server's `routes`."""

    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get('Authorization')))
        status, headers, body = self.server.routes.get(self.path, (404, {}, b''))
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _serve(context=None):
    server = http.server.HTTPServer(('127.0.0.1', 0), _Handler)
    server.seen, server.routes = [], {}
    if context:
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def plain():
    servers = []

    def make():
        s = _serve()
        servers.append(s)
        return s, f'http://127.0.0.1:{s.server_address[1]}'
    yield make
    for s in servers:
        s.shutdown()
        s.server_close()


@pytest.fixture(scope='module')
def tls(tmp_path_factory):
    if not shutil.which('openssl'):
        pytest.skip('needs the openssl CLI to make a test certificate')
    d = tmp_path_factory.mktemp('tls')
    cert, key = d / 'cert.pem', d / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj',
                    '/CN=opnsense.test', '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    server = _serve(context)
    server.routes['/api/ok'] = (200, {'Content-Type': 'application/json'}, b'{"ok": true}')
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
    yield server, f'https://127.0.0.1:{server.server_address[1]}', fingerprint
    server.shutdown()
    server.server_close()


class TestUrlPolicy:

    def test_plain_http_refused_by_default(self):
        with pytest.raises(ValueError, match='plain http'):
            RemoteHttpClient('http://192.168.1.1', AUTH)

    def test_plain_http_allowed_with_warning(self, caplog):
        RemoteHttpClient('http://192.168.1.1', AUTH, allow_http=True)
        assert 'unencrypted' in caplog.text

    def test_unverified_tls_warns(self, caplog):
        RemoteHttpClient('https://192.168.1.1', AUTH, verify=False)
        assert 'not verified' in caplog.text

    @pytest.mark.parametrize('url', ['', '192.168.1.1', 'ftp://x', 'https://'])
    def test_bad_urls(self, url):
        with pytest.raises(ValueError):
            RemoteHttpClient(url, AUTH)


class TestRequests:

    def test_json_and_basic_auth(self, plain):
        server, url = plain()
        server.routes['/api/x?a=1'] = (200, {}, b'{"v": 1}')
        client = RemoteHttpClient(url, AUTH, allow_http=True)
        assert client.get('/api/x', {'a': 1}) == {'v': 1}
        assert server.seen == [('/api/x?a=1', AUTH)]

    def test_http_errors_classified(self, plain):
        server, url = plain()
        server.routes['/api/denied'] = (403, {}, b'')
        client = RemoteHttpClient(url, AUTH, allow_http=True)
        with pytest.raises(RemoteApiError) as e:
            client.get('/api/denied')
        assert (e.value.status, e.value.kind) == (403, 'auth')
        with pytest.raises(RemoteApiError) as e:
            client.get('/api/missing')
        assert (e.value.status, e.value.kind) == (404, 'http')
        # an HTTP error is an answer: the next call still goes out
        server.routes['/api/ok'] = (200, {}, b'[]')
        assert client.get('/api/ok') == []

    def test_same_host_redirect_followed(self, plain):
        server, url = plain()
        server.routes['/old'] = (302, {'Location': '/new'}, b'')
        server.routes['/new'] = (200, {}, b'{"moved": true}')
        assert RemoteHttpClient(url, AUTH, allow_http=True).get('/old') == {'moved': True}

    def test_cross_host_redirect_refused_and_key_not_sent(self, plain):
        router, router_url = plain()
        other, other_url = plain()
        router.routes['/api/x'] = (302, {'Location': other_url + '/steal'}, b'')
        client = RemoteHttpClient(router_url, AUTH, allow_http=True)
        with pytest.raises(RemoteApiError) as e:
            client.get('/api/x')
        assert e.value.kind == 'redirect'
        assert other.seen == []

    def test_fail_fast_after_connection_error(self, plain):
        server, url = plain()
        server.shutdown()
        server.server_close()
        client = RemoteHttpClient(url, AUTH, allow_http=True, timeout=2)
        with pytest.raises(RemoteApiError) as e:
            client.get('/api/a')
        assert e.value.kind == 'connect'
        with pytest.raises(RemoteApiError) as e:
            client.get('/api/b')
        assert e.value.kind == 'down'  # no second network attempt this cycle
        client.begin_cycle()
        with pytest.raises(RemoteApiError) as e:
            client.get('/api/c')
        assert e.value.kind == 'connect'


class TestTls:

    def test_pinned_certificate_accepted(self, tls):
        server, url, fingerprint = tls
        client = RemoteHttpClient(url, AUTH, fingerprint=fingerprint)
        assert client.get('/api/ok') == {'ok': True}

    def test_wrong_pin_refused_before_credentials(self, tls):
        server, url, _ = tls
        server.seen.clear()
        client = RemoteHttpClient(url, AUTH, fingerprint='0' * 64)
        with pytest.raises(RemoteApiError) as e:
            client.get('/api/ok')
        assert e.value.kind == 'tls'
        assert server.seen == []

    def test_self_signed_fails_default_verification(self, tls):
        _, url, _ = tls
        with pytest.raises(RemoteApiError) as e:
            RemoteHttpClient(url, AUTH).get('/api/ok')
        assert e.value.kind == 'tls'

    def test_verify_false_accepts_anything(self, tls):
        _, url, _ = tls
        assert RemoteHttpClient(url, AUTH, verify=False).get('/api/ok') == {'ok': True}


class TestConfigHelpers:

    def test_fingerprint_formats(self):
        hexd = 'ab' * 32
        colons = ':'.join(['AB'] * 32)
        assert normalize_fingerprint(hexd) == hexd
        assert normalize_fingerprint(colons) == hexd
        assert normalize_fingerprint('sha256 Fingerprint=' + colons) == hexd  # the line openssl prints
        assert normalize_fingerprint('SHA256=' + hexd) == hexd
        assert normalize_fingerprint('abc') is None

    def test_key_file(self):
        assert parse_key_file('key=K1\nsecret=S/2+x=\n') == ('K1', 'S/2+x=')
        assert parse_key_file('\r\nkey = K\r\nsecret = S\r\n') == ('K', 'S')
        assert parse_key_file('nothing here') == (None, None)

    def test_read_secret_order(self, tmp_path, monkeypatch):
        cfg = configparser.ConfigParser()
        cfg.read_dict({'r': {'pw_file': str(tmp_path / 'pw')}})
        (tmp_path / 'pw').write_text('from-file\n')
        assert read_secret(cfg, 'r', 'pw', 'R_PW') == 'from-file'
        cfg.set('r', 'pw', 'from-config')
        assert read_secret(cfg, 'r', 'pw', 'R_PW') == 'from-config'
        monkeypatch.setenv('R_PW', 'from-env')
        assert read_secret(cfg, 'r', 'pw', 'R_PW') == 'from-env'

    def test_read_secret_missing_file(self, tmp_path):
        cfg = configparser.ConfigParser()
        cfg.read_dict({'r': {'pw_file': str(tmp_path / 'nope')}})
        with pytest.raises(ValueError, match='cannot read'):
            read_secret(cfg, 'r', 'pw', None)

    def test_verify_values(self):
        assert parse_verify('false') is False
        assert parse_verify('True') is True
        assert parse_verify(None) is True
        assert parse_verify('/certs/x.pem') == '/certs/x.pem'


def test_response_is_json_checked(plain):
    server, url = plain()
    server.routes['/html'] = (200, {}, b'<html>login</html>')
    with pytest.raises(RemoteApiError) as e:
        RemoteHttpClient(url, AUTH, allow_http=True).get('/html')
    assert e.value.kind == 'json'


def test_a_name_that_is_not_utf8_does_not_cost_the_answer(plain):
    server, url = plain()
    server.routes['/utf8'] = (200, {}, '[{"name": "ñ"}]'.encode())
    server.routes['/cp1252'] = (200, {}, '[{"name": "ñ"}]'.encode('cp1252'))
    client = RemoteHttpClient(url, AUTH, allow_http=True)
    assert client.get('utf8') == client.get('cp1252') == [{'name': 'ñ'}]
