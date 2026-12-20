"""Tunnel model and real Gio subprocess lifecycle regressions."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from gi.repository import GLib
from cftm.config import Config
from cftm.tunnel import STATE_ERROR, STATE_RUNNING, STATE_STARTING, STATE_STOPPED, TunnelConfig, TunnelManager, TunnelProcess, normalize_hostname, summarize_error


def wait_until(predicate, timeout=4):
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if context.pending():
            context.iteration(False)
        if predicate():
            return True
        time.sleep(0.01)
    return False


class TunnelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manager = TunnelManager(Config(Path(self.tmp.name) / 'config.json'))
        self.procs = []
        self.addCleanup(self.cleanup_processes)

    def cleanup_processes(self):
        for proc in self.procs:
            proc.stop(force=True)
        wait_until(lambda: all(not p.is_active() for p in self.procs))

    def script(self, body):
        path = Path(self.tmp.name) / 'fake-cloudflared'
        path.write_text('#!/usr/bin/python3\n' + body)
        path.chmod(0o755)
        return str(path)

    def proc(self):
        proc = self.manager.add(TunnelConfig(hostname='tcp.example.com'))
        self.procs.append(proc)
        return proc

    def test_ipv6_listener(self):
        for host in ('::1', '[::1]', '0:0:0:0:0:0:0:1'):
            cfg = TunnelConfig(hostname='tcp.example.com', listen_host=host, port=2222)
            with self.subTest(host=host):
                self.assertEqual(cfg.build_argv('cloudflared')[-1], f'[{host.strip("[]")}]:2222')
                self.assertIn(f'[{host.strip("[]")}]:2222', cfg.command_string())

    def test_listen_label_and_fallback_command(self):
        cases = [('::1', '[::1]:2222'), ('', '127.0.0.1:2222'), ('localhost', 'localhost:2222'),
                 ('http://x', 'http://x:2222')]
        for host, label in cases:
            cfg = TunnelConfig(hostname='tcp.example.com', listen_host=host, port=2222)
            with self.subTest(host=host):
                self.assertEqual(cfg.listen_label, label)
        bad = TunnelConfig(hostname='a b', listen_host='::1', port=2222, extra_args='   ')
        self.assertTrue(bad.command_string().endswith("--url '[::1]:2222'"))
        bad_with_extra = TunnelConfig(hostname='a b', listen_host='::1', port=2222,
                                      extra_args='--no-autoupdate --loglevel debug')
        self.assertTrue(bad_with_extra.command_string().endswith("--url '[::1]:2222' --no-autoupdate --loglevel debug"))

    def test_from_dict_rejects_boolean_port_and_normalizes_fields(self):
        cfg = TunnelConfig.from_dict({'id': '  abc  ', 'port': True, 'listen_host': '   '})
        self.assertEqual(cfg.id, 'abc')
        self.assertEqual(cfg.port, 21128)
        self.assertEqual(cfg.listen_host, '127.0.0.1')

    def test_normalize_hostname_strips_url_parts_and_rejects_ip(self):
        for raw, want in [('tcp.example.com', 'tcp.example.com'), (' HTTPS://Tcp.Example.com:8443/a?b#c ', 'Tcp.Example.com'),
                          ('tcp.example.com.', 'tcp.example.com'), ('a.b1', 'a.b1'),
                          # 带协议的 URL：userinfo 被剥离，端口/路径照旧处理
                          ('https://user@Tcp.Example.com', 'Tcp.Example.com'),
                          ('ssh://git:p%40ss@tcp.example.com:22/x?y#z', 'tcp.example.com'),
                          ('https://a@b@tcp.example.com', 'tcp.example.com'),
                          # 空的 0x 标签不是数字：只有整个主机名都像 IP 时才拒绝
                          ('ssh.example.0x', 'ssh.example.0x'), ('0x.example.com', '0x.example.com')]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_hostname(raw), want)
        for bad in ['', '  ', 'localhost', 'a_b.example.com', '-a.example.com', 'a..b.com', 'a b.example.com',
                    'user@tcp.example.com', '1.2.3.4', 'https://127.0.0.1:22/', '2130706433', '0x7f.1',
                    '[::1]', '[::1]:22', '::1', 'fe80::1', ('a' * 64) + '.example.com',
                    # 裸 user@host 仍然拒绝；URL 去掉 userinfo 后若是 IP 同样拒绝
                    'https://user@127.0.0.1', 'https://user@[::1]:22', 'https://@', 'https://user@',
                    # 0x / 十六进制变体：全是数字/十六进制标签时按 IP 处理
                    '0x', '1.2.3.0x', '0x.0x', '0x7f.0x1', '1.2.3.0X1F']:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_hostname(bad)
                with self.assertRaises(ValueError):
                    TunnelConfig(hostname=bad).build_argv('cloudflared')

    def test_normalize_hostname_error_kinds(self):
        for raw, fragment in [(None, '不能为空'), ('  ', '不能为空'), (123, '完整域名'), (b'a.example.com', '完整域名'),
                              ('1.2.3.4', 'IP'), ('1.2.3.0x', 'IP'), ('a_b.example.com', '完整域名')]:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    normalize_hostname(raw)
                self.assertIn(fragment, str(ctx.exception))

    def test_from_dict_migrates_url_hostnames(self):
        self.assertEqual(TunnelConfig.from_dict({'hostname': 'https://ssh.example.com/'}).hostname, 'ssh.example.com')
        self.assertEqual(TunnelConfig.from_dict({'hostname': '1.2.3.4'}).hostname, '1.2.3.4')

    def test_from_dict_only_enables_autostart_for_explicit_truthy_values(self):
        # bool("false") 是 True：字符串 "false" 不能反而打开自动连接
        cases = [(True, True), (False, False), ('true', True), (' TRUE ', True),
                 ('yes', True), ('on', True), ('1', True), ('false', False),
                 ('no', False), ('off', False), ('0', False), ('', False),
                 (None, False), ([], False), ({}, False), (1, True), (0, False)]
        for raw, want in cases:
            with self.subTest(raw=raw):
                self.assertIs(TunnelConfig.from_dict({'autostart': raw}).autostart, want)
        self.assertFalse(TunnelConfig().autostart)

    def test_tunnel_ids_round_trip_through_gtk_action_targets(self):
        config = self.manager.config
        config.set('tunnels', [{'id': '原件'}, {'id': '原件\x00副本'}, {'id': '\ud800'}])
        manager = TunnelManager(config)
        added = manager.add(TunnelConfig(id='原件\x00新增'))
        for proc in manager.procs:
            target = GLib.Variant.new_string(proc.config.id).unpack()
            self.assertIs(manager.get(target), proc)
        manager.remove(GLib.Variant.new_string(added.config.id).unpack())
        self.assertIs(manager.get('原件'), manager.procs[0])
        self.assertIsNone(manager.get(added.config.id))
        self.assertTrue(config.last_save_ok)

    def test_bulk_load_retries_collisions_and_keeps_order(self):
        data = {'tunnels': [{'id': 'first'}, {'id': 'first'}, {'id': 'second'}]}
        with patch('cftm.tunnel.uuid.uuid4', side_effect=[
            Mock(hex='first'), Mock(hex='second'), Mock(hex='third'),
        ]):
            manager = TunnelManager(data)
        self.assertEqual([p.config.id for p in manager.procs], ['first', 'second', 'third'])
        for proc in manager.procs:
            self.assertIs(manager.get(proc.config.id), proc)

    def test_active_count_is_current_during_notifications_and_removal(self):
        first, second = self.proc(), self.proc()
        counts = []
        self.manager.connect('state-changed', lambda mgr, *_: counts.append(mgr.active_count))
        first._set_state(STATE_STARTING)
        first._set_state(STATE_RUNNING)
        second._set_state(STATE_STARTING)
        second._set_state(STATE_ERROR)
        second.emit('state-changed', STATE_ERROR)
        self.assertEqual(counts, [1, 1, 2, 1, 1])
        self.manager.remove(first.config.id)
        self.assertEqual(self.manager.active_count, 0)
        first._set_state(STATE_STOPPED)
        self.assertEqual(self.manager.active_count, 0)
        self.assertFalse(self.manager._retiring)

    def test_reused_id_only_forwards_the_current_process(self):
        old = self.proc()
        tid = old.config.id
        self.manager.remove(tid)
        self.assertIsNone(self.manager.get(tid))
        current = self.manager.add(TunnelConfig(id=tid))
        self.manager.update(TunnelConfig(id=tid, name='edited'))
        self.assertIs(self.manager.get(tid), current)
        events = []
        self.manager.connect('state-changed', lambda _, key, state: events.append((key, state)))
        old._set_state(STATE_ERROR)
        current._set_state(STATE_ERROR)
        self.assertEqual(events, [(tid, STATE_ERROR)])

    def test_duplicate_running_tunnel_gets_a_free_port(self):
        proc = self.proc()
        proc.state = STATE_RUNNING
        try:
            copy = self.manager.duplicate(proc.config.id)
            self.assertIsNotNone(copy)
            self.assertNotEqual(copy.config.port, proc.config.port)
            self.assertIsNone(self.manager.port_conflict(copy.config))
            self.assertEqual(copy.config.hostname, proc.config.hostname)
            self.assertFalse(copy.config.autostart)
        finally:
            proc.state = STATE_STOPPED

    def test_duplicate_port_wraps_within_unprivileged_range(self):
        proc = self.manager.add(TunnelConfig(hostname='tcp.example.com', port=65535))
        self.procs.append(proc)
        proc.state = STATE_RUNNING
        try:
            copy = self.manager.duplicate(proc.config.id)
            self.assertEqual(copy.config.port, 1024)
            self.assertIsNone(self.manager.port_conflict(copy.config))
        finally:
            proc.state = STATE_STOPPED

    def test_duplicate_stopped_tunnel_keeps_its_port(self):
        proc = self.proc()
        copy = self.manager.duplicate(proc.config.id)
        self.assertIsNotNone(copy)
        self.assertEqual(copy.config.port, proc.config.port)

    def test_invalid_arguments_are_rejected_before_spawn(self):
        for field, value in [('hostname', 'tcp\texample.com'), ('hostname', 'tcp\x00.example.com'),
                             ('hostname', '-flag.example.com'), ('hostname', 'https://tcp.example.com/path'),
                             ('listen_host', 'http://localhost'), ('listen_host', '[::1'),
                             ('listen_host', '-127.0.0.1'),
                             ('listen_host', 'localhost:8080'), ('extra_args', '--token a\x00b')]:
            cfg = TunnelConfig(hostname='tcp.example.com')
            setattr(cfg, field, value)
            with self.subTest(field=field, value=value):
                with self.assertRaises(ValueError):
                    cfg.build_argv('cloudflared')
                proc = TunnelProcess(cfg)
                with patch('cftm.tunnel.Gio.SubprocessLauncher.new') as launcher:
                    proc.start('cloudflared')
                launcher.assert_not_called()
                self.assertEqual(proc.state, STATE_ERROR)

    def test_deleted_process_is_still_killed_at_shutdown(self):
        proc = self.proc()
        proc.start(self.script('import signal,time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint("READY", flush=True)\ntime.sleep(60)\n'))
        self.assertTrue(wait_until(lambda: any('READY' in line for line in proc.log_lines())))
        child = proc._proc
        pid = int(child.get_identifier())
        self.manager.remove(proc.config.id)
        self.assertIsNone(self.manager.get(proc.config.id))
        self.manager.stop_all(force=True)
        self.assertTrue(wait_until(lambda: not proc.is_active(), timeout=1.5))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertFalse(self.manager._retiring)

    def test_retiring_process_keeps_port_reserved(self):
        proc = self.proc()
        proc.start(self.script('import time\nprint("READY", flush=True)\ntime.sleep(60)\n'))
        self.assertTrue(wait_until(lambda: any('READY' in line for line in proc.log_lines())))
        self.manager.remove(proc.config.id)
        self.assertIs(self.manager.port_conflict(TunnelConfig(hostname='other.example.com')), proc)
        self.assertTrue(wait_until(lambda: not proc.is_active()))
        self.assertFalse(self.manager._retiring)

    def test_bracketed_ipv6_conflict(self):
        proc = self.proc()
        proc.config.listen_host = '::1'
        proc.state = STATE_RUNNING
        self.assertIs(self.manager.port_conflict(TunnelConfig(listen_host='[::1]')), proc)
        proc.state = STATE_STOPPED

    def test_invalid_utf8_does_not_stop_log_reader(self):
        proc = self.proc()
        proc.start(self.script('import os\nos.write(1, b"bad\\xff\\nlast error\\n")\nraise SystemExit(7)\n'))
        self.assertTrue(wait_until(lambda: proc.state == STATE_ERROR))
        self.assertTrue(any('bad\ufffd' in line for line in proc.log_lines()))
        self.assertTrue(any('last error' in line for line in proc.log_lines()))

    def test_nul_does_not_truncate_live_or_saved_logs(self):
        proc = self.proc()
        live = []
        proc.connect('log-line', lambda _proc, line: live.append(line))
        proc._line_buffer.extend(b'ERR before\x00after')
        proc._flush_log_line()
        self.assertEqual(live, proc.log_lines())
        self.assertTrue(live[0].endswith('ERR before\ufffdafter'))
        self.assertEqual(proc.last_error, 'ERR before\ufffdafter')

    def test_stale_promotion_does_not_change_new_process(self):
        proc = self.proc()
        old, new = object(), object()
        proc._proc, proc.state = new, STATE_STARTING
        proc._promote_running(old)
        self.assertEqual(proc.state, STATE_STARTING)
        proc._proc, proc.state = None, STATE_STOPPED

    def test_listener_log_after_stop_does_not_promote(self):
        proc = self.proc()
        proc.state, proc._stopping = STATE_STARTING, True
        stream = Mock()
        stream.read_bytes_finish.return_value = GLib.Bytes.new(b'listening on 127.0.0.1:2222\n')
        proc._stream = stream
        with patch.object(proc, '_read_next'):
            proc._on_read(stream, None, None)
        self.assertEqual(proc.state, STATE_STARTING)
        proc.state, proc._stream = STATE_STOPPED, None

    def test_listener_line_before_bind_failure_never_reports_running(self):
        # cloudflared 先打印 Start Websocket listener 再 bind，端口被占用时紧接着报错退出
        proc = self.proc()
        states = []
        proc.connect('state-changed', lambda _p, st: states.append(st))
        proc.start(self.script(
            'import os\n'
            'os.write(1, b"2026-01-01T00:00:00Z INF Start Websocket listener host=127.0.0.1:21128\\n")\n'
            'os.write(1, b"2026-01-01T00:00:00Z ERR Error on Websocket listener error=address already in use\\n")\n'
            'os._exit(1)\n'))
        self.assertTrue(wait_until(lambda: proc.state == STATE_ERROR))
        self.assertEqual(states, [STATE_STARTING, STATE_ERROR])
        self.assertIn('address already in use', proc.last_error)

    def test_listener_line_promotes_once_the_process_survives_the_grace(self):
        proc = self.proc()
        with patch.object(TunnelProcess, 'LISTENER_GRACE_MS', 50):
            proc.start(self.script(
                'import os, time\n'
                'os.write(1, b"INF Start Websocket listener host=127.0.0.1:21128\\n")\n'
                'time.sleep(30)\n'))
            # 2 秒内就绪，说明走的是这条日志而不是 2.5 秒的兜底定时器
            self.assertTrue(wait_until(lambda: proc.state == STATE_RUNNING, timeout=2))

    def test_exit_log_tells_signals_from_exit_codes(self):
        proc = self.proc()
        proc.start(self.script('import time\nprint("ready", flush=True)\ntime.sleep(30)\n'))
        self.assertTrue(wait_until(lambda: any('ready' in line for line in proc.log_lines())))
        proc.stop()
        self.assertTrue(wait_until(lambda: proc.state == STATE_STOPPED))
        self.assertTrue(proc.log_lines()[-1].endswith('[进程已被信号 SIGTERM 终止]'))
        proc.start(self.script('raise SystemExit(3)\n'))
        self.assertTrue(wait_until(lambda: proc.state == STATE_ERROR))
        self.assertTrue(proc.log_lines()[-1].endswith('[进程已退出，状态码 3]'))

    def test_eof_finishes_without_busy_reading_or_fallback(self):
        proc = self.proc()
        with patch.object(proc, '_read_next', wraps=proc._read_next) as read:
            proc.start(self.script('import os\nos.write(1, b"first\\n\\nlast")\n'))
            self.assertTrue(wait_until(lambda: not proc.is_active(), timeout=1))
            self.assertLess(read.call_count, 10)
        self.assertTrue(any(line.endswith('first') for line in proc.log_lines()))
        self.assertTrue(any(line.endswith('last') for line in proc.log_lines()))

    def test_long_unterminated_log_line_is_bounded(self):
        proc = self.proc()
        proc.start(self.script('import os\nos.write(1, b"x" * (1024 * 1024) + b"\\nlast\\n")\n'))
        self.assertTrue(wait_until(lambda: not proc.is_active()))
        self.assertLess(max(map(len, proc.log_lines())), 70000)
        self.assertTrue(any(line.endswith('last') for line in proc.log_lines()))

    def test_utf8_split_across_reads_is_preserved(self):
        proc = self.proc()
        proc.start(self.script('import os,time\nos.write(1, b"\\xe4")\ntime.sleep(0.1)\nos.write(1, b"\\xb8\\xad\\n")\n'))
        self.assertTrue(wait_until(lambda: not proc.is_active()))
        self.assertTrue(any(line.endswith('中') for line in proc.log_lines()))

    def test_old_read_does_not_contaminate_new_process(self):
        proc = self.proc()
        stream = Mock()
        stream.read_bytes_finish.return_value = GLib.Bytes.new(b'old process\n')
        proc._stream = Mock()
        proc._line_buffer.extend(b'new process')
        proc._on_read(stream, None, None)
        self.assertEqual(proc._line_buffer, b'new process')
        self.assertEqual(proc.log_lines(), [])
        proc._stream = None

    def test_exited_process_is_not_promoted_while_draining_logs(self):
        proc = self.proc()
        proc._proc = object()
        proc.state = STATE_STARTING
        proc._pending_exit = 1
        proc._promote_running(proc._proc)
        self.assertEqual(proc.state, STATE_STARTING)
        proc._proc, proc.state = None, STATE_STOPPED

    def test_repeated_stop_signals_the_child_once(self):
        proc = self.proc()
        child = Mock()
        proc._proc, proc.state = child, STATE_RUNNING
        try:
            with (
                patch('cftm.tunnel.GLib.timeout_add_seconds', return_value=42) as timer,
                patch('cftm.tunnel.GLib.source_remove') as remove,
            ):
                proc.stop()
                proc.stop()
                proc.stop(force=True)
                self.assertEqual(sum('正在断开' in line for line in proc.log_lines()), 1)
            child.send_signal.assert_called_once()
            child.force_exit.assert_called_once()
            timer.assert_called_once()
            remove.assert_called_once_with(42)
        finally:
            proc._proc, proc.state, proc._stopping = None, STATE_STOPPED, False

    def test_stop_after_exit_does_not_hide_the_crash(self):
        proc = self.proc()
        child = Mock()
        proc._proc, proc.state, proc._pending_exit = child, STATE_RUNNING, 3
        proc.stop()
        child.send_signal.assert_not_called()
        self.assertFalse(proc._stopping)
        proc._finish_exit()
        self.assertEqual(proc.state, STATE_ERROR)

    def test_retiring_process_blocks_same_id_conflict_and_reuses_fresh_id(self):
        proc = self.proc()
        old_id = proc.config.id
        proc.state = STATE_RUNNING
        self.manager.remove(old_id)
        try:
            same_id_cfg = TunnelConfig(id=old_id, hostname='tcp.example.com', port=proc.config.port)
            self.assertIs(self.manager.port_conflict(same_id_cfg), proc)
            added = self.manager.add(same_id_cfg)
            self.assertNotEqual(added.config.id, old_id)
        finally:
            self.manager._retiring.discard(proc)
            proc.state = STATE_STOPPED

    def test_finish_exit_cancels_promote_and_exit_timers(self):
        proc = self.proc()
        proc._promote_timer = GLib.timeout_add(60000, lambda: False)
        proc._exit_timer = GLib.timeout_add(60000, lambda: False)
        proc.state = STATE_STARTING
        proc._finish_exit(0)
        self.assertIsNone(proc._promote_timer)
        self.assertIsNone(proc._exit_timer)

    def test_fatal_and_usage_logs_update_last_error(self):
        for line in ('2026-01-01T00:00:00Z FTL failed to bind',
                     'Incorrect Usage: flag provided but not defined: -foo'):
            proc = self.proc()
            proc._line_buffer.extend(line.encode('utf-8'))
            proc._flush_log_line()
            self.assertEqual(proc.last_error, line)

    def test_error_summary_keeps_the_reason_within_toast_length(self):
        prefix = '2026-01-01T00:00:00Z ERR Error on Websocket listener error="failed to start forwarding server: '
        for reason in ('address already in use', 'permission denied'):
            line = f'{prefix}listen tcp 127.0.0.1:21128: bind: {reason}"'
            self.assertNotIn(reason, line[:80])
            self.assertIn(reason, summarize_error(line)[:80])
        self.assertEqual(
            summarize_error('2026-01-01T08:00:00+08:00 ERR failed to connect to origin error="bad handshake"'),
            'failed to connect to origin error="bad handshake"')
        for line in ('Incorrect Usage: flag provided but not defined: -foo', '隧道配置无效: 端口必须在 1 到 65535 之间', ''):
            self.assertEqual(summarize_error(line), line)

    def test_repeated_invalid_start_still_emits_error_signal(self):
        proc = TunnelProcess(TunnelConfig(hostname='bad host'))
        states = []
        proc.connect('state-changed', lambda _p, st: states.append(st))
        proc.start('cloudflared')
        proc.start('cloudflared')
        self.assertEqual(states, [STATE_ERROR, STATE_ERROR])

    def test_on_exit_cancels_kill_and_promote_timers_before_eof(self):
        proc = self.proc()
        child = Mock()
        child.get_if_exited.return_value = True
        child.get_exit_status.return_value = 0
        proc._proc, proc.state = child, STATE_STARTING
        proc._stream, proc._eof = object(), False
        proc._kill_timer = GLib.timeout_add(60000, lambda: False)
        proc._promote_timer = GLib.timeout_add(60000, lambda: False)
        proc._on_exit(child, None)
        self.assertIsNone(proc._kill_timer)
        self.assertIsNone(proc._promote_timer)
        self.assertEqual(proc._pending_exit, 0)
        proc._force_kill(child)
        child.force_exit.assert_not_called()
        proc._finish_exit()

    def test_listener_and_conflict_edge_cases(self):
        cfg = TunnelConfig(hostname='tcp.example.com', port=True)
        with self.assertRaises(ValueError):
            cfg.build_argv('cloudflared')
        bad = TunnelConfig(hostname=None, listen_host=None, port=2222)
        self.assertEqual(bad.listen_label, '127.0.0.1:2222')
        self.assertIn("127.0.0.1:2222", bad.command_string())

        proc = self.proc()
        proc.config.listen_host = '::ffff:127.0.0.1'
        proc.state = STATE_RUNNING
        self.assertIs(self.manager.port_conflict(TunnelConfig(listen_host='localhost.')), proc)
        proc.state = STATE_STOPPED
