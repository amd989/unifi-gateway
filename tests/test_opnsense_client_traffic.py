"""Per-client traffic from OPNsense's NetFlow totals ([opnsense] client_traffic)."""
import json
import time

import pytest

import unifi_protocol
from collectors import create_collector
from collectors.opnsense_api import OPNsenseApiError
from tests.test_opnsense_api_collector import api_config, fake_api  # noqa: F401

BASE = '/api/diagnostics/networkinsight'
HOST, HOST_MAC = '192.168.1.50', '11:22:33:44:55:66'
T0 = 1_800_000_000


class Flows:
    """OPNsense's 5-minute totals, as its `top` query returns them."""

    def __init__(self, api):
        self.sync, self.buckets, self.fail, self.calls = T0, [], None, []
        self.answer = api.get
        api.get = self.get

    def add(self, device, direction, ip, octets, at=None):
        self.buckets.append((at or self.sync, device, direction, ip, octets))

    def get(self, path, params=None):
        if not path.startswith(BASE):
            return self.answer(path, params)
        self.calls.append(path)
        if self.fail and self.fail in path:
            raise OPNsenseApiError(f'GET {path}: HTTP 403', status=403)
        if path.endswith('get_metadata'):
            return {'last_sync': self.sync}
        _, provider, start, end, fields, measure, _ = path[len(BASE) + 1:].split('/')
        assert (provider, fields, measure) == ('FlowSourceAddrTotals', 'src_addr,direction', 'octets')
        assert params['filter_field'] == 'if' and self.sync - int(start) < 3600
        sums = {}
        for at, device, direction, ip, octets in self.buckets:
            if device == params['filter_value'] and int(start) <= at // 300 * 300 < int(end):
                sums[(ip, direction)] = sums.get((ip, direction), 0) + octets
        return [{'src_addr': ip, 'direction': d, 'total': n, 'last_seen': self.sync} for (ip, d), n in sums.items()]


@pytest.fixture
def rig(api_config, fake_api, monkeypatch):  # noqa: F811
    api_config.set('opnsense', 'client_traffic', 'true')
    api_config.set('gateway', 'device', 'UXG')
    clock = [time.time()]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    flows = Flows(fake_api)
    flows.lan = 'igc1'
    flows.add(flows.lan, 'out', HOST, 999_999)      # before we started: never counted
    collector = create_collector(api_config)
    lan = next(p for p in collector.ports if p['type'].lower().startswith('lan'))
    assert collector._row_for(lan['realif'])['device'] == flows.lan

    def step(seconds, sync=True):
        for _ in range(seconds // 10):
            clock[0] += 10
            if sync:
                flows.sync += 10
            collector.update()
        return collector.data['client_traffic'].get(HOST_MAC, {'rx': 0, 'tx': 0})
    return api_config, collector, flows, step


def clients(config, collector):
    payload = json.loads(unifi_protocol._create_complete_inform(config, collector))
    return {c['mac']: c for p in payload['port_table'] for c in p.get('mac_table', [])}


def test_download_and_upload_spread_over_five_minutes(rig):
    config, collector, flows, step = rig
    step(60)
    assert clients(config, collector)[HOST_MAC]['rx_bytes'] == 0
    flows.add(flows.lan, 'out', HOST, 3_000_000)    # OPNsense's `out` = to the client = download
    flows.add(flows.lan, 'in', HOST, 600_000)
    halfway = dict(step(150))
    assert 0 < halfway['rx'] < 2_000_000
    done = step(300)
    assert round(done['rx']) == 3_000_000 and round(done['tx']) == 600_000
    client = clients(config, collector)[HOST_MAC]
    assert client['rx_bytes'] == pytest.approx(3_000_000, abs=1) and client['tx_bytes'] == pytest.approx(600_000, abs=1)


def test_every_byte_counted_once_while_the_window_moves(rig):
    _, _, flows, step = rig
    step(60)
    for _ in range(48):     # 4 hours, with flows recorded up to 30 minutes late
        flows.add(flows.lan, 'out', HOST, 1_000)
        flows.add(flows.lan, 'out', HOST, 500, at=flows.sync - 1800)
        step(300)
    total = step(600)
    assert total['rx'] == pytest.approx(48 * 1_500, abs=5)


def test_failed_second_read_does_not_count_twice(rig):
    _, collector, flows, step = rig
    step(60)
    flows.add(flows.lan, 'out', HOST, 10_000)
    real, seen = flows.get, []

    def second_window_fails(path, params=None):
        if '/top/' in path:
            seen.append(path)
            if len({p.split('/')[6] for p in seen}) == 2 and len(seen) < 8:
                raise OPNsenseApiError('HTTP 500', status=500)
        return real(path, params)
    collector.api.get = second_window_fails
    assert step(2400)['rx'] == pytest.approx(10_000, abs=5)


def test_long_gap_starts_over_instead_of_counting_the_past(rig):
    _, _, flows, step = rig
    step(60)
    flows.sync += 7200
    flows.add(flows.lan, 'out', HOST, 5_000)
    assert step(600)['rx'] == 0
    flows.add(flows.lan, 'out', HOST, 7_000)
    assert step(600)['rx'] == pytest.approx(7_000, abs=5)


def test_network_found_later_does_not_bring_its_past(rig):
    _, collector, flows, step = rig
    step(60)
    collector._traffic_window = lambda *a: {flows.lan: {}, 'igc9': {(HOST, 'rx'): 5_000}}
    assert step(600)['rx'] == 0
    collector._traffic_window = lambda *a: {flows.lan: {}, 'igc9': {(HOST, 'rx'): 8_000}}
    assert step(40) and collector._traffic_pending[HOST]['rx'][0] <= 3_000


def test_off_by_default(api_config, fake_api):  # noqa: F811
    api_config.set('gateway', 'device', 'UXG')
    collector = create_collector(api_config)
    assert 'rx_bytes' not in clients(api_config, collector)[HOST_MAC]
    assert not any('networkinsight' in c for c in fake_api.calls)


def test_missing_privilege_and_netflow_off_are_logged_once(rig, caplog):
    _, _, flows, step = rig
    flows.fail = 'get_metadata'
    step(700)
    assert caplog.text.count('Network Insight') == 1
    assert len(flows.calls) < 10
    flows.fail = None
    step(5400, sync=False)
    assert caplog.text.count('recorded no NetFlow data') == 1
