# -*- coding: utf-8 -*-
"""Tests for UnifiGateway lifecycle — stop/restart must not require [gateway]."""
import sys
from unittest.mock import patch, MagicMock

import pytest


@pytest.fixture
def _mock_daemon():
    """Replace Daemon base class with a stub that works on Windows."""
    class FakeDaemon:
        def __init__(self, pidfile='_.pid', **kw):
            self.pidfile = pidfile

        def stop(self):
            import os
            from signal import SIGTERM
            try:
                with open(self.pidfile, 'r') as pf:
                    pid = int(pf.read().strip())
            except (IOError, FileNotFoundError):
                pid = None
            if not pid:
                return
            try:
                os.kill(pid, SIGTERM)
            except OSError:
                if os.path.exists(self.pidfile):
                    os.remove(self.pidfile)

        def restart(self):
            self.stop()
            self.start()

        def start(self):
            pass

    with patch.dict(sys.modules, {'daemon': MagicMock(Daemon=FakeDaemon)}):
        if 'unifi_gateway' in sys.modules:
            del sys.modules['unifi_gateway']
        import unifi_gateway
        yield unifi_gateway
    if 'unifi_gateway' in sys.modules:
        del sys.modules['unifi_gateway']


class TestStopWithoutGatewaySection:
    """The stop command only needs [global].pid_file to send SIGTERM.
    It must never touch the data collector or require [gateway]."""

    def test_init_without_gateway_section(self, tmp_path, _mock_daemon):
        conf = tmp_path / 'minimal.conf'
        conf.write_text('[global]\npid_file = %s\n' % (tmp_path / 'test.pid'))

        with patch.object(_mock_daemon, 'CONFIG_FILE', str(conf)):
            gw = _mock_daemon.UnifiGateway()

        assert gw.datacollector is None
        assert gw._unhandled == {}

    def test_stop_reads_pidfile_and_kills(self, tmp_path, _mock_daemon):
        pid_file = tmp_path / 'test.pid'
        conf = tmp_path / 'minimal.conf'
        conf.write_text('[global]\npid_file = %s\n' % pid_file)
        pid_file.write_text('99999\n')

        with patch.object(_mock_daemon, 'CONFIG_FILE', str(conf)):
            gw = _mock_daemon.UnifiGateway()

        with patch('os.kill') as mock_kill:
            mock_kill.side_effect = OSError('No such process')
            gw.stop()

        mock_kill.assert_called_once_with(99999, 15)  # SIGTERM = 15

    def test_restart_without_gateway_section(self, tmp_path, _mock_daemon):
        conf = tmp_path / 'minimal.conf'
        conf.write_text('[global]\npid_file = %s\n' % (tmp_path / 'test.pid'))

        with patch.object(_mock_daemon, 'CONFIG_FILE', str(conf)):
            gw = _mock_daemon.UnifiGateway()

        with patch.object(gw, 'start'):
            gw.restart()

        assert gw.datacollector is None


class TestRunInitializesCollector:
    """run() must initialize the collector before entering the inform loop."""

    def test_run_calls_init_collector(self, tmp_path, _mock_daemon):
        conf = tmp_path / 'full.conf'
        conf.write_text(
            '[global]\npid_file = %s\n'
            'disable_broadcast = True\n'
            '[gateway]\n'
            'is_adopted = False\n'
            'ports = []\n'
            'firmware = 4.4.57.5578372\n'
            % (tmp_path / 'test.pid')
        )
        with patch.object(_mock_daemon, 'CONFIG_FILE', str(conf)):
            gw = _mock_daemon.UnifiGateway()

        assert gw.datacollector is None

        with patch.object(gw, '_init_collector') as mock_init:
            gw.run()

        mock_init.assert_called_once()


class TestSystemCfgDhcpSyncHook:
    """setparam system_cfg goes to the OpenWrt DHCP sync only when [openwrt] enables it."""

    def _gateway(self, tmp_path, module, openwrt=''):
        conf = tmp_path / 'gw.conf'
        conf.write_text(f"[global]\npid_file = {tmp_path / 'test.pid'}\n[provisioned]\n{openwrt}")
        with patch.object(module, 'CONFIG_FILE', str(conf)), \
             patch.object(module, 'UNHANDLED_LOG', str(tmp_path / 'unhandled.json')):
            gw = module.UnifiGateway()
        gw._save_config = MagicMock()
        gw._record_unhandled = MagicMock()
        return gw

    def test_disabled_sync_records_unhandled(self, tmp_path, _mock_daemon):
        gw = self._gateway(tmp_path, _mock_daemon)
        gw.dhcp_sync.apply = MagicMock()
        gw._handle_response({'_type': 'setparam', 'system_cfg': '{"udapi": {}}'})
        gw.dhcp_sync.apply.assert_not_called()
        assert gw._record_unhandled.call_args[0][1] == 'system_cfg'

    def test_enabled_sync_applies_and_errors_are_contained(self, tmp_path, _mock_daemon):
        gw = self._gateway(tmp_path, _mock_daemon, '[openwrt]\ndhcp_sync_enabled = true\n')
        gw.dhcp_sync.apply = MagicMock(side_effect=_mock_daemon.DhcpSyncError('bad'))
        gw._handle_response({'_type': 'setparam', 'system_cfg': '{"udapi": {}}'})
        gw.dhcp_sync.apply.assert_called_once_with('{"udapi": {}}')
        gw._record_unhandled.assert_not_called()
        assert gw.config.get('provisioned', 'system_cfg') == '{"udapi": {}}'


class TestCleanShutdown:
    """A stop signal must end run() at once (procd SIGKILLs after its term timeout)."""

    def test_signal_interrupts_inform_wait(self, tmp_path, _mock_daemon):
        import time
        conf = tmp_path / 'gw.conf'
        conf.write_text('[global]\npid_file = %s\n[gateway]\nis_adopted = True\n[provisioned]\n'
                        % (tmp_path / 'test.pid'))
        with patch.object(_mock_daemon, 'CONFIG_FILE', str(conf)), \
             patch.object(_mock_daemon, 'UNHANDLED_LOG', str(tmp_path / 'unhandled.json')):
            gw = _mock_daemon.UnifiGateway()
            gw.interval = 30

            def inform_then_stop(data):
                gw._handle_signal(15, None)          # SIGTERM arrives during the cycle
                return {'_type': 'noop'}

            with patch.object(_mock_daemon, 'create_collector', return_value=MagicMock()), \
                 patch.object(_mock_daemon, 'create_inform', return_value=b''), \
                 patch('signal.signal'), \
                 patch.object(gw, '_send_inform', side_effect=inform_then_stop):
                start = time.monotonic()
                gw.run()
                elapsed = time.monotonic() - start
        assert elapsed < 2, f'run() kept sleeping after the stop signal ({elapsed:.1f}s)'


class TestWaitForAdoption:
    """With UNIFI_ADOPT_URL, run() keeps asking until someone clicks Adopt instead of exiting."""

    PENDING = {'_type': 'httperror', 'code': '404', 'msg': 'Not Found'}
    ADOPTED = {'_type': 'setparam', 'mgmt_cfg': 'cfgversion=1\nauthkey=abc\n'}
    REJECTED = {'_type': 'httperror', 'code': '400', 'msg': 'Bad Request'}

    def _run(self, tmp_path, module, monkeypatch, answers, broadcast=False, save=None):
        """Run until the answers are used up. Returns (gateway, waits between tries, log messages)."""
        monkeypatch.setenv('UNIFI_ADOPT_URL', 'http://controller:8080/inform')
        monkeypatch.delenv('UNIFI_ADOPT_KEY', raising=False)
        conf = tmp_path / 'gw.conf'
        conf.write_text('[global]\npid_file = %s\ndisable_broadcast = %s\n[gateway]\nis_adopted = False\n'
                        '[provisioned]\n' % (tmp_path / 'test.pid', not broadcast))
        answers, waits, logs = iter(answers), [], []
        with patch.object(module, 'CONFIG_FILE', str(conf)), \
             patch.object(module, 'UNHANDLED_LOG', str(tmp_path / 'unhandled.json')), \
             patch.object(module, 'create_collector', return_value=MagicMock()) as collector, \
             patch.object(module, 'create_inform', return_value=b''), \
             patch('signal.signal'):
            gw = module.UnifiGateway()

            def send(data):
                gw.sent += 1
                answer = next(answers, None)
                if answer is None:
                    gw._handle_signal(15, None)
                    return {'_type': 'noop'}
                if isinstance(answer, Exception):
                    raise answer
                return answer

            gw._send_inform = send
            gw._stop = MagicMock(wait=waits.append)
            gw._send_broadcast = MagicMock()
            gw._save_config = MagicMock(side_effect=save)
            gw.sent = 0
            gw.collector = collector.return_value
            for level in ('info', 'warning', 'error', 'critical'):
                monkeypatch.setattr(module.logger, level, lambda m, *a, **k: logs.append(m % a if a else m))
            monkeypatch.setattr(module.logger, 'log', lambda level, m, *a: logs.append(m % a if a else m))
            gw.run()
        return gw, waits, logs

    def test_adopts_in_the_same_process_once_clicked(self, tmp_path, _mock_daemon, monkeypatch):
        gw, waits, logs = self._run(tmp_path, _mock_daemon, monkeypatch, [self.PENDING] * 3 + [self.ADOPTED])
        assert gw.config.getboolean('gateway', 'is_adopted')
        assert gw.config.get('gateway', 'key') == 'abc'
        assert waits[:3] == [10, 10, 10]
        assert sum('click Adopt' in m for m in logs) == 1           # said once, not on every try
        assert any('starting inform loop' in m for m in logs)
        assert gw._save_config.call_count == 2                      # the URL, then the adoption
        assert gw.collector.update.call_count == 1                  # only the inform loop reads the router

    def test_backs_off_on_errors_and_recovers(self, tmp_path, _mock_daemon, monkeypatch):
        down = {'_type': 'urlerror', 'msg': 'refused'}
        gw, waits, logs = self._run(tmp_path, _mock_daemon, monkeypatch, [
            down, down, ConnectionResetError('reset'), down, self.PENDING, self.REJECTED, self.PENDING, self.ADOPTED])
        assert gw.config.getboolean('gateway', 'is_adopted')
        assert waits[:7] == [10, 20, 40, 60, 10, 10, 10]
        assert any('reset' in m for m in logs) and any('Authentication failed' in m for m in logs)

    def test_stop_signal_ends_the_wait(self, tmp_path, _mock_daemon, monkeypatch):
        gw, waits, logs = self._run(tmp_path, _mock_daemon, monkeypatch, [self.PENDING])
        assert not gw.config.getboolean('gateway', 'is_adopted')
        assert len(waits) == 1
        assert not any('Device adopted' in m or 'Not adopted' in m for m in logs)

    def test_does_not_adopt_until_the_config_can_be_saved(self, tmp_path, _mock_daemon, monkeypatch):
        broken = PermissionError(13, 'Permission denied')
        gw, waits, logs = self._run(tmp_path, _mock_daemon, monkeypatch, [self.ADOPTED],
                                    save=[broken, broken, None, None])
        assert gw.sent == 2                                         # the adoption, then the inform loop
        assert waits[:2] == [10, 20]
        assert sum('Not adopting' in m and 'Permission denied' in m for m in logs) == 1
        assert gw.config.getboolean('gateway', 'is_adopted')

    def test_broadcasts_while_waiting_when_enabled(self, tmp_path, _mock_daemon, monkeypatch):
        gw, _, _ = self._run(tmp_path, _mock_daemon, monkeypatch, [self.PENDING, self.ADOPTED], broadcast=True)
        assert gw._send_broadcast.call_count == 2
        assert gw.config.getboolean('gateway', 'is_adopted')


class TestAtomicWrite:

    def test_replaces_and_keeps_mode(self, tmp_path, _mock_daemon):
        import os
        target = tmp_path / 'gw.conf'
        target.write_text('old')
        os.chmod(target, 0o600)
        _mock_daemon._atomic_write(str(target), lambda f: f.write('new'))
        assert target.read_text() == 'new'
        assert os.stat(target).st_mode & 0o777 == 0o600
        assert [p.name for p in tmp_path.iterdir()] == ['gw.conf']   # no temp file left

    def test_failure_keeps_old_file(self, tmp_path, _mock_daemon):
        target = tmp_path / 'gw.conf'
        target.write_text('old')

        def broken(f):
            f.write('half')
            raise RuntimeError('killed mid-write')

        with pytest.raises(RuntimeError):
            _mock_daemon._atomic_write(str(target), broken)
        assert target.read_text() == 'old'
        assert [p.name for p in tmp_path.iterdir()] == ['gw.conf']
