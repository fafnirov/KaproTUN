"""Connection and subscription regressions. No live tunnel or OS settings."""
import hashlib
import http.client
import json
import os
import socket
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication

from kapro_tun.core import (
    controller, dns_health, linux_tun_route as linux, paths, proxy_session,
    sing_box_config as config, sing_box_process as engine, storage,
    subscription as sub, system_proxy as mac,
)
from kapro_tun.core.desktop_experience import favorite_key, migrate_favorites
from kapro_tun.core.parser import parse
from kapro_tun.gui import sub_workers, subscription_autorefresh as auto


class ConnectionTests(unittest.TestCase):
    def test_busy_ports_follow_config_and_live_process(self):
        with ExitStack() as stack:
            stack.enter_context(patch.object(config, "ports", config.LocalPorts()))
            stack.enter_context(patch.object(engine, "_live_engine", None))
            for port in config.LocalPorts():
                sock = stack.enter_context(socket.socket())
                try:
                    sock.bind(("127.0.0.1", port))
                    sock.listen()
                except OSError:
                    # An existing listener already occupies the preferred port.
                    sock.close()
            config.select_ports(True)
            self.assertTrue(set(config.ports).isdisjoint(config.LocalPorts()))
            self.assertEqual(len(set(config.ports)), 3)
            cfg = parse("trojan://demo@vpn.example:443#test")
            data = config.build_proxy_config(cfg, [], api_secret="demo")
            self.assertEqual([i["listen_port"] for i in data["inbounds"]],
                             [config.ports.proxy, config.ports.health])
            self.assertEqual(data["experimental"]["clash_api"]["external_controller"],
                             f"127.0.0.1:{config.ports.api}")
            self.assertEqual(config.build_config(cfg, [])["inbounds"][1]["listen_port"],
                             config.ports.health)
            proc = engine.SingBoxProcess()
            proc._proc = Mock()
            proc._proc.poll.return_value = None
            proc.mark_live()
            self.assertEqual(engine.live_health_port(), config.ports.health)
            proc._proc.poll.return_value = 1
            self.assertIsNone(engine.live_health_port())

    def test_https_probe_uses_connect_even_with_no_proxy(self):
        with patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}), \
                patch.object(http.client.HTTPSConnection, "connect", autospec=True,
                             side_effect=OSError("test")) as connect:
            self.assertFalse(dns_health.singbox_outbound_probe("http://127.0.0.1:49123"))
            attempts = [call.args[0] for call in connect.call_args_list]
            self.assertTrue(attempts)
            for conn in attempts:
                self.assertEqual((conn.host, conn.port), ("127.0.0.1", 49123))
                self.assertTrue(conn._tunnel_host)

    def test_exit_during_probe_cannot_confirm_connection(self):
        mgr = object.__new__(controller.ConnectionManager)
        mgr.sing_box_process = Mock()
        mgr.sing_box_process.is_running.side_effect = [True, False]
        with patch.object(dns_health, "probe", return_value=True), \
                patch.object(dns_health, "singbox_outbound_probe", return_value=True):
            self.assertFalse(mgr._wait_for_singbox_ready())

    def test_old_log_reader_cannot_append_to_new_session(self):
        proc = engine.SingBoxProcess()
        old = Mock(stdout=["old fatal"])
        proc._proc = Mock(stdout=["new error"])
        proc._read_loop(old)
        proc._read_loop()
        self.assertEqual(proc.recent_logs(), ["new error"])

    def test_partial_mac_settings_rolled_back_and_dynamic_port_recovered(self):
        state = {"services": {"Wi-Fi": {}, "LAN": {}}}
        ours = {"enabled": "Yes", "server": "127.0.0.1", "port": "49120"}
        off = {"enabled": "No"}
        def query(service, verb):
            if verb == "-getautoproxyurl" or (service == "Wi-Fi" and verb == "-getwebproxy"):
                return off
            return ours

        with tempfile.TemporaryDirectory() as temp, \
                patch.object(paths, "proxy_recovery_file", return_value=Path(temp) / "proxy"), \
                patch.object(mac, "get_state", return_value=state), \
                patch.object(mac, "set_proxy"), patch.object(mac, "restore") as restore, \
                patch.object(mac, "_mac_active_services", return_value=["Wi-Fi", "LAN"]), \
                patch.object(mac, "_mac_query_one", side_effect=query) as read, \
                patch.object(mac.sys, "platform", "darwin"):
            self.assertFalse(proxy_session.begin("127.0.0.1", 49120))
            restore.assert_called_once_with(state)
            self.assertTrue(proxy_session.is_active())
            read.side_effect = lambda service, verb: off
            self.assertTrue(proxy_session.recover())
            self.assertFalse(proxy_session.is_active())

    def test_linux_setup_rejects_each_failed_step_and_rolls_back(self):
        for step in (["ip", "route", "add"], ["ip", "rule", "add", "fwmark"],
                     ["ip", "-6", "route", "add"], ["resolvectl", "dns"],
                     ["resolvectl", "default-route"], ["ip", "rule", "add", "from"]):
            calls = []
            def run(args):
                calls.append(args)
                return int(args[:len(step)] == step)
            with self.subTest(step=step), patch.object(linux, "applies", return_value=True), \
                    patch.object(linux, "_run", side_effect=run):
                with self.assertRaises(RuntimeError):
                    linux.setup()
                failed = next(i for i, cmd in enumerate(calls) if cmd[:len(step)] == step)
                self.assertTrue(any(c[:3] == ["ip", "rule", "del"] for c in calls[failed+1:]))
                self.assertFalse(any("ip_forward" in " ".join(c) for c in calls))


class SubscriptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_different_websocket_paths_and_old_pin(self):
        url = "vless://11111111-1111-1111-1111-111111111111@vpn.example:443?security=tls&type=ws&path=%2F"
        with patch.object(sub, "_fetch", return_value=(url+"a#A\n"+url+"b#B", None, {})):
            incoming = sub.import_subscription("https://provider.example/sub").configs
        merged = sub.merge_configs([], incoming)
        self.assertEqual([c.name for c in merged.configs], ["A", "B"])
        self.assertEqual(sub.merge_configs(merged.configs, incoming).configs, merged.configs)
        with patch.object(sub, "_fetch", return_value=(url+"a#A\n"+url+"b#A", None, {})):
            same_name = sub.import_subscription("https://provider.example/sub").configs
        self.assertEqual([c.name for c in sub.merge_configs([], same_name).configs], ["A", "A (2)"])
        first, second = merged.configs
        self.assertNotEqual(favorite_key(first), favorite_key(second))
        old = (first.source, ("vless", "vpn.example", 443, first.outbound["uuid"]))
        key = hashlib.sha256(json.dumps(old).encode()).hexdigest()
        self.assertEqual(migrate_favorites([key], [first]), [favorite_key(first)])

    def test_privacy_blocks_automatic_but_allows_manual_refresh(self):
        settings = {"minimal_metadata": True, "subscription_url": "https://provider.example/sub"}
        with patch.object(storage, "load_settings", return_value=settings), \
                patch.object(auto, "_RefreshWorker") as worker:
            refresh = auto.SubscriptionAutoRefresh()
            refresh._first_tick()
            refresh.refresh_on_connect()
            refresh._timer.timeout.emit()
            worker.assert_not_called()
            refresh.refresh_now()
            worker.return_value.start.assert_called_once()
            refresh._timer.stop()

    def test_html_response_fails_manual_and_background_refresh(self):
        url = "https://provider.example/sub"
        with patch.object(sub, "_fetch", return_value=("<html>Maintenance</html>", None, {})), \
                patch.object(storage, "load_settings", return_value={}):
            manual = sub_workers.SubscriptionsRefresh([url])
            reports = []
            manual.done.connect(reports.append)
            manual._work()()
            self.assertEqual(reports[0]["ok"], 0)
            self.assertEqual(reports[0]["errors"][0][1].category, "empty")
            self.assertFalse(reports[0]["results"])
            worker = auto._RefreshWorker(url)
            failed = []
            worker.failed.connect(failed.append)
            worker.run()
            self.assertEqual(len(failed), 1)
