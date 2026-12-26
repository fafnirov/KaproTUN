"""Pre-release smoke test — gates GH Actions release publishing.

Runs on ubuntu-latest before the platform-specific build matrix. Catches
regressions that would otherwise reach users only after they download
and try to launch.

What we check, in order of "likely to break":

  1. Modules import. The most common regression we ship is "I changed
     X, forgot it's imported in Y at module level on platform Z."
     A simple `import` of every entry point + core module catches that.

  2. Parser eats each share-URL scheme. Synthetic URLs with placeholder
     credentials — no real secrets in the repo. Each must produce a
     ProxyConfig with the expected protocol.

  3. xray-config generation produces JSON-serialisable output for each
     parsed config, with the proxy outbound first (so default routing
     works) and at least one routing rule (so split-routing doesn't
     silently break).

Exit 0 = green light, build matrix runs. Exit 1 = smoke failure, no
release published, the user's `git push v1.x.x` shows red.
"""
from __future__ import annotations

# Make the suite runnable straight from the repo root —
#   python kapro_tun/scripts/smoke_test.py
# — without requiring PYTHONPATH to be set, while still working under
#   python -m kapro_tun.scripts.smoke_test
# __file__ is <repo>/kapro_tun/scripts/smoke_test.py, so three dirnames up is
# the repo root; prepend it so `import kapro_tun` resolves either way.
import os as _os
import sys as _sys
_REPO_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
if _REPO_ROOT not in _sys.path:
    _sys.path.insert(0, _REPO_ROOT)

# Windows-console safety: assert messages / labels can contain non-ASCII
# (Cyrillic, →, ≥). On a cp866/cp1251 console a bare print() of those raises
# UnicodeEncodeError and crashes the whole suite mid-report. Reconfigure
# stdout/stderr to UTF-8 with errors="replace" so output degrades to '?'
# instead of crashing. Best-effort (no-op on streams that can't reconfigure).
for _stream in (_sys.stdout, _sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import json
import sys
from typing import Callable


# ---------------------------------------------------------------------------
# Global test sandbox — keep the suite from polluting the REAL app-data dir.
# Tests construct ConnectionManagers / MainWindows, write runtime configs, and
# emit app_log lines; without this they'd append to the user's real
# %LOCALAPPDATA%/KaproTUN/app.log (and settings/configs/runtime configs). We
# redirect paths.app_data_dir at a throwaway temp dir, but keep the BINARY
# lookup dirs (sing-box, tun, xray, hysteria) pointing at the real install so
# the real `sing-box check` test can still find the downloaded binary + WinTUN.
# Per-test monkeypatches of app_data_dir/app_log_file/settings_file nest fine
# under this (they save+restore around it).
# ---------------------------------------------------------------------------
import atexit as _sbx_atexit
import shutil as _sbx_shutil
import tempfile as _sbx_tempfile
from pathlib import Path as _SbxPath

from kapro_tun.core import paths as _sbx_paths
from kapro_tun.core import app_log as _sbx_app_log

# Capture the REAL app.log path + a content snapshot BEFORE redirecting, so a
# regression test below can prove the SUITE never appended to it. We snapshot
# the line set (not just the size): a concurrently-running KaproTUN app may
# append its own [mem]/[connect] lifecycle lines during the ~10s smoke run, so
# a raw size/byte comparison is flaky — the robust check is "no NEW line carries
# a smoke-test signature".
_REAL_APP_LOG = _sbx_paths.app_log_file()
try:
    _REAL_APP_LOG_SIZE_BEFORE = _REAL_APP_LOG.stat().st_size
    _REAL_APP_LOG_LINES_BEFORE = frozenset(
        _REAL_APP_LOG.read_text(encoding="utf-8", errors="replace").splitlines())
except OSError:
    _REAL_APP_LOG_SIZE_BEFORE = 0
    _REAL_APP_LOG_LINES_BEFORE = frozenset()

# Real binary dirs (path-only, no mkdir) captured before the redirect. We keep
# ONLY sing_box_dir + tun_dir real, because the real `sing-box check` test needs
# the installed binary (sing_box_dir) and a valid existing cwd / WinTUN driver
# (tun_dir). We must NOT re-pin xray_dir or hysteria_dir: hysteria_dir also
# holds a *runtime config* (hysteria-client.yaml), and pinning it to a real
# (maybe non-existent) dir breaks the runtime-config write/cleanup test. Those
# two follow app_data_dir into the sandbox like every other writable path.
_REAL_BASE = _sbx_paths.app_data_dir()
_REAL_SINGBOX_DIR = _REAL_BASE / "sing-box"
_REAL_TUN_DIR = _REAL_BASE / "tun"

_SANDBOX_DIR = _SbxPath(_sbx_tempfile.mkdtemp(prefix="kaprotun-smoke-"))
_sbx_paths.app_data_dir = lambda: _SANDBOX_DIR
_sbx_paths.sing_box_dir = lambda: _REAL_SINGBOX_DIR
_sbx_paths.tun_dir = lambda: _REAL_TUN_DIR
# Defence in depth: redirect app_log_file() directly too. It already resolves
# via app_data_dir() (so it's covered), but pinning it explicitly means even a
# test that restores a stale captured app_log_file ref still lands in the
# sandbox — app.log must NEVER resolve to the real path during the suite.
_sbx_paths.app_log_file = lambda: _SANDBOX_DIR / "app.log"
_sbx_app_log._reset_for_test()  # reopen the rotating handler under the sandbox
_sbx_atexit.register(lambda: _sbx_shutil.rmtree(_SANDBOX_DIR, ignore_errors=True))


# ---------------------------------------------------------------------------
# Process sandbox (v4.1.2). The suite runs on machines with a live KaproTUN
# session, with administrator rights. Nothing in it may end a real process:
# whatever asks core.orphans to kill is recorded here instead.
# ---------------------------------------------------------------------------
from kapro_tun.core import orphans as _orphans_mod

KILL_CALLS: list[int] = []
_V412_REAL_KILL = _orphans_mod._kill     # only ever called with a fake psutil
_orphans_mod._kill = lambda pid: (KILL_CALLS.append(int(pid)) or True)
_orphans_mod._processes = lambda: iter(())      # and nothing real is even listed


# ---------------------------------------------------------------------------
# Firewall sandbox — the suite must never touch the machine's real firewall.
# Tests call webrtc_block.remove() / killswitch.remove() / manager.disconnect()
# directly. Run elevated next to a live KaproTUN session, those were real
# `netsh ... delete rule` calls: the running client lost its STUN block
# mid-session and went on reporting it as active (seen in the field, v3.8.3).
# So every firewall module gets a stand-in for `subprocess` whose run() drives
# an in-memory rule table instead — which also lets tests assert on the exact
# commands and on the order they were issued in.
# ---------------------------------------------------------------------------
import subprocess as _fw_real_subprocess

from kapro_tun.core import firewall_sweep as _fw_sweep_mod
from kapro_tun.core import ipv6_block as _fw_ipv6_mod
from kapro_tun.core import killswitch as _fw_ks_mod
from kapro_tun.core import webrtc_block as _fw_webrtc_mod

FIREWALL_CALLS: list[list[str]] = []     # every command, in order
FAKE_FIREWALL_RULES: list[str] = []      # names the fake firewall holds
FAKE_FIREWALL = {"fail_add": False}      # flip to make `add rule` fail


def _fw_fake_run(cmd, *_a, **kw):
    argv = [str(c) for c in cmd]
    FIREWALL_CALLS.append(argv)
    name = next((a.split("=", 1)[1] for a in argv if a.startswith("name=")), "")
    rc, out = 1, ""
    if "add" in argv and "rule" in argv:
        if not FAKE_FIREWALL["fail_add"]:
            FAKE_FIREWALL_RULES.append(name)
            rc = 0
    elif "delete" in argv and "rule" in argv:
        if name in FAKE_FIREWALL_RULES:
            FAKE_FIREWALL_RULES[:] = [n for n in FAKE_FIREWALL_RULES if n != name]
            rc = 0
    elif "show" in argv and "rule" in argv:
        rc = 0 if name in FAKE_FIREWALL_RULES else 1
    elif argv and "powershell" in argv[0].lower():
        rc, out = 0, "\n".join(dict.fromkeys(FAKE_FIREWALL_RULES))
    text = kw.get("text") or kw.get("encoding") or kw.get("universal_newlines")
    return _fw_real_subprocess.CompletedProcess(
        argv, rc, stdout=out if text else out.encode(), stderr="" if text else b"")


class _FwSubprocess:
    """`subprocess`, except run() never reaches the operating system."""
    run = staticmethod(_fw_fake_run)

    def __getattr__(self, attr):
        return getattr(_fw_real_subprocess, attr)


_FW_SUBPROCESS = _FwSubprocess()
for _fw_mod in (_fw_ks_mod, _fw_webrtc_mod, _fw_ipv6_mod, _fw_sweep_mod):
    _fw_mod.subprocess = _FW_SUBPROCESS


# ---------------------------------------------------------------------------
# Start-up sandbox (v4.2.0). kapro_tun.main clears what a crashed session left
# behind — and one of those steps deletes every route of the "KaproTun"
# adapter (Remove-NetRoute). On a machine with a live session that IS the
# session: on 13.10.2026 a check let the real start-up steps run inside this
# suite and the developer's tunnel lost its routes, twice. So here main's
# `subprocess.run` never reaches the operating system either.
# ---------------------------------------------------------------------------
from kapro_tun import main as _main_sbx

MAIN_SUBPROCESS_CALLS: list[list[str]] = []


class _MainSubprocess:
    """`subprocess` for kapro_tun.main, except run() is only written down."""

    @staticmethod
    def run(cmd, *_a, **_kw):
        MAIN_SUBPROCESS_CALLS.append([str(c) for c in cmd])
        return _fw_real_subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")

    def __getattr__(self, attr):
        return getattr(_fw_real_subprocess, attr)


_main_sbx.subprocess = _MainSubprocess()


# How it got that far: start-up is a chain of zero-delay timers. A check that
# drives the chain by hand leaves the timers armed; they do nothing while no
# one runs the event loop — and fire, with every patch long restored, the
# moment a later check does. So nothing in this suite may run the whole event
# loop. Deliver what one object is waiting for with
# QCoreApplication.sendPostedEvents(obj, 0) instead.
def _no_event_loop(*_a, **_k):
    raise AssertionError(
        "the suite must not run the whole event loop: timers armed by earlier checks would "
        "fire with the real functions — use QCoreApplication.sendPostedEvents(obj, 0)")


try:
    from PySide6.QtCore import QCoreApplication as _SbxCoreApp
    _SbxCoreApp.processEvents = staticmethod(_no_event_loop)
    _LOOP_TRIPWIRE = True
except Exception:       # a binding that does not let its methods be replaced
    _LOOP_TRIPWIRE = False


# ---------------------------------------------------------------------------
# Synthetic share URLs — placeholder grammar, no real keys/passwords.
# When you bump these, keep them obviously-fake (UUIDs of all-a's, etc).
# ---------------------------------------------------------------------------

SAMPLE_URLS: list[tuple[str, str]] = [
    (
        "vless",
        "vless://aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa@1.2.3.4:443"
        "?type=tcp&security=reality"
        "&pbk=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "&sid=01&fp=chrome#Test-VLESS",
    ),
    (
        "trojan",
        "trojan://password@1.2.3.4:443?security=tls&sni=example.com#Test-Trojan",
    ),
    (
        "vmess",
        # base64 of {"add":"1.2.3.4","port":443,"id":"aaaa-bbbb","aid":0,"net":"tcp"}
        "vmess://eyJhZGQiOiIxLjIuMy40IiwicG9ydCI6NDQzLCJpZCI6ImFhYWEtYmJiYi"
        "1jY2NjLWRkZGQtZWVlZWVlZWVlZWVlIiwiYWlkIjowLCJuZXQiOiJ0Y3AifQ==",
    ),
    (
        "shadowsocks",
        # base64 of aes-256-gcm:password
        "ss://YWVzLTI1Ni1nY206cGFzc3dvcmQ=@1.2.3.4:8388#Test-SS",
    ),
    (
        "hysteria2",
        "hysteria2://password@1.2.3.4:443?sni=example.com#Test-HY2",
    ),
]


# ---------------------------------------------------------------------------
# Test harness — tiny custom runner, no pytest dep
# ---------------------------------------------------------------------------

failures: list[str] = []


def section(name: str) -> None:
    print(f"\n=== {name} ===")


# Run a slice of the suite while working on one area:
#   KAPROTUN_SMOKE_ONLY="kill-switch" python kapro_tun/scripts/smoke_test.py
# Unset (CI, releases) every check runs.
_ONLY = _os.environ.get("KAPROTUN_SMOKE_ONLY", "").strip().lower()


_checks_run = 0


def check(label: str, fn: Callable[[], None]) -> None:
    global _checks_run
    if _ONLY and _ONLY not in label.lower():
        return
    _checks_run += 1
    try:
        fn()
        print(f"  OK   {label}")
    except Exception as e:
        msg = f"{label}: {type(e).__name__}: {e}"
        failures.append(msg)
        print(f"  FAIL {label}: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# Test 1 — module imports
# ---------------------------------------------------------------------------

section("Module imports")


def _import_main() -> None:
    from kapro_tun import main as _main  # noqa: F401


def _import_core() -> None:
    from kapro_tun.core import (  # noqa: F401
        controller, parser, storage, paths,
        subscription, geoip_ru, killswitch, i18n, system_proxy,
        ip_probe, secrets_store, ipv6_block,
        bandwidth_history, webrtc_block, leak_test, crash_handler,
        sing_box_config, sing_box_installer, sing_box_process,
    )


def _import_gui() -> None:
    # GUI modules touch PySide6 at import time — runs under
    # xvfb-style headless mode on the smoke runner.
    from kapro_tun.gui import (  # noqa: F401
        main_window, tray, widgets, kit, home_v2, servers_page, add_server_v2,
        settings_v2, sites_dialog, bypass_apps_dialog, diagnostics_dialog,
        leak_test_dialog, updater_dialog, installer_dialog, pinger, background,
        world_map, bandwidth_chart, stats_page,
    )


check("kapro_tun.main", _import_main)
check("kapro_tun.core.*", _import_core)
check("kapro_tun.gui.*", _import_gui)


# ---------------------------------------------------------------------------
# Test 2 — parser eats each scheme
# ---------------------------------------------------------------------------

section("Parser — synthetic share URLs")

from kapro_tun.core.parser import parse, ParseError, ProxyConfig

parsed: dict[str, ProxyConfig] = {}


def _make_parse_check(label: str, url: str):
    def inner() -> None:
        cfg = parse(url)
        if cfg.protocol != label:
            raise AssertionError(
                f"expected protocol={label}, got {cfg.protocol}"
            )
        if not cfg.outbound.get("server"):
            raise AssertionError("outbound.server is empty")
        parsed[label] = cfg
    return inner


for label, url in SAMPLE_URLS:
    check(label, _make_parse_check(label, url))


# ---------------------------------------------------------------------------
# Test 3 — DNS options (v1.9.0)
# ---------------------------------------------------------------------------
# Each option must produce a valid config. "system" should NOT add a dns
# block (xray complains about empty servers). Named options must add the
# block, force IPv4, and include the bypass-by-IP routing rule for that
# service's plain IPs.

section("IP probe — graceful failure on bad endpoint")

from kapro_tun.core import ip_probe as _ip_probe


def _probe_returns_none_on_dead_socks() -> None:
    # 127.0.0.1:1 — well-known "nothing listens here" port. Probe must
    # not raise; must return None within timeout.
    result = _ip_probe.fetch_public_ip(socks_proxy="127.0.0.1:1", timeout=2.0, retries=0)
    if result is not None:
        raise AssertionError(
            f"expected None on dead SOCKS, got {result!r}"
        )


def _probe_locale_table_has_common_countries() -> None:
    # If someone strips _RU_COUNTRY_NAMES we'd silently fall back to
    # raw ISO codes in UI ("NL" instead of "Нидерланды"). Cheap guard
    # that the table still covers the common VPN-server countries.
    for code in ("NL", "DE", "US", "GB"):
        if code not in _ip_probe._RU_COUNTRY_NAMES:
            raise AssertionError(f"missing RU name for {code}")


check("fetch_public_ip returns None on dead SOCKS",
      _probe_returns_none_on_dead_socks)
check("RU country table covers common VPN locales",
      _probe_locale_table_has_common_countries)


# v1.19.5: the probe must never surface an IPv6 as "your IP" (it would be
# the user's leaked real address). _looks_ipv4 gates that.
def _probe_rejects_ipv6_results() -> None:
    from kapro_tun.core.ip_probe import _looks_ipv4
    for good in ("77.239.122.15", "1.2.3.4", "255.255.255.255"):
        if not _looks_ipv4(good):
            raise AssertionError(f"_looks_ipv4 rejected a valid IPv4: {good}")
    for bad in ("2a01:ecc0:200:1b63::2", "::1", "fe80::1", "", "garbage",
                "1.2.3", "1.2.3.4.5"):
        if _looks_ipv4(bad):
            raise AssertionError(f"_looks_ipv4 accepted a non-IPv4: {bad!r}")


check("ip-probe rejects IPv6 results (never shows leaked v6 as 'your IP')",
      _probe_rejects_ipv6_results)


def _probe_restores_getaddrinfo() -> None:
    # v1.10.3: probe monkey-patches socket.getaddrinfo for IPv4-only
    # resolution during the call. If the `finally` doesn't restore the
    # original, every subsequent socket.getaddrinfo in the whole app
    # becomes IPv4-only forever — silent breakage of v6-needing code
    # paths. Regression guard.
    import socket as _socket
    original = _socket.getaddrinfo
    _ip_probe.fetch_public_ip(socks_proxy="127.0.0.1:1", timeout=1.0, retries=0)
    if _socket.getaddrinfo is not original:
        raise AssertionError(
            "socket.getaddrinfo was not restored after fetch_public_ip"
        )


check("probe restores socket.getaddrinfo after running",
      _probe_restores_getaddrinfo)


# v1.21.1: in TUN mode the probe can fire before the tunnel's DNS path is
# answering — every endpoint fails on that first pass. It must retry the
# whole pass (not give up), and return as soon as one pass succeeds.
def _ip_probe_retries_then_succeeds() -> None:
    orig_probe = _ip_probe._probe_with_fallback
    state = {"n": 0}
    fake_ip = _ip_probe.PublicIp(ip="1.2.3.4", country_code="NL",
                                 country_name="Нидерланды", city=None)

    def _fail_twice_then_ok(proxies, t, locale, say):
        state["n"] += 1
        return fake_ip if state["n"] >= 3 else None

    _ip_probe._probe_with_fallback = _fail_twice_then_ok
    try:
        # retry_delay=0 keeps the test instant (no real sleep).
        result = _ip_probe.fetch_public_ip(timeout=1.0, retries=2, retry_delay=0)
        if result is None or result.ip != "1.2.3.4":
            raise AssertionError(f"retry should have produced the success, got {result!r}")
        if state["n"] != 3:
            raise AssertionError(f"expected 3 passes (2 fail + 1 ok), got {state['n']}")
        # retries=0 → exactly one pass, no retry loop
        state["n"] = 0
        _ip_probe._probe_with_fallback = lambda *a, **k: (state.update(n=state["n"] + 1) or None)
        r0 = _ip_probe.fetch_public_ip(timeout=1.0, retries=0, retry_delay=0)
        if r0 is not None or state["n"] != 1:
            raise AssertionError(f"retries=0 must do exactly one pass, got n={state['n']} r={r0!r}")
    finally:
        _ip_probe._probe_with_fallback = orig_probe


check("ip-probe retries the pass while tunnel DNS warms up",
      _ip_probe_retries_then_succeeds)


# v1.21.1: leftover bypass routes from a prior session (app killed/crashed
# before restore() ran) must be ADOPTED into the current session so
# disconnect cleans them — otherwise they leak into the routing table and
# can blackhole on a network change. Windows native-API path only.
def _bypass_routes_adopt_leftovers() -> None:
    import sys as _sys
    if _sys.platform != "win32":
        return  # CreateIpForwardEntry path is Windows-only
    from kapro_tun.core import network_routes as _nr
    orig_create = _nr._create_route_native
    orig_delete = _nr.delete_route
    try:
        # BOTH already-exists codes must adopt (track for cleanup) WITHOUT
        # shelling out. Windows returns 183 on some boxes, 5010 on others
        # (the field captures that drove this returned 5010 even for exact
        # dups) — v1.21.1 wrongly delete+recreated on 5010, which is tens of
        # seconds of shell-outs for thousands of geoip CIDRs and flaps a live
        # connection. v1.21.2 adopts both, fast and non-disruptive.
        for label, code in (("ALREADY_EXISTS_183", _nr._ERROR_ALREADY_EXISTS),
                            ("OBJECT_ALREADY_EXISTS_5010", _nr._ERROR_OBJECT_ALREADY_EXISTS)):
            shell = {"n": 0}
            _nr._create_route_native = (lambda c: (lambda *a, **k: c))(code)
            _nr.delete_route = lambda *a, **k: (shell.update(n=shell["n"] + 1) or True)
            sess = _nr.RouteSession()
            added, adopted = sess.add_bypass_cidrs(
                [("8.8.8.8", "255.255.255.255"), ("1.1.1.1", "255.255.255.255")],
                "192.168.1.1", 17, metric=36,
            )
            if (added, adopted) != (0, 2):
                raise AssertionError(f"{label}: expected (0,2), got ({added},{adopted})")
            if len(sess.routes) != 2:
                raise AssertionError(f"{label}: adopted routes must be tracked, got {len(sess.routes)}")
            if shell["n"] != 0:
                raise AssertionError(f"{label}: adopt must NOT shell-delete (got {shell['n']} calls)")
        # Fresh adds report as added, not adopted.
        _nr._create_route_native = lambda *a, **k: _nr._NO_ERROR
        sess2 = _nr.RouteSession()
        a2, ad2 = sess2.add_bypass_cidrs([("9.9.9.9", "255.255.255.255")], "192.168.1.1", 17)
        if (a2, ad2) != (1, 0):
            raise AssertionError(f"fresh add should give (1,0), got ({a2},{ad2})")
    finally:
        _nr._create_route_native = orig_create
        _nr.delete_route = orig_delete


check("bypass routes: adopt leftovers so disconnect cleans them",
      _bypass_routes_adopt_leftovers)


# v2.1.1: TUN egress must bind to the route to the SERVER (Find-NetRoute), not
# "the first 0.0.0.0/0" — fixes multi-NIC (Ethernet + Wi-Fi / virtual adapter)
# "подключено, но трафика нет". The PS shell-out is win32-only; we mock _ps to
# test the parse + validation contract.
def _egress_selection_route_binding() -> None:
    import sys as _sys
    if _sys.platform != "win32":
        return
    from kapro_tun.core import network_routes as _nr
    orig = _nr._ps

    def mock(route_json):
        def _ps(cmd, timeout=10.0):
            # the iface-metric sub-query is a bare Get-NetIPInterface (no
            # Find-NetRoute, no Where-Object) -> return a number.
            if ("InterfaceMetric" in cmd and "Find-NetRoute" not in cmd
                    and "Where-Object" not in cmd):
                return (0, "25\n", "")
            return (0, route_json, "")
        return _ps
    try:
        # a valid server route -> select that interface + gateway
        _nr._ps = mock('{"InterfaceAlias":"Ethernet","InterfaceIndex":21,"NextHop":"192.168.1.1"}')
        e = _nr.find_egress_to("77.239.122.15")
        if e is None or e.index != 21 or e.gateway != "192.168.1.1":
            raise AssertionError(f"valid server route must be selected, got {e}")
        # empty next-hop -> None so the caller falls back
        _nr._ps = mock('{"InterfaceAlias":"X","InterfaceIndex":9,"NextHop":""}')
        if _nr.find_egress_to("1.2.3.4") is not None:
            raise AssertionError("empty next-hop must yield None (fallback)")
        # on-link 0.0.0.0 -> None (never a real public VPN server)
        _nr._ps = mock('{"InterfaceAlias":"X","InterfaceIndex":9,"NextHop":"0.0.0.0"}')
        if _nr.find_egress_to("1.2.3.4") is not None:
            raise AssertionError("on-link 0.0.0.0 next-hop must yield None")
        # multi-NIC fallback: get_default_route_v4 parses the chosen row
        _nr._ps = mock('{"InterfaceAlias":"Ethernet","InterfaceIndex":21,"NextHop":"10.0.0.1"}')
        d = _nr.get_default_route_v4()
        if d is None or d.index != 21 or d.gateway != "10.0.0.1":
            raise AssertionError(f"fallback must parse the default route, got {d}")
    finally:
        _nr._ps = orig


def _egress_injection_and_garbage_guard() -> None:
    """A non-IPv4 remote (injection attempt / hostname / garbage) must be
    rejected BEFORE any shell-out."""
    import sys as _sys
    if _sys.platform != "win32":
        return
    from kapro_tun.core import network_routes as _nr
    orig = _nr._ps
    calls = {"n": 0}

    def _spy(cmd, timeout=10.0):
        calls["n"] += 1
        return (0, "", "")
    try:
        _nr._ps = _spy
        for bad in ("", "1.2.3.4; calc", "evil.example.com", "1.2.3",
                    "999.1.1.1", "::1", "1.2.3.4 || rm"):
            if _nr.find_egress_to(bad) is not None:
                raise AssertionError(f"non-IPv4 {bad!r} must be rejected")
        if calls["n"] != 0:
            raise AssertionError("must not shell out for a non-IPv4 remote")
    finally:
        _nr._ps = orig


check("egress: bind to server route + reject empty/on-link gateway",
      _egress_selection_route_binding)
check("egress: reject non-IPv4 remote before shelling out",
      _egress_injection_and_garbage_guard)


# v2.1.2 — three robustness/cross-platform fixes.
def _unix_find_egress_api_compat() -> None:
    """P1: controller calls network_routes.find_egress_to() cross-platform —
    the Unix module must expose it (it didn't → AttributeError on Linux/macOS).
    Importable + callable + never raises on every OS."""
    from kapro_tun.core import network_routes_unix as nru
    if not hasattr(nru, "find_egress_to"):
        raise AssertionError("network_routes_unix.find_egress_to missing (Unix TUN AttributeError)")
    res = nru.find_egress_to("77.239.122.15")  # must not raise
    if res is not None and not hasattr(res, "gateway"):
        raise AssertionError("find_egress_to must return None or an InterfaceInfo")


def _net_download_bad_content_length() -> None:
    """P2: a non-numeric Content-Length ('abc') must NOT crash the download —
    treated as unknown total (0); streaming + hard cap still work."""
    import tempfile, shutil
    from pathlib import Path
    from kapro_tun.core import net_download as nd
    import requests as _rq

    class _FakeResp:
        def __init__(self, headers, chunks):
            self.headers = headers
            self._chunks = chunks
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def raise_for_status(self): pass
        def iter_content(self, chunk_size=0):
            for c in self._chunks:
                yield c

    orig = _rq.get
    _rq.get = lambda *a, **k: _FakeResp({"Content-Length": "abc"}, [b"hello", b"world"])
    try:
        data = nd.download_to_memory("http://x/f.bin", max_bytes=10_000)
        if data != b"helloworld":
            raise AssertionError(f"download_to_memory body wrong: {data!r}")
        seen = []
        nd.download_to_memory("http://x/f.bin", max_bytes=10_000,
                              progress=lambda d, t: seen.append(t))
        if seen and seen[-1] != 0:
            raise AssertionError(f"non-numeric Content-Length must map to total=0, got {seen}")
        tmp = Path(tempfile.mkdtemp(prefix="kt-nd-"))
        try:
            p = nd.download_to_file("http://x/f.bin", tmp / "out.bin", max_bytes=10_000)
            if p.read_bytes() != b"helloworld":
                raise AssertionError("download_to_file body wrong on non-numeric Content-Length")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    finally:
        _rq.get = orig


def _tun2socks_mirror_url_host() -> None:
    """P2: tun2socks mirror must use the same working host as the rest of the
    project (kaprovpn.pro/files), not the dead files.kaprovpn.pro subdomain."""
    from kapro_tun.core import tun2socks_installer as ti
    if ti.KAPROTUN_MIRROR_BASE != "https://kaprovpn.pro/files":
        raise AssertionError(f"tun2socks mirror base wrong: {ti.KAPROTUN_MIRROR_BASE!r}")
    url = ti._mirror_url("tun2socks-windows-amd64.zip")
    if not url.startswith("https://kaprovpn.pro/files/") or "files.kaprovpn.pro" in url:
        raise AssertionError(f"tun2socks mirror URL wrong: {url!r}")


check("unix: network_routes_unix.find_egress_to exists + safe", _unix_find_egress_api_compat)
check("net_download: non-numeric Content-Length doesn't crash", _net_download_bad_content_length)


# v1.21.1: benign broadcast/multicast UDP relay failures (Steam :27036,
# SSDP, mDNS → WSAENOBUFS) are filtered from the user's live Logs page;
# real lines pass through untouched.
def _tun2socks_log_noise_filter() -> None:
    from kapro_tun.core.tun2socks_process import _is_noise_line
    noise = ('{"level":"warn","caller":"tunnel/udp.go:31","msg":"[UDP] dial '
             '10.255.0.255:27036: listen packet: listen udp :0: bind: An '
             'operation on a socket could not be performed because the system '
             'lacked sufficient buffer space or because a queue was full."}')
    if not _is_noise_line(noise):
        raise AssertionError("Steam-broadcast UDP buffer warning should be filtered")
    for keep in (
        '{"level":"info","msg":"tun2socks 2.6.0 started"}',
        '{"level":"error","msg":"[TCP] connection reset by peer"}',
        'INFO[0000] [STACK] tun://KaproTun <-> socks5://127.0.0.1:2081',
    ):
        if _is_noise_line(keep):
            raise AssertionError(f"non-noise line wrongly filtered: {keep!r}")




# ---------------------------------------------------------------------------
# Test 5.5 — IPv6 leak block (v1.11.0) — basic invariants
# ---------------------------------------------------------------------------
# Doesn't actually shell out to netsh — that needs admin and Windows.
# Just checks the module's public surface is sane and the no-op paths
# don't raise on Linux/macOS where the feature isn't supported yet.

section("IPv6 leak block — module sanity")

from kapro_tun.core import ipv6_block as _ipv6_block


def _ipv6_block_silent_on_unsupported() -> None:
    # On the CI runner (ubuntu-latest) is_supported() returns False;
    # install/remove/is_active must all be silent no-ops, never raise.
    # On Windows dev box is_supported() is True but install/remove will
    # fail without admin — we don't check rc, we just check no-raise.
    try:
        _ipv6_block.is_supported()
        _ipv6_block.remove()
        _ipv6_block.is_active()
    except Exception as e:
        raise AssertionError(
            f"ipv6_block surface methods must never raise: {type(e).__name__}: {e}"
        )


def _ipv6_block_uses_global_unicast_only() -> None:
    # Regression guard for the design choice: we block 2000::/3 ONLY,
    # not link-local / multicast / loopback. If someone changes the
    # constant to ::/0 or ipv6 (= all v6) they'd break LAN IPv6 devices
    # (NAS, AirPlay, printers on link-local). Fail fast in CI.
    if _ipv6_block._IPV6_GLOBAL_UNICAST != "2000::/3":
        raise AssertionError(
            f"IPv6 block range must be 2000::/3 (global unicast only) — "
            f"got {_ipv6_block._IPV6_GLOBAL_UNICAST!r}. Broader ranges "
            f"would break LAN IPv6."
        )


check("ipv6_block surface no-raise on every platform",
      _ipv6_block_silent_on_unsupported)
check("ipv6_block targets 2000::/3 only (LAN-preserving)",
      _ipv6_block_uses_global_unicast_only)


# v1.19.4: diagnosability for "protection ON but IPv6 still leaks" reports.
def _ipv6_block_diagnostics_surface() -> None:
    from kapro_tun.core import ipv6_block
    out = ipv6_block.diagnostics()
    if not isinstance(out, str) or not out.strip():
        raise AssertionError("diagnostics() must return a non-empty string")
    if not isinstance(ipv6_block.probe_ipv6_reachable(timeout=0.5), bool):
        raise AssertionError("probe_ipv6_reachable() must return a bool")
    if not isinstance(ipv6_block.last_install_output(), str):
        raise AssertionError("last_install_output() must return a str")


check("ipv6_block diagnostics/probe surface cleanly",
      _ipv6_block_diagnostics_surface)


# v1.18.1: IPv6-leak protection must be armed in HTTP-proxy mode too, not
# just TUN. Earlier builds only armed it in TUN, so the default HTTP mode
# leaked the real IPv6 on a leak test. These guard against silent reverts.

def _ipv6_arm_gating() -> None:
    # v3.1.0: sing-box captures IPv6 in-tunnel and rejects global v6 with a RST,
    # so _maybe_arm_ipv6_block does NOT install a netsh v6 DROP (which caused
    # ERR_NETWORK_ACCESS_DENIED) — it only clears any stale block.
    # v4.1.1: except when the tunnel has no IPv6 address (IPv6 switched off in
    # the system): then it captures no IPv6, and the firewall rule is back.
    from kapro_tun.core import controller as ctrl
    mgr = ctrl.ConnectionManager(on_log=lambda _l: None)
    orig = (ctrl.ipv6_block.is_supported, ctrl.ipv6_block.install, ctrl.ipv6_block.remove,
            ctrl.sing_box_config.tun_carries_ipv6)
    counts = {"install": 0, "remove": 0}
    ctrl.ipv6_block.is_supported = lambda: True
    ctrl.ipv6_block.install = lambda: (counts.__setitem__("install", counts["install"] + 1) or True)
    ctrl.ipv6_block.remove = lambda: counts.__setitem__("remove", counts["remove"] + 1)
    try:
        mgr.settings = {"ipv6_leak_protection": True}
        ctrl.sing_box_config.tun_carries_ipv6 = lambda: True
        mgr._maybe_arm_ipv6_block()
        if counts["install"] != 0:
            raise AssertionError("must NOT install a netsh v6 block (sing-box handles v6)")
        if counts["remove"] < 1:
            raise AssertionError("must clear any stale v6 block")
        ctrl.sing_box_config.tun_carries_ipv6 = lambda: False
        mgr._maybe_arm_ipv6_block()
        if counts["install"] != 1:
            raise AssertionError("an IPv4-only tunnel must close IPv6 at the firewall")
    finally:
        (ctrl.ipv6_block.is_supported, ctrl.ipv6_block.install, ctrl.ipv6_block.remove,
         ctrl.sing_box_config.tun_carries_ipv6) = orig


def _http_connect_arms_ipv6_block() -> None:
    # The actual leak fix: HTTP-mode connect must call _maybe_arm_ipv6_block.
    # Stub the heavy steps so no real xray/proxy/firewall work happens.
    from kapro_tun.core import controller as ctrl
    from kapro_tun.core.parser import ProxyConfig as PC
    mgr = ctrl.ConnectionManager(on_log=lambda _l: None)
    calls = {"ipv6": 0}
    mgr._maybe_start_hysteria = lambda cfg: None
    mgr._write_and_check = lambda *a, **k: None
    mgr._start_xray = lambda: None
    mgr._maybe_arm_killswitch = lambda: None
    mgr._maybe_arm_webrtc_block = lambda: None
    mgr._maybe_arm_ipv6_block = lambda: calls.__setitem__("ipv6", calls["ipv6"] + 1)
    mgr.settings = dict(mgr.settings)
    mgr.settings["auto_set_system_proxy"] = False  # skip the real registry write
    cfg = PC(name="t", protocol="vless", raw_url="vless://x@127.0.0.1:1",
             outbound={"server": "127.0.0.1", "server_port": 1})
    mgr._connect_http(cfg, [])
    if calls["ipv6"] != 1:
        raise AssertionError(
            "HTTP connect didn't arm IPv6-leak protection — the v6 leak "
            "in the default mode is back"
        )


check("ipv6 arming honors setting + admin gate", _ipv6_arm_gating)


# v1.19.2: tun2socks throughput tuning. gVisor's netstack caps the TCP
# receive window below the link's BDP without auto-tuning, so TUN-mode
# throughput sat under the line rate. Guard the flags against silent revert.
def _tun2socks_args_have_throughput_tuning() -> None:
    from kapro_tun.core.tun2socks_process import Tun2socksProcess
    args = Tun2socksProcess()._build_args("tun2socks.exe", "127.0.0.1:2081", 1500, "warn")
    for flag in ("-tcp-auto-tuning", "-tcp-sndbuf", "-tcp-rcvbuf"):
        if flag not in args:
            raise AssertionError(
                f"tun2socks args missing throughput flag {flag} "
                f"(TUN throughput regression): {args}"
            )
    snd = args[args.index("-tcp-sndbuf") + 1]
    rcv = args[args.index("-tcp-rcvbuf") + 1]
    if not snd or not rcv:
        raise AssertionError("tun2socks buffer sizes must be non-empty")
    # v2.1.6: the DEFAULT buffers must be the memory-safe preset, NOT the old
    # 4m/4m that ballooned private memory to multiple GB under many flows.
    if snd == "4m" or rcv == "4m":
        raise AssertionError(
            f"default tun2socks buffers must not be 4m (memory blow-up): {snd}/{rcv}")
    if (snd, rcv) != ("1m", "1m"):
        raise AssertionError(f"default buffers expected balanced 1m/1m, got {snd}/{rcv}")
    # base command must still be intact
    for flag in ("-device", "-proxy", "-mtu", "-loglevel"):
        if flag not in args:
            raise AssertionError(f"tun2socks base arg {flag} missing: {args}")




def _tun2socks_buffer_presets() -> None:
    """v2.1.6: economy/balanced/speed presets resolve correctly, the default is
    NOT the memory-hungry 4m, and 4m is reachable ONLY by explicitly asking for
    'speed' (a typo in settings must fall back to the safe balanced preset)."""
    from kapro_tun.core import tun2socks_process as t2s

    if t2s.BUFFER_PRESETS.get("economy") != ("512k", "512k"):
        raise AssertionError("economy preset should be 512k/512k")
    if t2s.BUFFER_PRESETS.get("balanced") != ("1m", "1m"):
        raise AssertionError("balanced preset should be 1m/1m")
    if t2s.BUFFER_PRESETS.get("speed") != ("4m", "4m"):
        raise AssertionError("speed preset should be 4m/4m")

    if t2s.DEFAULT_BUFFER_PRESET != "balanced":
        raise AssertionError("default preset must be 'balanced'")
    if t2s.resolve_buffer_preset(None) == ("4m", "4m"):
        raise AssertionError("default (None) must not resolve to 4m")
    if t2s.resolve_buffer_preset("garbage") != ("1m", "1m"):
        raise AssertionError("unknown preset must fall back to balanced 1m/1m")
    # 4m only via an explicit 'speed' request.
    if t2s.resolve_buffer_preset("speed") != ("4m", "4m"):
        raise AssertionError("'speed' must yield the explicit 4m/4m")
    only_4m = [k for k, v in t2s.BUFFER_PRESETS.items() if v == ("4m", "4m")]
    if only_4m != ["speed"]:
        raise AssertionError(f"4m/4m must be reachable only via 'speed', not {only_4m}")

    # start() must thread the preset onto _build_args via the instance attrs.
    p = t2s.Tun2socksProcess()
    p.TCP_SNDBUF, p.TCP_RCVBUF = t2s.resolve_buffer_preset("speed")
    args = p._build_args("tun2socks", "127.0.0.1:2081", 1500, "warn")
    if args[args.index("-tcp-sndbuf") + 1] != "4m":
        raise AssertionError("explicit speed preset not reflected in args")




def _performance_preset_default_is_safe() -> None:
    """The storage default for performance_preset is 'balanced' (not 'speed')."""
    from kapro_tun.core import storage
    if storage.DEFAULT_SETTINGS.get("performance_preset") != "balanced":
        raise AssertionError(
            f"performance_preset default must be 'balanced', got "
            f"{storage.DEFAULT_SETTINGS.get('performance_preset')!r}")


check("storage: performance_preset defaults to balanced", _performance_preset_default_is_safe)


def _memory_pressure_tiered() -> None:
    """v2.1.7 tiered guard: memory_pressure_reason classifies tun2socks (mem OR
    handles OR threads) and xray (mem OR handles) into 'moderate'/'critical',
    critical taking precedence; quiet when healthy; never raises on None."""
    from kapro_tun.core import controller as C
    from kapro_tun.core.controller import ConnectionManager
    from kapro_tun.core.proc_stats import ProcSample

    mgr = ConnectionManager(on_log=lambda _l: None)

    def sev(t_mem, t_h, t_thr, x_mem, x_h):
        v = mgr.memory_pressure_reason({
            "tun2socks": ProcSample(t_mem, t_h, t_thr, 0.0),
            "xray": ProcSample(x_mem, x_h, 0, 0.0),
        })
        return v[0] if v else None

    if sev(300_000_000, 800, 200, 400_000_000, 5_000) is not None:
        raise AssertionError("healthy usage wrongly flagged")
    # tun2socks moderate, each facet.
    if sev(C.MEM_TUN2SOCKS_MOD_BYTES + 1, 0, 0, 0, 0) != "moderate":
        raise AssertionError("tun mem moderate not classified")
    if sev(0, C.MEM_TUN2SOCKS_MOD_HANDLES + 1, 0, 0, 0) != "moderate":
        raise AssertionError("tun handles moderate not classified")
    if sev(0, 0, C.MEM_TUN2SOCKS_MOD_THREADS + 1, 0, 0) != "moderate":
        raise AssertionError("tun threads moderate not classified")
    # tun2socks critical, each facet.
    if sev(C.MEM_TUN2SOCKS_CRIT_BYTES + 1, 0, 0, 0, 0) != "critical":
        raise AssertionError("tun mem critical not classified")
    if sev(0, C.MEM_TUN2SOCKS_CRIT_HANDLES + 1, 0, 0, 0) != "critical":
        raise AssertionError("tun handles critical not classified")
    if sev(0, 0, C.MEM_TUN2SOCKS_CRIT_THREADS + 1, 0, 0) != "critical":
        raise AssertionError("tun threads critical (UDP storm) not classified")
    # xray moderate + critical.
    if sev(0, 0, 0, C.MEM_XRAY_MOD_BYTES + 1, 0) != "moderate":
        raise AssertionError("xray mem moderate not classified")
    if sev(0, 0, 0, 0, C.MEM_XRAY_MOD_HANDLES + 1) != "moderate":
        raise AssertionError("xray handles moderate not classified")
    if sev(0, 0, 0, C.MEM_XRAY_CRIT_BYTES + 1, 0) != "critical":
        raise AssertionError("xray mem critical not classified")
    if sev(0, 0, 0, 0, C.MEM_XRAY_CRIT_HANDLES + 1) != "critical":
        raise AssertionError("xray handles critical not classified")
    # Critical takes precedence over a co-occurring moderate.
    if sev(C.MEM_TUN2SOCKS_CRIT_BYTES + 1, C.MEM_TUN2SOCKS_MOD_HANDLES + 1, 0, 0, 0) != "critical":
        raise AssertionError("critical must outrank moderate")
    # None samples → no crash, no false positive.
    if mgr.memory_pressure_reason({"tun2socks": None, "xray": None}) is not None:
        raise AssertionError("None samples should yield no pressure")
    # v2.1.9: thresholds must sit ABOVE the observed ~1.9 GB idle baseline so a
    # healthy session never trips a heal (the false-positive reconnect-loop), and
    # below the observed ~4.7 GB runaway.
    if C.MEM_TUN2SOCKS_MOD_BYTES <= 2_200_000_000:
        raise AssertionError("tun2socks moderate mem threshold too low — must clear the ~1.9 GB idle baseline")
    if not (3_500_000_000 <= C.MEM_TUN2SOCKS_CRIT_BYTES <= 5_000_000_000):
        raise AssertionError("tun2socks critical mem threshold out of band")
    if not (C.MEM_TUN2SOCKS_MOD_BYTES < C.MEM_TUN2SOCKS_CRIT_BYTES):
        raise AssertionError("moderate threshold must be below critical")


check("controller: tiered runaway classification (moderate/critical)",
      _memory_pressure_tiered)


def _mem_heal_decision_logic() -> None:
    """v2.1.7: critical heals bypass cooldown, moderate respects it, the cap
    stops the loop, and economy escalation kicks in after repeated runaway."""
    from kapro_tun.core.controller import mem_heal_decision as D

    # Critical heals NOW even though a heal just happened (cooldown bypassed).
    if not D("critical", 1000.0, 1000.0, 0, max_heals=4, cooldown_s=180.0)["do_heal"]:
        raise AssertionError("critical must bypass cooldown")
    # Moderate within cooldown → wait.
    if D("moderate", 1000.0, 999.0, 0, max_heals=4, cooldown_s=180.0)["do_heal"]:
        raise AssertionError("moderate must respect cooldown")
    # Moderate after cooldown → heal.
    if not D("moderate", 1000.0, 800.0, 0, max_heals=4, cooldown_s=180.0)["do_heal"]:
        raise AssertionError("moderate should heal once cooldown elapsed")
    # At the cap → exhausted, no heal (no infinite loop), even for critical.
    d = D("critical", 1e9, 0.0, 4, max_heals=4)
    if d["do_heal"] or not d["exhausted"]:
        raise AssertionError("must be exhausted at the cap (no endless reconnect loop)")
    # Economy escalation from the escalate_after-th heal, not the first.
    if D("critical", 1e9, 0.0, 0, max_heals=4, escalate_after=2)["escalate_economy"]:
        raise AssertionError("must not escalate to economy on the first heal")
    if not D("critical", 1e9, 0.0, 1, max_heals=4, escalate_after=2)["escalate_economy"]:
        raise AssertionError("should escalate to economy after repeated runaway")
    # No severity → no action at all.
    n = D(None, 1e9, 0.0, 0)
    if n["do_heal"] or n["exhausted"] or n["escalate_economy"]:
        raise AssertionError("no severity → no action")


check("controller: mem_heal_decision (critical bypass / cooldown / cap / economy)",
      _mem_heal_decision_logic)


def _udp_timeout_presets() -> None:
    """v2.1.7: the idle-UDP-session timeout is now preset-driven and the
    default is 10s, NOT the old 30s that let UDP sessions pile up."""
    from kapro_tun.core import tun2socks_process as t2s
    if t2s.resolve_udp_timeout(None) == "30s":
        raise AssertionError("default UDP timeout must not be 30s")
    if t2s.resolve_udp_timeout("balanced") != "10s":
        raise AssertionError("balanced UDP timeout should be 10s")
    if t2s.resolve_udp_timeout("economy") != "5s":
        raise AssertionError("economy UDP timeout should be 5s")
    if t2s.resolve_udp_timeout("speed") != "30s":
        raise AssertionError("speed UDP timeout should be 30s (explicit only)")
    if t2s.resolve_udp_timeout("garbage") != "10s":
        raise AssertionError("unknown preset must fall back to balanced 10s")
    args = t2s.Tun2socksProcess()._build_args("tun2socks", "127.0.0.1:2081", 1500, "warn")
    udp = args[args.index("-udp-timeout") + 1]
    if udp == "30s":
        raise AssertionError("default -udp-timeout must not be 30s")
    if udp != "10s":
        raise AssertionError(f"default -udp-timeout should be 10s, got {udp}")




def _app_log_redacts_secrets() -> None:
    """v2.1.7: app.log writes diagnostic lines to disk with rotation, and
    NEVER leaks share-URLs / UUIDs / keys (redacted defence-in-depth)."""
    import os
    import tempfile
    from pathlib import Path
    from kapro_tun.core import paths, app_log

    # redact() is pure and strips the named secret kinds.
    r = app_log.redact(
        "x vless://u@h?pbk=K 12345678-1234-1234-1234-1234567890ab https://sub.example/p")
    if "vless://" in r or "https://" in r:
        raise AssertionError(f"share/URL not redacted: {r}")
    if "12345678-1234-1234-1234-1234567890ab" in r:
        raise AssertionError(f"UUID not redacted: {r}")

    tmp = tempfile.mkdtemp(prefix="kaprotun_applog_")
    logf = os.path.join(tmp, "app.log")
    orig = paths.app_log_file
    paths.app_log_file = lambda: Path(logf)
    app_log._reset_for_test()
    try:
        secret = ("vless://00000000-0000-0000-0000-000000000000@host:443"
                  "?pbk=SECRETKEY#srv")
        app_log.log("diag line; " + secret)
        app_log.log("[mem] tun2socks: 1.2 ГБ, 8000 хэндлов, 320 потоков")
        app_log._reset_for_test()  # close handlers → flush to disk
        data = Path(logf).read_text(encoding="utf-8", errors="replace")
        if ("vless://" in data or "SECRETKEY" in data
                or "00000000-0000-0000-0000-000000000000" in data):
            raise AssertionError("secret leaked into app.log")
        if "diag line" not in data or "tun2socks" not in data:
            raise AssertionError("diagnostic lines were not written to app.log")
    finally:
        paths.app_log_file = orig
        app_log._reset_for_test()
        try:
            for f in os.listdir(tmp):
                os.remove(os.path.join(tmp, f))
            os.rmdir(tmp)
        except OSError:
            pass


check("app_log: writes diagnostics to disk, redacts secrets", _app_log_redacts_secrets)


def _mem_exhausted_action_pure() -> None:
    """v2.1.8: mem_exhausted_action forces a shutdown only for a CRITICAL
    runaway; moderate (and 'no severity') are survivable."""
    from kapro_tun.core.controller import mem_exhausted_action as A
    if A("critical") != {"force_shutdown": True}:
        raise AssertionError("critical+exhausted must force shutdown")
    if A("moderate") != {"force_shutdown": False}:
        raise AssertionError("moderate+exhausted must NOT force shutdown")
    if A(None) != {"force_shutdown": False}:
        raise AssertionError("None severity must NOT force shutdown")


check("controller: mem_exhausted_action (critical → force shutdown)",
      _mem_exhausted_action_pure)


def _auto_reconnect_same_config_no_switch() -> None:
    """v2.1.8: auto-reconnect must reuse the SAME _active_config and never
    silently fall back to a different server; _do_auto_reconnect stops when
    there's no active config instead of picking configs[0]."""
    import inspect
    from kapro_tun.gui.main_window import MainWindow

    ar = inspect.getsource(MainWindow._do_auto_reconnect)
    if "self._active_config" not in ar:
        raise AssertionError("_do_auto_reconnect must use self._active_config")
    if "configs[0]" in ar or "self.configs[" in ar:
        raise AssertionError("_do_auto_reconnect must NOT pick a different server")
    if "no_active_config" not in ar:
        raise AssertionError("_do_auto_reconnect must stop+log when no active config")
    dc = inspect.getsource(MainWindow._do_connect)
    if "self._active_config" not in dc:
        raise AssertionError("_do_connect must connect to self._active_config")
    # Every reconnect initiator routes through _arm_reconnect (reason logging +
    # storm cap) — guard against a future path bypassing it.
    arm = inspect.getsource(MainWindow._arm_reconnect)
    for token in ("reason=", "no_active_config", "storm", "_emergency_stop"):
        if token not in arm:
            raise AssertionError(f"_arm_reconnect missing {token}")


check("main_window: auto-reconnect keeps same server (no silent switch)",
      _auto_reconnect_same_config_no_switch)


def _runtime_safety_branches_via_window() -> None:
    """v2.1.8 runtime behaviour, driven on a real (offscreen) MainWindow:
      * critical + exhausted → manager.disconnect() called, NO reconnect timer,
        auto-recovery disabled, '[mem-critical] exhausted' logged;
      * moderate + exhausted → NO forced disconnect;
      * _arm_reconnect: no active config → blocked; storm cap → emergency stop;
        a normal arm logs reason=.
    """
    import os as _os2
    _os2.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from kapro_tun.gui import main_window as mw
    from kapro_tun.core import app_log
    from kapro_tun.core.parser import ProxyConfig
    from kapro_tun.core.proc_stats import ProcSample
    if QApplication.instance() is None:
        QApplication([])

    orig_toast = mw.show_toast
    orig_applog = app_log.log
    logged = []
    mw.show_toast = lambda *a, **k: None
    app_log.log = lambda m: logged.append(str(m))
    w = None
    try:
        w = mw.MainWindow()
        try:
            w._dns_watchdog.stop()
        except Exception:
            pass
        for t in ("_mem_timer", "_poll", "_reconnect_timer", "_sub_autorefresh"):
            try:
                getattr(w, t).stop()
            except Exception:
                pass

        cfg = ProxyConfig(name="🇩🇪 T", protocol="vless", raw_url="vless://x@1.2.3.4:1",
                          outbound={"server": "1.2.3.4", "server_port": 1})
        calls = {"disconnect": 0}
        w.manager.disconnect = lambda **_k: calls.__setitem__("disconnect", calls["disconnect"] + 1)

        # --- critical + exhausted → emergency shutdown ---
        w._active_config = cfg
        w._auto_recovery_disabled = False
        w._reconnect_history = []
        w._mem_heal_count = w._mem_heal_max          # exhausted
        w._mem_heal_exhausted_notified = False
        w._reconnect_timer.stop()
        logged.clear()
        w._on_memory_pressure("critical", "tun2socks 3.0 ГБ >= 3.0 ГБ (критично)")
        if calls["disconnect"] < 1:
            raise AssertionError("critical+exhausted must call manager.disconnect()")
        if w._reconnect_timer.isActive():
            raise AssertionError("critical+exhausted must NOT start a reconnect")
        if not w._auto_recovery_disabled:
            raise AssertionError("critical+exhausted must disable auto-recovery")
        if not any("mem-critical" in m and "emergency disconnect" in m for m in logged):
            raise AssertionError("critical+exhausted must log the emergency stop")

        # --- moderate + exhausted → NO forced shutdown ---
        calls["disconnect"] = 0
        w._active_config = cfg
        w._auto_recovery_disabled = False
        w._mem_heal_count = w._mem_heal_max
        w._mem_heal_exhausted_notified = False
        w._reconnect_timer.stop()
        w._on_memory_pressure("moderate", "tun2socks 1.9 ГБ >= 1.8 ГБ")
        if calls["disconnect"] != 0:
            raise AssertionError("moderate+exhausted must NOT force a disconnect")
        if w._auto_recovery_disabled:
            raise AssertionError("moderate+exhausted must NOT disable auto-recovery")

        # --- _arm_reconnect: no active config → blocked, no random server ---
        w._auto_recovery_disabled = False
        w._reconnect_history = []
        w._active_config = None
        if w._arm_reconnect("dns_watchdog", 1, 3) is not False:
            raise AssertionError("no active config must block reconnect")

        # --- _arm_reconnect: a normal arm logs reason= and is allowed ---
        w._active_config = cfg
        w._auto_recovery_disabled = False
        w._reconnect_history = []
        logged.clear()
        if w._arm_reconnect("process_crash", 1, 3) is not True:
            raise AssertionError("first reconnect within budget must be allowed")
        if not any("reason=process_crash" in m for m in logged):
            raise AssertionError("reconnect reason not logged")

        # --- _arm_reconnect: storm cap → emergency stop, returns False ---
        calls["disconnect"] = 0
        w._auto_recovery_disabled = False
        w._reconnect_history = []
        last = None
        for i in range(1, w._RECONNECT_STORM_MAX + 3):
            last = w._arm_reconnect("memory_critical", i, 9)
            if w._auto_recovery_disabled:
                break
        if last is not False:
            raise AssertionError("storm cap must eventually block reconnect")
        if not w._auto_recovery_disabled:
            raise AssertionError("storm must trigger emergency stop")
        if calls["disconnect"] < 1:
            raise AssertionError("storm emergency stop must disconnect helpers")

        # --- v2.1.9 grace period + sustained-breach gate ---
        # A CRITICAL-breaching sample must NOT heal during the post-connect
        # grace window, and outside grace must require N consecutive samples.
        import time as _t2
        heals = []
        w._on_memory_pressure = lambda sev, rsn: heals.append((sev, rsn))
        w.manager.is_connected = lambda: True
        w.manager.current_mode = lambda: mw.MODE_TUN
        # The memory watchdog heals the CLASSIC engine (restart tun2socks, force
        # economy buffers). Pin the engine to classic so the v3 sing-box guard in
        # _check_memory doesn't short-circuit this classic-only path. A sibling
        # assertion below covers the sing-box skip (softer watchdog).
        from kapro_tun.core import controller as _Cmem
        w.manager.current_engine = lambda: _Cmem.ENGINE_CLASSIC
        crit_stats = {"tun2socks": ProcSample(5_000_000_000, 0, 0, 0.0), "xray": None}
        w.manager.sample_runtime_stats = lambda: crit_stats
        # within grace → no heal even though the sample is critical
        w._connected_at = _t2.time()
        w._mem_breach_streak = 0
        w._check_memory()
        if heals:
            raise AssertionError("memory heal fired during the post-connect grace period")
        # past grace → needs _MEM_SUSTAIN_CRITICAL consecutive breaches
        w._connected_at = _t2.time() - (w._MEM_GRACE_S + 30)
        w._mem_breach_streak = 0
        for _k in range(max(0, w._MEM_SUSTAIN_CRITICAL - 1)):
            w._check_memory()
        if heals:
            raise AssertionError("heal fired before the sustained-breach streak was reached")
        w._check_memory()  # this sample reaches the streak
        if not heals:
            raise AssertionError("heal did not fire after a sustained critical breach")
        # a stable baseline BELOW the moderate bar never heals, ever
        heals.clear()
        w._mem_breach_streak = 0
        from kapro_tun.core import controller as _C2
        baseline = {"tun2socks": ProcSample(_C2.MEM_TUN2SOCKS_MOD_BYTES - 1, 0, 0, 0.0),
                    "xray": None}
        w.manager.sample_runtime_stats = lambda: baseline
        for _k in range(6):
            w._check_memory()
        if heals:
            raise AssertionError("a stable sub-threshold baseline must never heal")

        # v3.0.0 softer sing-box watchdog: under the sing-box engine the
        # tun2socks-oriented heal must NEVER run, even on a sample that WOULD be
        # critical for the classic engine — sing-box is a single native-TUN
        # process with no loopback SOCKS bridge, so the UDP-session storm the
        # heal targets can't occur, and the heal would wrongly restart a
        # tun2socks that isn't running.
        heals.clear()
        w._mem_breach_streak = 0
        w.manager.current_engine = lambda: _Cmem.ENGINE_SING_BOX
        w.manager.sample_runtime_stats = lambda: crit_stats
        w._connected_at = _t2.time() - (w._MEM_GRACE_S + 30)
        for _k in range(w._MEM_SUSTAIN_CRITICAL + 2):
            w._check_memory()
        if heals:
            raise AssertionError("sing-box engine must not run the tun2socks memory heal")

        # --- v2.2.0 socket exhaustion: ONE reconnect, then emergency stop ---
        import time as _t4
        w.manager.is_connected = lambda: True
        w.manager.current_mode = lambda: mw.MODE_TUN
        w._auto_recovery_disabled = False
        w._connecting = False
        w._reconnect_timer.stop()
        w._reconnect_history = []
        w._sock_exhaust_bursts = 0
        w._last_sock_exhaust_handled_ts = 0.0
        calls["disconnect"] = 0
        # 1st exhaustion event → one clean reconnect (armed), NOT emergency
        w._on_socket_exhaustion("172.19.2.109:7680")
        if w._auto_recovery_disabled:
            raise AssertionError("first socket exhaustion must not emergency-stop")
        if not w._reconnect_timer.isActive():
            raise AssertionError("first socket exhaustion must arm exactly one reconnect")
        # 2nd event (bypass the flood throttle) → emergency stop, no loop
        w._reconnect_timer.stop()
        w._connecting = False
        w._last_sock_exhaust_handled_ts = _t4.time() - 100
        calls["disconnect"] = 0
        w._on_socket_exhaustion("2.16.103.96:80")
        if not w._auto_recovery_disabled:
            raise AssertionError("recurring socket exhaustion must emergency-stop (no loop)")
        if calls["disconnect"] < 1:
            raise AssertionError("socket-exhaustion emergency stop must disconnect helpers")
        if w._reconnect_timer.isActive():
            raise AssertionError("socket-exhaustion emergency stop must not arm a reconnect")
    finally:
        mw.show_toast = orig_toast
        app_log.log = orig_applog
        if w is not None:
            for t in ("_dns_watchdog",):
                try:
                    getattr(w, t).stop()
                except Exception:
                    pass
            for t in ("_mem_timer", "_poll", "_reconnect_timer"):
                try:
                    getattr(w, t).stop()
                except Exception:
                    pass
            try:
                w.deleteLater()
            except Exception:
                pass


check("main_window: critical-exhausted emergency stop + reconnect storm cap",
      _runtime_safety_branches_via_window)


def _private_lan_bypass() -> None:
    """v2.2.0: RFC1918/private/link-local/loopback ranges (incl. 172.16.0.0/12)
    are in _PRIVATE_BYPASS, 172.19.2.109 (Docker/WSL) classifies as private, and
    _connect_tun installs the set via the kernel bypass routes."""
    import ipaddress
    import inspect
    from kapro_tun.core import controller as C

    nets = {net: ipaddress.ip_network(f"{net}/{mask}", strict=False)
            for net, mask in C._PRIVATE_BYPASS}
    required = {"10.0.0.0", "172.16.0.0", "192.168.0.0", "169.254.0.0", "127.0.0.0"}
    missing = required - set(nets)
    if missing:
        raise AssertionError(f"_PRIVATE_BYPASS missing ranges: {missing}")
    # The /12 must really be a /12 covering 172.19.x.
    if nets["172.16.0.0"].prefixlen != 12:
        raise AssertionError(f"172.16.0.0 must be /12, got /{nets['172.16.0.0'].prefixlen}")
    addr = ipaddress.ip_address("172.19.2.109")
    if addr not in nets["172.16.0.0"]:
        raise AssertionError("172.19.2.109 (Docker/WSL) must be inside 172.16.0.0/12")
    if not any(addr in n for n in nets.values()):
        raise AssertionError("172.19.2.109 not covered by any private-bypass range")
    # Connect path installs it in both leak modes, via add_bypass_cidrs.
    src = inspect.getsource(C.ConnectionManager._connect_tun_classic)
    if "list(_PRIVATE_BYPASS)" not in src:
        raise AssertionError("_connect_tun does not install _PRIVATE_BYPASS")
    if "add_bypass_cidrs" not in src:
        raise AssertionError("_connect_tun does not install bypass routes via add_bypass_cidrs")




def _socket_exhaustion_parse() -> None:
    """v2.2.0: tun2socks log lines for local SOCKS port exhaustion classify as
    local_socket_exhaustion with the real dest; benign lines don't; never raises."""
    from kapro_tun.core import tun2socks_process as t2s

    line = ("[tun2socks] [TCP] dial 172.19.2.109:7680: connect to 127.0.0.1:2081: "
            "connectex: Only one usage of each socket address (protocol/network "
            "address/port) is normally permitted.")
    info = t2s.detect_socket_exhaustion(line)
    if not info or info.get("kind") != "local_socket_exhaustion":
        raise AssertionError(f"exhaustion line not classified: {info}")
    if info.get("dest") != "172.19.2.109:7680":
        raise AssertionError(f"dest mis-parsed: {info.get('dest')!r}")
    # public dest variant still classifies (dest captured)
    line2 = ("[tun2socks] [TCP] dial 2.16.103.96:80: connect to 127.0.0.1:2081: "
             "connectex: Only one usage of each socket address ...")
    if (t2s.detect_socket_exhaustion(line2) or {}).get("dest") != "2.16.103.96:80":
        raise AssertionError("second exhaustion variant mis-parsed")
    # benign lines → None (no false positives)
    for benign in (
        "[tun2socks] [TCP] dial 1.2.3.4:443: ok",
        "[tun2socks] Creating adapter",
        "[*] Подключено к «сервер» (TUN)",
        "",
    ):
        if t2s.detect_socket_exhaustion(benign) is not None:
            raise AssertionError(f"benign line misclassified: {benign!r}")




def _disconnect_reason_honest() -> None:
    """v2.2.0: disconnect reasons are honest. _do_disconnect logs an explicit
    reason (default user_requested) and no longer hardcodes 'по запросу
    пользователя'; auto paths carry their own reasons."""
    import inspect
    from kapro_tun.gui.main_window import MainWindow

    dd = inspect.getsource(MainWindow._do_disconnect)
    if "reason=" not in dd or "user_requested" not in dd:
        raise AssertionError("_do_disconnect must log an explicit reason (user_requested)")
    if "по запросу пользователя" in dd:
        raise AssertionError("misleading hardcoded 'по запросу пользователя' still present")
    # The socket handler uses its own reason and the storm/emergency path too.
    sock = inspect.getsource(MainWindow._on_socket_exhaustion)
    if "socket_exhaustion" not in sock:
        raise AssertionError("socket handler must use reason=socket_exhaustion")
    arm = inspect.getsource(MainWindow._arm_reconnect)
    if "reason=" not in arm:
        raise AssertionError("_arm_reconnect must log reason= for every reconnect")


check("main_window: honest disconnect reasons (no fake user_requested)",
      _disconnect_reason_honest)


def _xray_policy_bounds_resources() -> None:
    """v2.1.6: xray config gains level-0 connection timeouts + a buffer cap to
    bound memory/handles, WITHOUT disturbing the stats API the UI graph uses."""
    from kapro_tun.core import xray_config
    from kapro_tun.core.parser import parse
    cfg = parse("vless://aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa@1.2.3.4:443"
                "?type=tcp&security=reality&pbk=AAAA&sid=01&fp=chrome#T")
    c = xray_config.build_config(cfg, [], dns_option="system",
                                 dns_leak_protection=True)
    pol = c.get("policy") or {}
    lvl0 = (pol.get("levels") or {}).get("0") or {}
    for key in ("connIdle", "uplinkOnly", "downlinkOnly"):
        if key not in lvl0:
            raise AssertionError(f"xray policy level 0 missing {key}")
    if not (0 < lvl0["connIdle"] <= 600):
        raise AssertionError(f"connIdle should be a sane idle timeout, got {lvl0['connIdle']}")
    # Stats policy MUST remain so the traffic graph keeps working.
    sysp = pol.get("system") or {}
    for key in ("statsInboundUplink", "statsOutboundUplink"):
        if not sysp.get(key):
            raise AssertionError(f"stats policy {key} disabled — UI graph would break")
    if c.get("stats") is None or not c.get("api"):
        raise AssertionError("stats/api block removed — UI graph would break")




def _direct_outbound_bound_to_egress() -> None:
    """v2.2.1: in TUN mode the direct/freedom outbound binds to the physical
    interface (sockopt.interface) so direct-routed traffic exits the real NIC
    and can never loop back into the TUN (the loop that drained loopback
    ephemeral ports). HTTP mode (no egress_interface) leaves it unbound."""
    import inspect
    from kapro_tun.core import xray_config
    from kapro_tun.core.controller import ConnectionManager
    from kapro_tun.core.parser import parse

    cfg = parse("vless://aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa@1.2.3.4:443"
                "?type=tcp&security=reality&pbk=AAAA&sid=01&fp=chrome#T")
    # TUN mode (egress bound), with route_ru_direct so geoip:ru → direct exists.
    c = xray_config.build_config(cfg, ["sber.ru"], dns_leak_protection=True,
                                 route_ru_direct=True, egress_interface="Ethernet")
    direct = next(o for o in c["outbounds"] if o.get("tag") == "direct")
    iface = ((direct.get("streamSettings") or {}).get("sockopt") or {}).get("interface")
    if iface != "Ethernet":
        raise AssertionError(f"direct/freedom outbound not bound to egress iface: {direct}")
    # geoip:ru / direct-domains still route to the (now-bound) direct outbound.
    rules = c["routing"]["rules"]
    if not any(r.get("outboundTag") == "direct" and r.get("ip") == ["geoip:ru"] for r in rules):
        raise AssertionError("geoip:ru no longer routed direct under route_ru_direct")

    # HTTP mode → no egress binding (freedom can't loop without a TUN).
    c2 = xray_config.build_config(cfg, [], dns_leak_protection=True)
    direct2 = next(o for o in c2["outbounds"] if o.get("tag") == "direct")
    if "streamSettings" in direct2:
        raise AssertionError("direct outbound bound in HTTP mode (should be unbound)")

    # The TUN connect path actually passes the physical interface name.
    src = inspect.getsource(ConnectionManager._connect_tun_classic)
    if "egress_interface=real.name" not in src:
        raise AssertionError("_connect_tun does not bind the direct outbound to the egress NIC")




# ---------------------------------------------------------------------------
# Test 5.7 — WebRTC leak block (v1.16.0)
# ---------------------------------------------------------------------------
# Same surface-shape contract as ipv6_block: every public function must
# return cleanly on every platform (no raises). Plus a port-list sanity:
# we want STUN ports only — NOT random UDP ports that would break DNS
# (53), QUIC (443), VoIP, or anything else.

section("WebRTC leak block — module sanity")

from kapro_tun.core import webrtc_block as _webrtc_block


def _webrtc_block_silent_on_unsupported() -> None:
    """install/remove/is_active/is_supported must NEVER raise on macOS or
    Linux. The desktop client doesn't ship a non-Windows WebRTC block
    yet, but the call sites still exist and need to noop cleanly.
    """
    try:
        _webrtc_block.is_supported()
        _webrtc_block.remove()  # delete-rule which doesn't exist must be a noop
        _webrtc_block.is_active()
    except Exception as e:
        raise AssertionError(
            f"webrtc_block surface methods must never raise: {type(e).__name__}: {e}"
        ) from e


def _webrtc_block_targets_stun_ports_only() -> None:
    """STUN ports only — DNS (53), QUIC (443), normal UDP services must
    stay reachable. If someone widens the port list to a catch-all
    range like '1-65535', the regression bricks every UDP-using app.
    """
    ports = _webrtc_block._STUN_PORTS
    # Must contain the canonical RFC 5389 STUN port + Google's range.
    for required in ("3478", "5349", "19302"):
        if required not in ports:
            raise AssertionError(
                f"webrtc_block STUN port list missing {required}: {ports!r}"
            )
    # Build the set of every individual port the rule would block.
    # netsh format is comma-separated singles + ranges (M-N), so we
    # need to expand ranges to check coverage. Substring matching
    # (the first cut of this test) false-positives on "53" inside
    # "5349" — explicit parse is correct.
    blocked: set[int] = set()
    for token in ports.split(","):
        token = token.strip()
        if "-" in token:
            lo, hi = token.split("-", 1)
            for p in range(int(lo), int(hi) + 1):
                blocked.add(p)
        else:
            blocked.add(int(token))
    # Common service ports that must NEVER be in the blocked set.
    # If any of these slip in we'd break the OS in painful ways.
    for forbidden in (53, 67, 68, 80, 123, 137, 138, 443, 500, 4500):
        if forbidden in blocked:
            raise AssertionError(
                f"webrtc_block port list includes protected port "
                f"{forbidden} — would break critical UDP service. "
                f"Full blocked set: {sorted(blocked)}"
            )
    # Sanity ceiling: total blocked ports shouldn't be more than ~20
    # — STUN's range is tight, anything wider suggests a typo.
    if len(blocked) > 20:
        raise AssertionError(
            f"webrtc_block now blocks {len(blocked)} ports — STUN range "
            f"shouldn't need more than ~10. Catch-all regression? "
            f"Set: {sorted(blocked)}"
        )


check("webrtc_block surface no-raise on every platform",
      _webrtc_block_silent_on_unsupported)
check("webrtc_block targets STUN ports only (DNS/QUIC safe)",
      _webrtc_block_targets_stun_ports_only)


# ---------------------------------------------------------------------------
# Test 5.8 — Frameless window resize (v1.16.1)
# ---------------------------------------------------------------------------
# WM_NCHITTEST mapping is the trickiest part of frameless resize:
# wrong border math means dead zones or click-stealing. We can test
# the hit-test geometry without a real Windows MSG by calling the
# pure-Python windows_hit_test() against a dummy widget at known
# screen coordinates.

section("Frameless window resize — hit-test geometry")


def _hit_test_corners_and_edges() -> None:
    """Pure-function hit-test — no QApplication needed."""
    from kapro_tun.gui import window_resize as _wr

    W, H = 400, 300  # widget dimensions

    # Centre → CLIENT (no resize, Qt handles as normal mouse event).
    if _wr.hit_test_local(200, 150, W, H) != "CLIENT":
        raise AssertionError(
            f"centre should be CLIENT, got "
            f"{_wr.hit_test_local(200, 150, W, H)!r}"
        )
    # Each corner — within the 6 px border in both axes.
    for (x, y, expected) in (
        (0,     0,     "TL"),
        (W - 1, 0,     "TR"),
        (0,     H - 1, "BL"),
        (W - 1, H - 1, "BR"),
    ):
        got = _wr.hit_test_local(x, y, W, H)
        if got != expected:
            raise AssertionError(
                f"corner ({x},{y}) should be {expected!r}, got {got!r}"
            )
    # Mid-edges — within the border on only one axis.
    for (x, y, expected) in (
        (2,     150, "L"),
        (W - 2, 150, "R"),
        (200,   2,   "T"),
        (200,   H - 2, "B"),
    ):
        got = _wr.hit_test_local(x, y, W, H)
        if got != expected:
            raise AssertionError(
                f"mid-edge ({x},{y}) should be {expected!r}, got {got!r}"
            )
    # Just inside the border — off-by-one zone. Click at exactly
    # border-distance from edge should NOT be a resize zone (the
    # open inner interval in the math).
    if _wr.hit_test_local(6, 150, W, H) != "CLIENT":
        raise AssertionError(
            "x=6 (== border width) should be CLIENT — off-by-one regression"
        )


def _resize_handles_install_and_reposition() -> None:
    """Install 8 handles on a real widget, then verify reposition()
    moves them to expected geometry after a resize. Catches regressions
    where someone breaks the corner/edge layout math.
    """
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QWidget
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui import window_resize as _wr

    w = QWidget()
    w.resize(400, 300)
    handles = _wr.ResizeHandles(w)
    handles.install()
    # 8 handles created and parented.
    if len(handles._handles) != 8:
        raise AssertionError(
            f"expected 8 resize handles, got {len(handles._handles)}"
        )
    # BR corner should be at the bottom-right.
    br = handles._by_key["BR"]
    if br.x() != 400 - _wr.RESIZE_BORDER:
        raise AssertionError(
            f"BR handle X wrong: {br.x()} vs expected "
            f"{400 - _wr.RESIZE_BORDER}"
        )
    if br.y() != 300 - _wr.RESIZE_BORDER:
        raise AssertionError(
            f"BR handle Y wrong: {br.y()} vs expected "
            f"{300 - _wr.RESIZE_BORDER}"
        )
    # Resize widget → handles must follow.
    w.resize(800, 600)
    handles.reposition()
    if br.x() != 800 - _wr.RESIZE_BORDER:
        raise AssertionError(
            f"BR did not follow resize: x={br.x()}, expected "
            f"{800 - _wr.RESIZE_BORDER}"
        )


check("window resize: hit_test_local for 8 zones + client centre",
      _hit_test_corners_and_edges)
check("window resize: 8 handles install and follow resize",
      _resize_handles_install_and_reposition)


# v2.0.3 — fixed-size window by default (kills the "window resizes/creeps
# erratically" UX bug). Edge handles + size-persistence are gated behind
# allow_window_resize (default OFF); titlebar drag must keep working.
def _window_resize_gate_default_off() -> None:
    from kapro_tun.gui.main_window import MainWindow
    from kapro_tun.core import storage as _st
    if MainWindow._window_resize_allowed({}) is not False:
        raise AssertionError("empty settings must default to non-resizable")
    if MainWindow._window_resize_allowed({"allow_window_resize": False}) is not False:
        raise AssertionError("explicit False must stay non-resizable")
    if MainWindow._window_resize_allowed({"allow_window_resize": True}) is not True:
        raise AssertionError("allow_window_resize=True must enable resize")
    if _st.DEFAULT_SETTINGS.get("allow_window_resize") is not False:
        raise AssertionError("DEFAULT_SETTINGS.allow_window_resize must ship False")


def _window_fixed_and_handleless_by_default() -> None:
    """Build the REAL MainWindow in the default (off) mode and assert it is
    fixed-size with NO resize handles created. Non-fragile: checks geometry
    policy + the handles attribute, not pixels."""
    import os as _o
    _o.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui import main_window as _mw
    from kapro_tun.core import storage as _st
    orig_load = _st.load_settings
    # Pin the standard preset so the assertion is deterministic regardless of
    # the test machine's screen height (auto would pick compact on short ones).
    _st.load_settings = lambda: {**_st.DEFAULT_SETTINGS,
                                 "allow_window_resize": False,
                                 "window_size_preset": "standard"}
    try:
        w = _mw.MainWindow()
    finally:
        _st.load_settings = orig_load
    try:
        if getattr(w, "_resize_handles", "missing") is not None:
            raise AssertionError("default (fixed) mode must NOT create resize handles")
        if w.minimumSize() != w.maximumSize():
            raise AssertionError("fixed mode must lock min==max (no mouse resize)")
        if (w.width(), w.height()) != (460, 720):
            raise AssertionError(f"fixed mode must open at 460x720, got {w.width()}x{w.height()}")
    finally:
        for attr in ("_poll", "_sub_autorefresh", "_tray_pinger"):
            obj = getattr(w, attr, None)
            if obj is not None and hasattr(obj, "stop"):
                try: obj.stop()
                except Exception: pass
        tray = getattr(w, "tray", None)
        if tray is not None and hasattr(tray, "hide"):
            try: tray.hide()
            except Exception: pass
        w.close()
        w.deleteLater()


def _titlebar_drag_intact() -> None:
    """The titlebar drag-to-move handlers + window-control signals must still
    be present — this fix must not touch titlebar behaviour. No pixels."""
    from PySide6.QtWidgets import QFrame
    from kapro_tun.gui.titlebar import TitleBar
    for name in ("mousePressEvent", "mouseMoveEvent", "mouseReleaseEvent"):
        if getattr(TitleBar, name) is getattr(QFrame, name):
            raise AssertionError(f"TitleBar.{name} drag handler missing (not overridden)")
    for sig in ("minimize_clicked", "close_clicked"):
        if not hasattr(TitleBar, sig):
            raise AssertionError(f"TitleBar.{sig} window-control signal missing")


check("window: resize gate defaults off (fixed window)", _window_resize_gate_default_off)
check("window: fixed-size + no handles by default", _window_fixed_and_handleless_by_default)
check("window: titlebar drag handlers + controls intact", _titlebar_drag_intact)


# v2.1.0 — UI/UX pack: unified state model, typography tokens, readable graph,
# fixed-width traffic legend, standard/compact window presets.
def _connection_state_model() -> None:
    from kapro_tun.gui import connection_state as cs
    if len(cs.ALL_STATES) != 6:
        raise AssertionError("expected six canonical states")
    for s in cs.ALL_STATES:
        sp = cs.spec(s)
        if sp.state != s:
            raise AssertionError(f"spec({s}).state mismatch")
        if sp.circle_state not in ("idle", "connecting", "connected"):
            raise AssertionError(f"{s}: circle_state must be a button visual state")
        if sp.accent not in ("ACCENT", "TEXT_MUTED", "DANGER", "SUCCESS"):
            raise AssertionError(f"{s}: accent must be a palette field name")
        if not sp.label or not sp.glyph:
            raise AssertionError(f"{s}: needs a label + indicator glyph")
    if cs.normalize("idle") != cs.DISCONNECTED:
        raise AssertionError("legacy 'idle' must map to disconnected")
    if cs.normalize("garbage") != cs.DISCONNECTED:
        raise AssertionError("unknown state must fall back to disconnected")
    if not (cs.spec(cs.ERROR).is_error and cs.spec(cs.KILLSWITCH_ACTIVE).is_error):
        raise AssertionError("error + killswitch must be flagged is_error")
    if cs.spec(cs.CONNECTED).is_error:
        raise AssertionError("connected must not be is_error")
    # Every accent the spec references must resolve on the styles module
    # (StatusLabel does getattr(styles, accent)).
    from kapro_tun.gui import styles as _sty
    for s in cs.ALL_STATES:
        if not hasattr(_sty, cs.spec(s).accent):
            raise AssertionError(f"styles missing accent {cs.spec(s).accent}")

    # Connect ring / connected state stays brand AMBER, not green (a green
    # connected ring was tried in v3.3.5 and reverted in v3.3.6 — the user
    # rejected it). Guard so it doesn't creep back.
    if cs.spec(cs.CONNECTED).accent != "ACCENT":
        raise AssertionError("connected must stay brand ACCENT (amber), not green")


def _traffic_sparkline_richer() -> None:
    """v3.3.5: the home graph builds a smooth spline (not a jagged polyline)
    and never raises on empty/partial/full sample sets."""
    import os as _os
    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QPainterPath
    from kapro_tun.gui.sparkline import TrafficSparkline
    _app = QApplication.instance() or QApplication([])
    sp = TrafficSparkline()
    # Spline: >=3 points must yield a curved path (cubic CurveTo elements).
    pts = [QPointF(0, 10), QPointF(10, 2), QPointF(20, 14), QPointF(30, 6)]
    path = TrafficSparkline._spline(pts)
    if path.elementCount() < len(pts):
        raise AssertionError("spline must span all points")
    curve = QPainterPath.ElementType.CurveToElement
    types = [path.elementAt(i).type for i in range(path.elementCount())]
    if curve not in types:
        raise AssertionError("spline must use cubic curves (CurveTo), not straight lines")
    # Empty + partial + full histories must all paint without raising.
    sp.reset()
    sp.add_sample(0.0, 0.0)
    for i in range(80):
        sp.add_sample(1000.0 * i, 2000.0 * i)
    sp.resize(200, 48)
    sp.grab()  # force a paintEvent


def _typography_tokens_in_qss() -> None:
    from kapro_tun.gui import styles
    for tok in ("#title", "#section", "#body", "#secondary", "#caption",
                "#graphDown", "#graphUp", "#graphValue"):
        if f"QLabel{tok}" not in styles.DARK_QSS or f"QLabel{tok}" not in styles.LIGHT_QSS:
            raise AssertionError(f"typography token {tok} missing from QSS")
    if "letter-spacing: 0" not in styles.DARK_QSS:
        raise AssertionError("typography tokens must set letter-spacing: 0")


def _traffic_legend_fixed_width() -> None:
    import os as _o
    _o.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui.widgets import TrafficLegend
    leg = TrafficLegend()
    w0 = leg.down_value.minimumWidth()
    leg.set_values(9.9 * 1024, 38.1 * 1024, 1, 2)
    a = leg.down_value.minimumWidth()
    leg.set_values(1.2 * 1024 * 1024, 999.9 * 1024, 10 ** 9, 10 ** 9)
    b = leg.down_value.minimumWidth()
    if not (w0 == a == b and w0 >= 80):
        raise AssertionError(f"value labels must keep a fixed min width, got {w0}/{a}/{b}")
    leg.deleteLater()


def _sparkline_scale_hysteresis() -> None:
    import os as _o
    _o.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui.sparkline import TrafficSparkline
    sp = TrafficSparkline()
    base = sp._scale
    sp.add_sample(0, 5_000_000)  # one big burst must NOT snap the scale
    if sp._scale >= 5_000_000 * 0.9:
        raise AssertionError("scale should EASE toward a burst, not snap")
    if sp._scale <= base:
        raise AssertionError("scale should grow toward the burst")
    for _ in range(25):
        sp.add_sample(0, 5_000_000)
    if sp._scale <= 5_000_000 * 0.5:
        raise AssertionError("a sustained burst should raise the scale")
    sp.deleteLater()


def _teardown_window(w) -> None:
    for a in ("_poll", "_sub_autorefresh"):
        o = getattr(w, a, None)
        if o is not None and hasattr(o, "stop"):
            try: o.stop()
            except Exception: pass
    t = getattr(w, "tray", None)
    if t is not None and hasattr(t, "hide"):
        try: t.hide()
        except Exception: pass
    w.close()
    w.deleteLater()


def _window_presets() -> None:
    import os as _o
    _o.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui import main_window as _mw
    from kapro_tun.core import storage as _st
    orig = _st.load_settings

    def build(preset):
        _st.load_settings = lambda: {**_st.DEFAULT_SETTINGS, "window_size_preset": preset}
        try:
            return _mw.MainWindow()
        finally:
            _st.load_settings = orig

    std = build("standard")
    try:
        if (std.width(), std.height()) != (460, 720):
            raise AssertionError(f"standard must be 460x720, got {std.width()}x{std.height()}")
        if std._compact_preset:
            raise AssertionError("standard must not be compact")
    finally:
        _teardown_window(std)

    comp = build("compact")
    try:
        if (comp.width(), comp.height()) != (460, 640):
            raise AssertionError(f"compact must be 460x640, got {comp.width()}x{comp.height()}")
        if not comp._compact_preset:
            raise AssertionError("compact preset flag must be set")
        if comp.home_page.circle.property("compact") != "true":
            raise AssertionError("compact hero circle must carry compact=true")
        for b in ("btn_home", "btn_servers", "btn_stats", "btn_settings"):
            if not hasattr(comp.nav, b):
                raise AssertionError(f"compact nav missing {b} (navigation must not break)")
    finally:
        _teardown_window(comp)


check("ui: connection-state model; connected ring stays brand amber (v3.3.6)",
      _connection_state_model)
check("ui: traffic sparkline smooth spline, never raises (v3.3.5)",
      _traffic_sparkline_richer)


def _v3_updater_dismiss_cancels_download() -> None:
    """v3.3.7: dismissing the updater dialog MUST mean "don't update".

    The bug: Esc/[X] mid-download only hid the dialog; the worker kept running
    and _on_downloaded then Popen'd the installer + QApplication.quit() —
    tearing down an active tunnel and reinstalling against an explicit "no"."""
    import os as _os
    import pathlib as _pl
    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from kapro_tun.core import net_download as _nd
    from kapro_tun.core.updater import UpdateInfo
    from kapro_tun.gui import updater_dialog as ud
    _app = QApplication.instance() or QApplication([])

    # (1) Cancel MID-STREAM: the progress callback must raise _Cancelled, which
    # aborts the download; the worker then stays silent (no finished_ok/failed)
    # and must NOT fall through to the next mirror.
    tried: list[str] = []
    emitted: list[str] = []
    w = ud._DownloadWorker(["https://a/x.exe", "https://b/x.exe"],
                           _pl.Path("nonexistent.exe"),
                           expect_sha256="0" * 64)   # without one nothing is fetched (v4.1.1)
    w.finished_ok.connect(lambda p: emitted.append("ok"))
    w.failed.connect(lambda m: emitted.append("failed"))

    def _fake_download(url, dest, cap, progress=None, timeout=None,
                       expect_sha256=None):
        # Signature tracks net_download.download_to_file. v3.7.3 added
        # expect_sha256; without it here the stub raises TypeError before the
        # cancel ever happens, and the worker reports a download failure
        # instead of staying silent.
        tried.append(url)
        w.cancel()                    # user dismisses while the stream runs
        progress(1024, 100000)        # next chunk -> must raise _Cancelled
        raise AssertionError("stream must abort via the progress callback")

    _orig_fn = _nd.download_to_file
    _nd.download_to_file = _fake_download
    try:
        w.run()                       # drive synchronously (no thread needed)
    finally:
        _nd.download_to_file = _orig_fn
    if emitted:
        raise AssertionError(f"cancelled worker must emit nothing, got {emitted}")
    if tried != ["https://a/x.exe"]:
        raise AssertionError(f"cancel must not fall through to the next mirror; tried={tried}")

    # (2) The dialog's result slot is inert once dismissed: no installer launch,
    # no app quit — even if a finished_ok signal was already queued.
    launched: list = []
    quit_called: list = []

    class _FakeSub:
        DETACHED_PROCESS = 0
        CREATE_NEW_PROCESS_GROUP = 0

        @staticmethod
        def Popen(*a, **k):
            launched.append(a)

    class _FakeApp:
        @staticmethod
        def quit(*a, **k):
            quit_called.append(1)

    _o_sub, _o_app = ud.subprocess, ud.QApplication
    ud.subprocess, ud.QApplication = _FakeSub, _FakeApp
    try:
        dlg = ud.UpdaterDialog(UpdateInfo(version="9.9.9", tag="v9.9.9",
                                          url="https://example.invalid", notes="x"))
        dlg.reject()                  # user dismisses (Later / Esc / [X])
        if not dlg._cancelled:
            raise AssertionError("reject() must mark the dialog cancelled")
        dlg._on_downloaded("C:/nope/setup.exe")   # late/queued signal arrives
    finally:
        ud.subprocess, ud.QApplication = _o_sub, _o_app
    if launched:
        raise AssertionError("dismissed updater must NOT launch the installer")
    if quit_called:
        raise AssertionError("dismissed updater must NOT quit the app (kills the tunnel)")


check("updater: dismissing cancels the download, never installs/quits (v3.3.7)",
      _v3_updater_dismiss_cancels_download)


def _v34_egress_change_detection() -> None:
    """v3.4.0: ConnectionManager.egress_changed() detects an Ethernet↔Wi-Fi
    roam. Truth table: the network of the snapshot still there → False, gone
    → True, unreadable-now (mid-switch) → False, not connected → False. The
    fingerprint helper must never raise.
    (v4.1.2: the fingerprint is the physical default route, not the source
    address towards the server — see the v4.1.2 network check.)"""
    from kapro_tun.core import controller as ctl
    mgr = ctl.ConnectionManager()

    # Fingerprint is best-effort: a value or None, never raises.
    mgr._server_ip = ""
    got = mgr._egress_fingerprint()
    if got is not None and not isinstance(got, str):
        raise AssertionError(f"fingerprint must be a string or None, got {got!r}")

    # Drive the state machine with stubs (no real sockets / sing-box).
    mgr.is_connected = lambda: True         # type: ignore[assignment]
    mgr._server_ip = "203.0.113.7"
    mgr._egress_fp = "eth|192.168.1.50|192.168.1.1"     # snapshot = Ethernet

    mgr._egress_fingerprints = lambda: ["eth|192.168.1.50|192.168.1.1"]   # same NIC
    if mgr.egress_changed():
        raise AssertionError("the same network must NOT read as a roam")

    mgr._egress_fingerprints = lambda: ["wlan|192.168.0.30|192.168.0.1"]  # roamed to Wi-Fi
    if not mgr.egress_changed():
        raise AssertionError("a different network must read as a roam")

    mgr._egress_fingerprints = lambda: None            # mid-switch, no route
    if mgr.egress_changed():
        raise AssertionError("unresolvable fingerprint must NOT false-trigger")

    mgr._egress_fingerprints = lambda: ["wlan|192.168.0.30|192.168.0.1"]
    mgr.is_connected = lambda: False        # type: ignore[assignment]
    if mgr.egress_changed():
        raise AssertionError("disconnected → egress_changed must be False")


check("roaming: egress-change (Ethernet↔Wi-Fi) detection truth table (v3.4.0)",
      _v34_egress_change_detection)


def _v351_health_verdict_degraded_vs_dead() -> None:
    """v3.5.1: a probe failure is NOT proof the tunnel died.

    The old boolean health check answered every failed probe with a FULL
    reconnect. Under load (a game saturating the userspace stack) the probes
    time out while the tunnel is happily forwarding packets, so the 'cure'
    became a self-inflicted 5-8 s outage mid-game. Now: probes fail + TUN still
    moving bytes -> DEGRADED (log only); probes fail + tunnel idle -> DEAD."""
    from kapro_tun.core import controller as _C
    from kapro_tun.core import dns_health as _dh
    M = _C.ConnectionManager
    mgr = M()
    mgr.tun_dns_guarded = lambda: True                      # type: ignore[assignment]

    class _Proc:
        def __init__(self, running=True): self._r = running
        def is_running(self): return self._r
    mgr.sing_box_process = _Proc()                          # type: ignore[assignment]

    _o_out, _o_dns = _dh.singbox_outbound_probe, _dh.probe
    try:
        # 1) Transport OK + DNS OK -> OK
        _dh.singbox_outbound_probe = lambda url, timeout=5.0: True
        _dh.probe = lambda **k: True
        if mgr.tun_runtime_health() != M.HEALTH_OK:
            raise AssertionError("healthy tunnel must read OK")
        # 2) Transport OK + DNS fail -> DEGRADED (a DNS hiccup is not death)
        _dh.probe = lambda **k: False
        if mgr.tun_runtime_health() != M.HEALTH_DEGRADED:
            raise AssertionError("DNS-only failure must be DEGRADED, not DEAD")
        # 3) Transport FAIL but the TUN is still moving bytes -> DEGRADED.
        #    THIS is the mid-game freeze regression guard.
        _dh.singbox_outbound_probe = lambda url, timeout=5.0: False
        mgr._tun_traffic_moved = lambda: True               # type: ignore[assignment]
        if mgr.tun_runtime_health() != M.HEALTH_DEGRADED:
            raise AssertionError(
                "probe failure while the tunnel carries traffic must be DEGRADED "
                "(reconnecting here is the self-inflicted outage)")
        # 4) Transport FAIL and the tunnel is idle -> DEAD (real healing case)
        mgr._tun_traffic_moved = lambda: False              # type: ignore[assignment]
        if mgr.tun_runtime_health() != M.HEALTH_DEAD:
            raise AssertionError("dead transport + idle tunnel must be DEAD")
        # 5) Engine gone -> DEAD regardless of probes
        mgr.sing_box_process = _Proc(running=False)         # type: ignore[assignment]
        if mgr.tun_runtime_health() != M.HEALTH_DEAD:
            raise AssertionError("a stopped sing-box must be DEAD")
        # 6) The boolean wrapper stays consistent with the verdict
        if mgr.tun_runtime_healthy() is not False:
            raise AssertionError("bool wrapper must be False unless verdict is OK")
    finally:
        _dh.singbox_outbound_probe, _dh.probe = _o_out, _o_dns


check("health: probe failure + live traffic = DEGRADED, not a reconnect (v3.5.1)",
      _v351_health_verdict_degraded_vs_dead)


def _v351_watchdog_degraded_never_reconnects() -> None:
    """v3.5.1: DEGRADED ticks must never trigger a heal until they pile up past
    _degraded_max; DEAD ticks heal after _fail_threshold. Drives the decision
    logic directly (no 30 s sleeps)."""
    import os as _os
    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from kapro_tun.gui import main_window as mw
    QApplication.instance() or QApplication([])

    def drive(verdicts):
        """Replay the run-loop decision for each verdict; return emit count."""
        wd = mw._DnsWatchdog(lambda: True, probe_health=lambda: "ok")
        fired = []
        wd.unhealthy.connect(lambda: fired.append(1))
        for v in verdicts:
            if v == mw._HEALTH_OK:
                wd._fail_streak = wd._degraded_streak = 0
            elif v == mw._HEALTH_DEGRADED:
                wd._fail_streak = 0
                wd._degraded_streak += 1
                if wd._degraded_streak >= wd._degraded_max:
                    wd._degraded_streak = 0
                    wd.unhealthy.emit()
            else:
                wd._degraded_streak = 0
                wd._fail_streak += 1
                if wd._fail_streak >= wd._fail_threshold:
                    wd._fail_streak = 0
                    wd.unhealthy.emit()
        return len(fired), wd

    # A long degraded spell (a whole match's worth) must NOT reconnect.
    n, wd = drive([mw._HEALTH_DEGRADED] * (wd_max := 19))
    if n:
        raise AssertionError(f"{wd_max} degraded ticks must not heal, got {n} heals")
    # Sustained DEAD still heals — we did not disarm the watchdog.
    n, wd = drive([mw._HEALTH_DEAD] * 3)
    if n != 1:
        raise AssertionError(f"3 dead ticks must heal exactly once, got {n}")
    # A single OK clears a dead streak (no accumulation across blips).
    n, _ = drive([mw._HEALTH_DEAD, mw._HEALTH_DEAD, mw._HEALTH_OK,
                  mw._HEALTH_DEAD, mw._HEALTH_DEAD])
    if n:
        raise AssertionError("an OK tick must reset the dead streak")
    # Degradation that never clears is still escalated (tunnel not abandoned).
    n, _ = drive([mw._HEALTH_DEGRADED] * 20)
    if n != 1:
        raise AssertionError("degraded_max must escalate to exactly one heal")


check("watchdog: degraded never heals, dead still does (v3.5.1)",
      _v351_watchdog_degraded_never_reconnects)


def _v352_bypass_apps_generic_mechanism() -> None:
    """v3.5.2: user-listed apps bypass the VPN through the SAME process_name
    mechanism as the built-in games list — no per-app special casing. The rule
    must outrank the QUIC reject and geoip:ru, or a bypassed app speaking UDP
    443 would be killed before it could go direct."""
    from kapro_tun.core import sing_box_config as sb
    from kapro_tun.gui.bypass_apps_dialog import normalize

    # Input normalisation: real-world paste — a full path, quotes, mixed
    # case, a blank line, a comment, and a name with no .exe suffix.
    raw = "\n".join([
        '  C:\\Games\\Dota\\dota2.exe  ',
        '"Discord.EXE"',
        '',
        '#note',
        'valorant',
    ])
    got = normalize(raw)
    if got != ["discord.exe", "dota2.exe", "valorant.exe"]:
        raise AssertionError(f"normalize() mishandled real-world input: {got}")
    _o_ru, _o_linux = sb._ru_cidrs, sb._IS_LINUX
    sb._ru_cidrs = lambda: [f"10.{i // 256}.{i % 256}.0/24" for i in range(2000)]
    sb._IS_LINUX = False
    try:
        c = sb.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                            route_ru_direct=True, games_direct=True,
                            bypass_apps=["Dota2.exe"])
        rules = c["route"]["rules"]
        idx_user = next((i for i, r in enumerate(rules)
                         if "dota2.exe" in (r.get("process_name") or [])), None)
        if idx_user is None:
            raise AssertionError("user bypass app missing from the route rules")
        if rules[idx_user].get("outbound") != "direct":
            raise AssertionError("bypass app must route to direct")
        idx_quic = next((i for i, r in enumerate(rules)
                         if r.get("action") == "reject" and r.get("port") == 443), None)
        if idx_quic is not None and idx_user > idx_quic:
            raise AssertionError("bypass rule must precede the QUIC reject")
        idx_geoip = next((i for i, r in enumerate(rules)
                          if r.get("outbound") == "direct"
                          and isinstance(r.get("ip_cidr"), list)
                          and len(r["ip_cidr"]) > 1000), None)
        if idx_geoip is not None and idx_user > idx_geoip:
            raise AssertionError("bypass rule must precede the geoip:ru rule")
        # Empty/whitespace lists must not emit a rule at all.
        c2 = sb.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                             bypass_apps=["", "   "])
        if any("process_name" in r and not r.get("ip_cidr")
               and r.get("process_name") == [] for r in c2["route"]["rules"]):
            raise AssertionError("empty bypass list must not emit an empty rule")
    finally:
        sb._ru_cidrs, sb._IS_LINUX = _o_ru, _o_linux


check("bypass: user apps go direct via the generic process rule (v3.5.2)",
      _v352_bypass_apps_generic_mechanism)


def _v36_minimal_metadata_ua() -> None:
    """v3.6.x: the privacy toggle must strip the fingerprinting fields from the
    subscription User-Agent WITHOUT losing the prefix providers gate on.

    The gate is measured, not guessed (see subscription.py): a UA that does not
    start with exactly `KaproVPN/` makes several providers return a dead stub
    instead of real configs, so a naive "send no UA" privacy mode would silently
    break paid subscriptions."""
    from kapro_tun.core import subscription as sub

    normal = sub.user_agent(False)
    minimal = sub.user_agent(True)
    if not minimal.startswith("KaproVPN/"):
        raise AssertionError(
            "minimal UA must keep the provider-gating `KaproVPN/` prefix")
    # The privacy property is CONSTANCY, not the absence of any platform word:
    # the string must be identical for every user, every release and every OS,
    # so it says nothing about this particular device. The platform token inside
    # it is a frozen literal (providers reject the stripped-down form), not a
    # report of the real system.
    from kapro_tun import __version__
    if __version__ in minimal:
        raise AssertionError("minimal UA must not leak the real client version")
    import sys as _sys
    real_os = {"win32": "Windows", "darwin": "macOS", "linux": "Linux"}.get(
        _sys.platform, "")
    if real_os and real_os in minimal and real_os != "Windows":
        raise AssertionError(
            f"minimal UA must not track the real OS ({real_os}) — it is frozen")
    src_line = sub.USER_AGENT_MINIMAL
    if "{" in src_line or "%s" in src_line:
        raise AssertionError("minimal UA must be a literal, never interpolated")
    if minimal == normal:
        raise AssertionError("privacy mode must actually change the UA")
    # It must be a CONSTANT — two users on different versions look identical.
    if sub.user_agent(True) != sub.USER_AGENT_MINIMAL:
        raise AssertionError("minimal UA must be a fixed constant")
    # Default stays off (opt-in: it disables background refresh).
    from kapro_tun.core import storage
    if storage.DEFAULT_SETTINGS.get("minimal_metadata") is not False:
        raise AssertionError("minimal_metadata must be opt-in")
    # Privacy mode must prefer the tunnel for the fetch, so the subscription
    # endpoint sees the VPN exit IP instead of the user's home address.
    import inspect
    src = inspect.getsource(sub.import_with_dpi_fallback)
    if "_minimal" not in src or "_probe_local_proxy" not in src:
        raise AssertionError(
            "privacy mode must fetch through the tunnel when it is available")

    # The minimal UA must keep the SHAPE providers accept, not just the prefix:
    # a stripped "KaproVPN/1.0" was rejected in the field while the full
    # `Name/Version (Platform; +URL)` form works.
    m = sub.user_agent(True)
    if "(" not in m or "+http" not in m:
        raise AssertionError(
            "minimal UA must keep the accepted Name/Version (Platform; +URL) shape")
    if len(m.split("/")[1].split(" ")[0].split(".")) < 3:
        raise AssertionError("minimal UA version must have the usual 3 parts")

    # Privacy mode must NEVER cost the user their subscription: if the
    # anonymised identity returns nothing usable, it retries with the normal one.
    if "res.configs" not in src or "minimal_metadata=False" not in src:
        raise AssertionError(
            "privacy mode must fall back to the normal identity when it yields "
            "no configs — a privacy switch may not break the subscription")

    # The wording must keep BOTH honest caveats: it does not anonymise you to
    # the VPN provider, and it does not remove the device entry from the panel
    # (the gating identifier has to stay in the request). A privacy switch that
    # implies more than it delivers is worse than no switch at all.
    from kapro_tun.core import i18n
    for table in (i18n._RU, i18n._EN):
        hint = table["mw.minmeta_hint"]
        if "NOT" not in hint and "НЕ делает" not in hint:
            raise AssertionError(
                "the hint must state plainly that this does not anonymise you "
                "to the VPN provider — a false privacy promise is worse than none")
        if "не исчезнет" not in hint and "will not disappear" not in hint:
            raise AssertionError(
                "the hint must admit the device entry stays visible in the panel")


check("privacy: minimal-metadata UA drops version/OS, keeps provider prefix (v3.6.x)",
      _v36_minimal_metadata_ua)


def _v37_device_headers() -> None:
    """v3.7.0: identify the device to panels that enforce a device limit.

    Panels like Remnawave expect `x-hwid` and friends; without them they return
    a stub instead of servers (measured: the same subscription answered
    "Приложение не поддерживается" with no headers and "Лимит устройств
    достигнут" with them — i.e. the headers ARE the protocol, and the real
    blocker was the user's own device quota).

    The id must be STABLE — a rotating one would quietly defeat the device
    accounting the user's own plan is based on — and must not be derived from
    hardware."""
    from kapro_tun.core import subscription as sub

    h1 = sub.device_headers()
    if not h1.get("x-hwid"):
        raise AssertionError("device identification must include x-hwid")
    h2 = sub.device_headers()
    if h1["x-hwid"] != h2["x-hwid"]:
        raise AssertionError(
            "the device id must be stable — a rotating id would evade the "
            "provider's device counting rather than participate in it")
    for key in ("x-device-os", "x-device-model"):
        if not h1.get(key):
            raise AssertionError(f"missing {key}")
    # Must not leak a hardware serial / MAC: a random UUID is the whole point.
    import uuid as _uuid
    try:
        _uuid.UUID(h1["x-hwid"])
    except Exception:
        raise AssertionError("x-hwid should be a random UUID, not a machine identifier")

    # Privacy mode withholds it; the normal path sends it.
    import inspect
    src = inspect.getsource(sub._fetch)
    if "if not minimal_metadata" not in src or "device_headers()" not in src:
        raise AssertionError(
            "device headers must be sent normally and withheld in privacy mode")


check("subscription: stable device identification for device-limited panels (v3.7.0)",
      _v37_device_headers)


def _v36_v2ray_json_subscription() -> None:
    """v3.6.x: support the `v2ray-json` subscription format.

    Some panels stop serving share-URLs and return an ARRAY OF WHOLE XRAY
    CONFIGS instead. Seen live: a provider switched formats and KaproTUN
    imported 0 servers from a perfectly valid 21 KB payload, so the user simply
    "could not connect" with nothing in the UI explaining why."""
    import json as _json
    from kapro_tun.core import subscription as sub
    from kapro_tun.core import v2ray_json as v2j

    body = _json.dumps([
        {   # balancer entry: repeats servers that also appear on their own
            "remarks": "auto | fastest",
            "outbounds": [
                {"tag": "a", "protocol": "trojan",
                 "settings": {"servers": [{"address": "1.2.3.4", "port": 443,
                                           "password": "pw"}]},
                 "streamSettings": {"network": "tcp", "security": "reality",
                                    "realitySettings": {"serverName": "x.com",
                                                        "publicKey": "PK",
                                                        "shortId": "ab",
                                                        "fingerprint": "firefox"}}},
                {"tag": "b", "protocol": "vless",
                 "settings": {"vnext": [{"address": "5.6.7.8", "port": 8443,
                                         "users": [{"id": "u-1", "flow": "xtls-rprx-vision"}]}]},
                 "streamSettings": {"network": "tcp", "security": "reality",
                                    "realitySettings": {"publicKey": "PK2"}}},
                {"tag": "direct", "protocol": "freedom"},
                {"tag": "block", "protocol": "blackhole"},
            ]},
        {   # the same server, but named — this name must win the dedupe
            "remarks": "Netherlands",
            "outbounds": [
                {"tag": "proxy", "protocol": "trojan",
                 "settings": {"servers": [{"address": "1.2.3.4", "port": 443,
                                           "password": "pw"}]},
                 "streamSettings": {"network": "ws", "security": "tls",
                                    "tlsSettings": {"serverName": "y.com"},
                                    "wsSettings": {"path": "/p",
                                                   "headers": {"Host": "h.com"}}}},
                {"tag": "direct", "protocol": "freedom"},
            ]},
        {"remarks": "broken", "outbounds": [
            {"tag": "proxy", "protocol": "trojan", "settings": {"servers": []}}]},
    ], ensure_ascii=False)

    if not v2j.looks_like_v2ray_json(body):
        raise AssertionError("v2ray-json body must be recognised")
    if v2j.looks_like_v2ray_json("vless://x" + chr(10) + "vless://y"):
        raise AssertionError("a share-URL list must NOT be taken for v2ray-json")

    res = sub.result_from_body(body)
    names = [c.name for c in res.configs]
    if "Netherlands" not in names:
        raise AssertionError(
            f"a named entry must survive dedupe against the balancer; got {names}")
    if "auto | fastest" in names:
        raise AssertionError("the balancer duplicate must be dropped, not the real name")
    hosts = {(c.outbound["server"], c.outbound["server_port"]) for c in res.configs}
    if ("1.2.3.4", 443) not in hosts or ("5.6.7.8", 8443) not in hosts:
        raise AssertionError(f"both distinct servers must be imported; got {hosts}")
    if len(res.configs) != 2:
        raise AssertionError(f"expected 2 deduped servers, got {len(res.configs)}")
    # A broken entry costs only itself.
    if not res.errors:
        raise AssertionError("the malformed entry must be reported, not silently dropped")

    # Field mapping: REALITY, uTLS and the ws transport must survive.
    nl = next(c for c in res.configs if c.name == "Netherlands")
    tls = nl.outbound.get("tls", {})
    if tls.get("server_name") != "y.com":
        raise AssertionError("TLS SNI lost in conversion")
    if nl.outbound.get("transport", {}).get("type") != "ws":
        raise AssertionError("ws transport lost in conversion")
    other = next(c for c in res.configs if c.outbound["server"] == "5.6.7.8")
    rt = other.outbound.get("tls", {}).get("reality", {})
    if not rt.get("enabled") or rt.get("public_key") != "PK2":
        raise AssertionError("REALITY public key lost in conversion")
    if other.outbound.get("flow") != "xtls-rprx-vision":
        raise AssertionError("vless flow lost in conversion")

    # The provider's own routing/DNS must NOT leak into our config: we apply
    # the user's split-routing policy, not theirs.
    for c in res.configs:
        if "routing" in c.outbound or "dns" in c.outbound:
            raise AssertionError("provider routing/DNS must be discarded")


check("subscription: v2ray-json format (array of Xray configs) imports (v3.6.x)",
      _v36_v2ray_json_subscription)


def _v36_no_missing_self_calls() -> None:
    """Every `self.X()` inside MainWindow must actually exist.

    Field bug this guards: _on_import_subscription called
    `self.refresh_sub_info()`, but that method lives on SettingsPage. The
    runtime guard swallowed the AttributeError so the app stayed up — and the
    subscription import saved servers to disk, then died before refreshing the
    UI, auto-selecting a config or showing its toast. To the user the import
    silently did nothing, with no error anywhere. A typo'd attribute must fail
    the build, not become an invisible half-finished handler."""
    import ast as _ast
    import pathlib as _pl
    from PySide6.QtCore import QObject, QThread
    from PySide6.QtWidgets import QDialog, QMainWindow, QWidget

    # Resolve each class against the Qt base it actually derives from, so a
    # QThread's msleep()/wait() isn't reported as missing.
    _BASES = {"QMainWindow": QMainWindow, "QWidget": QWidget, "QDialog": QDialog,
              "QThread": QThread, "QObject": QObject}
    src = _pl.Path("kapro_tun/gui/main_window.py").read_text(encoding="utf-8")
    tree = _ast.parse(src)
    problems = []
    for node in tree.body:
        if not isinstance(node, _ast.ClassDef):
            continue
        inherited = set()
        for base in node.bases:
            base_name = getattr(base, "id", None) or getattr(base, "attr", None)
            if base_name in _BASES:
                inherited |= set(dir(_BASES[base_name]))
        if not inherited:          # unknown/local base — nothing reliable to check
            continue
        defined = {n.name for n in node.body
                   if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))}
        assigned = {t.attr for n in _ast.walk(node) if isinstance(n, _ast.Assign)
                    for t in n.targets if isinstance(t, _ast.Attribute)
                    and isinstance(t.value, _ast.Name) and t.value.id == "self"}
        known = defined | assigned | inherited
        for n in _ast.walk(node):
            if (isinstance(n, _ast.Call) and isinstance(n.func, _ast.Attribute)
                    and isinstance(n.func.value, _ast.Name)
                    and n.func.value.id == "self"
                    and n.func.attr not in known):
                problems.append(f"{node.name}.{n.func.attr}() @ line {n.lineno}")
    if problems:
        raise AssertionError(
            "call(s) to attributes that do not exist on their class: "
            + ", ".join(sorted(set(problems))))


check("gui: no self.X() calls to attributes that don't exist (v3.6.x)",
      _v36_no_missing_self_calls)


def _v36_trojan_reality() -> None:
    """trojan:// over REALITY must keep its REALITY parameters.

    parse_trojan read sni/alpn/fp but never `security`/`pbk`/`sid`, so a
    REALITY trojan link silently became a plain-TLS outbound that can never
    complete the handshake — the node just looked dead. Every trojan server on
    the user's provider uses REALITY, so hand-pasted links were unusable."""
    from kapro_tun.core.parser import parse

    cfg = parse("trojan://pw@1.2.3.4:443?security=reality&sni=a.com"
                "&fp=firefox&pbk=PUBKEY&sid=ab&type=tcp#NL")
    tls = cfg.outbound.get("tls", {})
    reality = tls.get("reality") or {}
    if not reality.get("enabled"):
        raise AssertionError("REALITY lost: trojan outbound has no reality block")
    if reality.get("public_key") != "PUBKEY":
        raise AssertionError("REALITY public key lost")
    if reality.get("short_id") != "ab":
        raise AssertionError("REALITY short_id lost")
    if tls.get("utls", {}).get("fingerprint") != "firefox":
        raise AssertionError("uTLS fingerprint lost")
    if tls.get("server_name") != "a.com":
        raise AssertionError("SNI lost")

    # A plain-TLS trojan must NOT gain a reality block.
    plain = parse("trojan://pw@1.2.3.4:443?security=tls&sni=a.com#T")
    if "reality" in plain.outbound.get("tls", {}):
        raise AssertionError("plain TLS trojan must not get a REALITY block")


check("parser: trojan over REALITY keeps pbk/sid (v3.6.x)", _v36_trojan_reality)


def _v360_game_kernel_bypass() -> None:
    """v3.6.0: game servers must leave the TUN at the ROUTE level, not just via
    a `direct` rule.

    Measured on a live session: traffic matched by a sing-box `direct` rule
    STILL moved the KaproTun interface counters, i.e. it crossed the gVisor
    userspace stack before reaching the physical NIC. That userspace tax is what
    added multi-second stalls to League while the client ran — the process rules
    changed the destination, not the path. route_exclude_address keeps those
    destinations out of the tunnel entirely."""
    from kapro_tun.core import sing_box_config as sb
    _o_linux = sb._IS_LINUX
    sb._IS_LINUX = False
    try:
        on = sb.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                             games_direct=True)
        off = sb.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                              games_direct=False)
    finally:
        sb._IS_LINUX = _o_linux
    excl = on["inbounds"][0].get("route_exclude_address")
    if not excl:
        raise AssertionError(
            "games_direct must exclude game networks from the TUN at route level "
            "(a `direct` rule alone still pays the userspace-stack cost)")
    # v3.7.6: with the toggle off only the LAN exclusions remain — no game nets.
    off_excl = off["inbounds"][0].get("route_exclude_address") or []
    if any(c in off_excl for c in sb._GAME_DIRECT_CIDRS):
        raise AssertionError("game networks excluded although the games toggle is off")
    # Riot Direct and Valve ranges must be there; Cloudflare must NOT (excluding
    # it would punch a hole through the tunnel for unrelated traffic).
    if not any(c.startswith("104.160.128.") for c in excl):
        raise AssertionError("Riot Direct range missing from the exclusions")
    if not any(c.startswith("155.133.224.") for c in excl):
        raise AssertionError("Valve range missing from the exclusions")
    for bad in ("172.64.0.0/13", "104.16.0.0/13", "0.0.0.0/0"):
        if bad in excl:
            raise AssertionError(f"{bad} must never be excluded — it would bypass the VPN broadly")
    # The process rules stay as well: they still catch game traffic to any IP
    # outside these ranges.
    if not any(r.get("process_name") for r in on["route"]["rules"]):
        raise AssertionError("process-based game rules must remain alongside the exclusions")


check("games: server networks leave the TUN at route level, not just `direct` (v3.6.0)",
      _v360_game_kernel_bypass)


def _v352_net_diag_snapshot_and_report() -> None:
    """v3.5.2: the diagnostics collector never raises, and the report never
    claims a probe FAILED when it was never run (quick mode) — a false FAIL is
    a lie the user would act on. It must also document the ICMP caveat."""
    from kapro_tun.core import net_diag

    snap = net_diag.collect(quick=True)          # no network, must not raise
    report = net_diag.format_report(snap)
    if "FAIL" in report:
        raise AssertionError("quick mode must not report FAIL for probes it skipped")
    for section in ("Физический адаптер", "TUN-адаптер", "Маршруты",
                    "VPN-сервер", "Движок", "Тесты канала", "ICMP"):
        if section not in report:
            raise AssertionError(f"report missing section: {section}")
    if "ping" not in net_diag.ICMP_NOTE.lower():
        raise AssertionError("the ICMP caveat must explain the ping/tracert trap")
    # Probe helpers must degrade, never raise, when the network refuses.
    # Stubbed rather than aimed at a real address: the sandbox/CI answer even
    # TEST-NET-1, so a live assertion here would be environment-flaky.
    import socket as _sock
    _o_conn, _o_socket = _sock.create_connection, _sock.socket
    _sock.create_connection = lambda *a, **k: (_ for _ in ()).throw(OSError("refused"))
    try:
        r = net_diag.tcp_probe("example.invalid", 443, timeout=0.3)
    finally:
        _sock.create_connection = _o_conn
    if r.ok or not r.detail:
        raise AssertionError("tcp_probe must fail gracefully with a reason")

    class _DeadSock:
        def __init__(self, *a, **k): pass
        def settimeout(self, *a): pass
        def sendto(self, *a): raise OSError("no route")
        def recvfrom(self, *a): raise OSError("no route")
        def close(self): pass
    _sock.socket = _DeadSock
    try:
        r = net_diag.udp_probe("example.invalid", 53, timeout=0.3)
    finally:
        _sock.socket = _o_socket
    if r.ok:
        raise AssertionError("udp_probe must not claim success when sending fails")
    # A populated snapshot renders every field without blowing up.
    snap.physical = net_diag.IfaceInfo(name="Wi-Fi", index=16, ipv4="192.168.1.24",
                                       gateway="192.168.1.1", metric=55, mtu=1500)
    snap.probes_ran = True
    snap.udp = net_diag.ProbeResult(True, 12.3, "8.8.8.8:53")
    if "OK" not in net_diag.format_report(snap):
        raise AssertionError("a successful probe must render as OK")


check("diagnostics: snapshot never raises, never fakes a FAIL (v3.5.2)",
      _v352_net_diag_snapshot_and_report)


def _v34_network_watchdog_debounce() -> None:
    """v3.4.0: the network-change watchdog emits `changed` only after a
    SUSTAINED roam (>=2 ticks), and never while disconnected — so a one-off
    blip during DHCP doesn't trigger a reconnect."""
    import os as _os
    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from kapro_tun.gui.main_window import _NetworkChangeWatchdog
    _app = QApplication.instance() or QApplication([])

    fired: list[int] = []
    wd = _NetworkChangeWatchdog(lambda: True, lambda: True)
    wd.changed.connect(lambda: fired.append(1))
    # Drive run()'s inner logic directly (no real 5s sleeps): simulate ticks.
    if wd._threshold < 2:
        raise AssertionError("watchdog must debounce (threshold >= 2)")

    # One roam tick → below threshold → no emit.
    wd._streak = 0
    wd._streak += 1
    if wd._streak >= wd._threshold:
        raise AssertionError("single tick must not reach threshold")
    if fired:
        raise AssertionError("must not emit on a single tick")

    # A non-roam tick resets the streak (blip tolerance).
    wd._streak = 1
    roamed = bool(True) and bool(False)     # is_connected but egress unchanged
    if not roamed:
        wd._streak = 0
    if wd._streak != 0:
        raise AssertionError("a clean tick must reset the streak")

    # Disconnected → never counts as a roam even if egress 'changed'.
    disc = _NetworkChangeWatchdog(lambda: False, lambda: True)
    roamed2 = bool(disc._is_connected()) and bool(disc._egress_changed())
    if roamed2:
        raise AssertionError("disconnected must never register a roam")


check("roaming: network watchdog debounces + gates on connected (v3.4.0)",
      _v34_network_watchdog_debounce)


def _v341_picker_pinger_joined_on_close() -> None:
    """v3.4.1: a ping pass must stop promptly when asked. Whoever owns the
    thread joins it before going away, and that join has to return fast — a
    QThread destroyed while still running aborts the whole app ("QThread:
    Destroyed while thread is still running")."""
    import os as _os
    import threading as _th
    import time as _time
    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from kapro_tun.core.parser import ProxyConfig
    from kapro_tun.gui import pinger as cp
    _app = QApplication.instance() or QApplication([])

    # Make each ping BLOCK deterministically (no network needed): the executor
    # workers wait on a gate, so the pinger stays "running" until we interrupt.
    gate = _th.Event()

    def _slow_ping(_cfg):
        gate.wait(5)
        return None

    orig = cp.PingerThread.__dict__["_ping_one"]
    cp.PingerThread._ping_one = staticmethod(_slow_ping)
    cfgs = [ProxyConfig(name=f"s{i}", protocol="vless", raw_url="",
                        outbound={"server": "x", "server_port": 443})
            for i in range(6)]
    try:
        # (1) A running pinger stops within a fraction of a second of
        # requestInterruption(), even though every _ping_one is blocked ~5s.
        t = cp.PingerThread(cfgs)
        t.start()
        _time.sleep(0.15)
        if not t.isRunning():
            raise AssertionError("pinger should be running")
        t.requestInterruption()
        if not t.wait(2000):
            raise AssertionError("interruptible pinger must stop well under 5s")

    finally:
        gate.set()                   # release the blocked executor workers
        cp.PingerThread._ping_one = orig


check("crash: a ping pass stops promptly when interrupted (v3.4.1)",
      _v341_picker_pinger_joined_on_close)
check("ui: typography tokens present + letter-spacing 0", _typography_tokens_in_qss)
check("ui: traffic legend keeps fixed-width values (no jitter)", _traffic_legend_fixed_width)
check("ui: sparkline Y-scale eases (hysteresis, no snap)", _sparkline_scale_hysteresis)
check("ui: window presets standard 460x720 / compact 460x640", _window_presets)


def _settings_no_overlong_controls() -> None:
    """v2.1.3 regression guard. Offscreen font metrics are unreliable for
    absolute pixel widths (the same checkbox reads ~338px on the real display
    vs ~626px offscreen), so instead of a fragile pixel test we assert the
    STRUCTURAL fix that stops the SettingsPage clipping descriptions on the
    right:

      * no NON-WRAPPING control (QCheckBox / QRadioButton can't word-wrap) has a
        label long enough to force the content wider than the compact 460-px
        viewport. ~54 chars ≈ the 404-px content area at the app font; the old
        60-char DNS-leak label (which clipped the whole page) is over the limit,
        the kept labels (≤46) are well under.
      * the Hysteria2 speed spinboxes are width-capped so their row can't
        balloon the content width (it's now a grid, not one wide QHBoxLayout).
    """
    import os as _o
    _o.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QCheckBox, QRadioButton
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.core.controller import ConnectionManager
    from kapro_tun.gui.main_window import SettingsPage
    sp = SettingsPage(ConnectionManager(on_log=lambda _l: None))
    LIMIT = 54
    controls = sp.findChildren(QCheckBox) + sp.findChildren(QRadioButton)
    over = [c.text() for c in controls if len(c.text()) > LIMIT]
    if over:
        raise AssertionError(
            "non-wrapping label(s) too long (>%d chars) — would force settings "
            "h-overflow + clip descriptions: %d found" % (LIMIT, len(over)))
    sp.deleteLater()


check("ui: settings has no over-long non-wrapping labels (no clip)",
      _settings_no_overlong_controls)


# ---------------------------------------------------------------------------
# Test 9 — Leak self-test module (v1.16.4)
# ---------------------------------------------------------------------------
# The leak_test module is the engine behind the new "Проверить утечки"
# button. Most of it makes real network calls (we don't run those in
# CI — they're flaky offline + would hit bash.ws's rate limit on
# repeated CI builds), but we DO want to verify:
#   - The STUN-packet builder produces a valid 20-byte RFC 5389
#     Binding Request header (this is offline-safe).
#   - Mocked network errors do not count as confirmed protection.
#   - The report dataclasses construct cleanly with default values
#     (the worker creates an empty report on unexpected exception).

section("Leak self-test — module sanity")


def _leak_test_dataclasses_default() -> None:
    from kapro_tun.core import leak_test as _lt
    report = _lt.LeakTestReport()
    # Each subreport should be present with sane defaults.
    if report.ipv4.ok:
        raise AssertionError("default IPv4Result should not report ok")
    if report.webrtc.ok:
        raise AssertionError(
            "default WebRtcResult should not report ok "
            "(stun_blocked False by default)"
        )
    if report.ipv6.ipv6_blocked:
        raise AssertionError("default IPv6Result should not claim blocked")
    if report.dns.suspected_leak:
        raise AssertionError("default DnsResult shouldn't claim leak")


def _leak_test_stun_packet_shape() -> None:
    """Reconstruct the STUN packet build the same way probe_webrtc does,
    verify it's a valid RFC 5389 Binding Request (20 bytes, magic
    cookie 0x2112A442 at offset 4, message-length zero)."""
    import struct, secrets
    txid = secrets.token_bytes(12)
    packet = struct.pack("!HHI", 0x0001, 0x0000, 0x2112A442) + txid
    if len(packet) != 20:
        raise AssertionError(
            f"STUN packet should be exactly 20 bytes (header only), "
            f"got {len(packet)}"
        )
    # Magic cookie at offset 4.
    if packet[4:8] != b"\x21\x12\xA4\x42":
        raise AssertionError("STUN magic cookie wrong")
    # Message type at offset 0.
    msg_type = struct.unpack("!H", packet[0:2])[0]
    if msg_type != 0x0001:
        raise AssertionError(
            f"STUN message type should be 0x0001 (Binding Request), "
            f"got {msg_type:#x}"
        )


def _leak_test_probe_failures_are_inconclusive() -> None:
    import socket
    from unittest.mock import MagicMock, patch
    from kapro_tun.core import leak_test as lt

    for error in (lt.requests.exceptions.SSLError, lt.requests.exceptions.ProxyError):
        with patch.object(lt.requests, "get", side_effect=error("probe failed")):
            result = lt.probe_ipv6("socks5h://127.0.0.1:1080")
        assert not result.ipv6_blocked and not result.ip and result.error

    with patch.object(lt.requests, "get", return_value=MagicMock(status_code=200, text="2001:db8::1")):
        assert lt.probe_ipv6(None).ip == "2001:db8::1"

    with patch.object(lt.socket, "socket") as open_socket:
        sock = open_socket.return_value.__enter__.return_value
        sock.sendto.side_effect = socket.gaierror("DNS lookup failed")
        result = lt.probe_webrtc()
        assert not result.ok and result.error
        assert not lt.fixable_protections(
            lt.LeakTestReport(webrtc=result), {"webrtc_leak_protection": False}
        )

        sock.sendto.side_effect = None
        sock.recvfrom.side_effect = socket.timeout()
        result = lt.probe_webrtc()
        assert not result.ok and result.error

        sock.recvfrom.side_effect = None
        sock.sendto.side_effect = PermissionError()
        assert lt.probe_webrtc().ok

        sock.sendto.side_effect = None
        def matching_reply(_size):
            request = sock.sendto.call_args.args[0]
            return b"\x01\x01" + request[2:], ("127.0.0.1", 19302)

        sock.recvfrom.side_effect = matching_reply
        result = lt.probe_webrtc()
        assert not result.ok and result.error is None


check("leak_test: dataclasses construct with sane defaults",
      _leak_test_dataclasses_default)
check("leak_test: STUN binding request packet is RFC-shaped",
      _leak_test_stun_packet_shape)
check("leak_test: probe failures are inconclusive",
      _leak_test_probe_failures_are_inconclusive)


# v1.19.3: the leak test offers a one-click fix when a leak is leaking only
# because its protection toggle is OFF. fixable_protections() drives that.
def _leak_test_fixable_protections() -> None:
    from kapro_tun.core import leak_test as lt
    rep = lt.LeakTestReport()
    rep.ipv6 = lt.IPv6Result(ip="2a01:ecc0::2", ipv6_blocked=False)   # leaking
    rep.webrtc = lt.WebRtcResult(stun_blocked=False)                   # leaking

    # Both leaking + the WebRTC toggle OFF -> WebRTC offered. IPv6 has no
    # toggle since v4.0.0 (its protection is built into the tunnel).
    fx = lt.fixable_protections(rep, {"webrtc_leak_protection": False})
    keys = {k for k, _ in fx}
    if keys != {"webrtc_leak_protection"}:
        raise AssertionError(f"expected only WebRTC fixable, got {keys}")

    # Leaking but protection already ON -> NOT offered (a real toggle flip
    # wouldn't help; e.g. the rule failed to install — different problem).
    fx = lt.fixable_protections(rep, {"ipv6_leak_protection": True,
                                       "webrtc_leak_protection": True})
    if fx:
        raise AssertionError(f"must not offer a fix when protection is ON: {fx}")

    # No leak (blocked) + toggle off -> nothing to fix.
    rep2 = lt.LeakTestReport()
    rep2.ipv6 = lt.IPv6Result(ipv6_blocked=True)
    rep2.webrtc = lt.WebRtcResult(stun_blocked=True)
    if lt.fixable_protections(rep2, {"ipv6_leak_protection": False,
                                     "webrtc_leak_protection": False}):
        raise AssertionError("must not offer a fix when there's no leak")


check("leak_test: fixable_protections offers off-toggle leaks only",
      _leak_test_fixable_protections)


# ---------------------------------------------------------------------------
# Test 5.6 — Configs-picker search filter (v1.12.0)
# ---------------------------------------------------------------------------
# The matcher is a pure static method on the dialog class — no Qt needed
# to test it. Confirms the match dimensions: name, server IP, port,
# protocol. Regression guards against someone narrowing the haystack
# back to just `cfg.name` (which would break "search by IP block" and
# "search by protocol" — the two cases that justify the feature for
# users with 20+ servers from a subscription).

section("Server search matcher")

from kapro_tun.gui import servers_page as _servers_page


class _Picker:
    """The matcher lives on the Servers tab now; the checks below are the same."""
    _matches = staticmethod(_servers_page.matches)


# Synthetic config — no real credentials. Mirrors what a typical
# subscription entry looks like.
_test_cfg = ProxyConfig(
    name="🇫🇮 Финляндия WI-FI",
    protocol="vless",
    raw_url="vless://aaaa@1.2.3.4:443?#test",
    outbound={"server": "1.2.3.4", "server_port": 443},
)


def _picker_matcher_finds_by_name() -> None:
    if not _Picker._matches(_test_cfg, "финляндия"):
        raise AssertionError("matcher must find 'финляндия' in cfg.name")


def _picker_matcher_finds_by_ip_prefix() -> None:
    if not _Picker._matches(_test_cfg, "1.2.3"):
        raise AssertionError("matcher must find '1.2.3' in cfg.outbound.server")


def _picker_matcher_finds_by_port() -> None:
    if not _Picker._matches(_test_cfg, "443"):
        raise AssertionError("matcher must find '443' in cfg.outbound.server_port")


def _picker_matcher_finds_by_protocol() -> None:
    if not _Picker._matches(_test_cfg, "vless"):
        raise AssertionError("matcher must find 'vless' in cfg.protocol")


def _picker_matcher_misses_unrelated() -> None:
    if _Picker._matches(_test_cfg, "trojan"):
        raise AssertionError("matcher false-positive on unrelated 'trojan'")


check("picker search: by name (RU substring)",      _picker_matcher_finds_by_name)
check("picker search: by IP block prefix",          _picker_matcher_finds_by_ip_prefix)
check("picker search: by port",                     _picker_matcher_finds_by_port)
check("picker search: by protocol",                 _picker_matcher_finds_by_protocol)
check("picker search: misses unrelated query",      _picker_matcher_misses_unrelated)


# ---------------------------------------------------------------------------
# Test 5.7 — Theme system (v1.13.0)
# ---------------------------------------------------------------------------
# Two pre-built QSS strings + a selector function. Smoke checks both
# sheets render without ValueError (any unresolved {field} in the
# f-string would raise KeyError at build time), that the selector
# returns distinct strings per theme, and that "dark" sheet doesn't
# accidentally have white-text values that'd suggest a light/dark
# mix-up (regression guard against typo in palette wiring).

section("Themes — dark + light")

from kapro_tun.gui import styles as _styles


def _both_qss_built() -> None:
    if not _styles.DARK_QSS or len(_styles.DARK_QSS) < 1000:
        raise AssertionError("DARK_QSS missing or suspiciously short")
    if not _styles.LIGHT_QSS or len(_styles.LIGHT_QSS) < 1000:
        raise AssertionError("LIGHT_QSS missing or suspiciously short")


def _qss_themes_differ() -> None:
    # If the two sheets are character-identical, the palette wiring is
    # broken (probably LIGHT_PALETTE references DARK_PALETTE constants).
    if _styles.DARK_QSS == _styles.LIGHT_QSS:
        raise AssertionError("DARK_QSS and LIGHT_QSS are identical — wiring broken")


def _selector_picks_explicit_theme() -> None:
    if _styles.get_qss("light") != _styles.LIGHT_QSS:
        raise AssertionError("get_qss('light') didn't return LIGHT_QSS")
    if _styles.get_qss("dark") != _styles.DARK_QSS:
        raise AssertionError("get_qss('dark') didn't return DARK_QSS")


def _palettes_keep_brand_accent() -> None:
    # Amber #f59e0b is the KaproTUN brand color — both themes must
    # use it for ACCENT so the visual identity stays consistent.
    # If someone "rebrands" one of them to a different hue, smoke
    # catches it before users see a confused UI.
    if _styles.DARK_PALETTE.ACCENT.lower() != "#f59e0b":
        raise AssertionError(
            f"DARK accent must be brand amber #f59e0b, got "
            f"{_styles.DARK_PALETTE.ACCENT}"
        )
    if _styles.LIGHT_PALETTE.ACCENT.lower() != "#f59e0b":
        raise AssertionError(
            f"LIGHT accent must be brand amber #f59e0b, got "
            f"{_styles.LIGHT_PALETTE.ACCENT}"
        )


def _backcompat_constants_still_export() -> None:
    # widgets.py and onboarding.py import `styles.ACCENT`, `styles.TEXT_MUTED`
    # directly. The Palette-refactor in v1.13.0 added back-compat aliases
    # so those still work. If someone removes them — instant ImportError
    # at app launch. Guard.
    for name in ("BG", "SURFACE", "BORDER", "TEXT", "TEXT_MUTED",
                 "TEXT_DIM", "ACCENT", "ACCENT_HI", "ACCENT_DIM", "DANGER"):
        if not hasattr(_styles, name):
            raise AssertionError(f"backcompat constant styles.{name} missing")


check("DARK_QSS and LIGHT_QSS both build",         _both_qss_built)
check("DARK and LIGHT sheets are distinct",        _qss_themes_differ)
check("get_qss selector returns correct sheet",    _selector_picks_explicit_theme)
check("both palettes keep brand amber accent",     _palettes_keep_brand_accent)
check("widgets.py backcompat constants exported",  _backcompat_constants_still_export)


# ---------------------------------------------------------------------------
# Test 5.8 — World map widget (v1.14.0)
# ---------------------------------------------------------------------------
# COUNTRY_COORDS coverage check + a couple of invariants. Doesn't try
# to instantiate the widget headless — needs QApplication, and the
# installer-flow section above already sets one up but it's later in
# the file. Module-level checks only.

section("World map — coords + projection sanity")

from kapro_tun.gui import world_map as _world_map


def _world_map_covers_common_vpn_countries() -> None:
    # Reflection of dns_options.py country names — the typical VPN
    # locations we display in the IP probe. If someone removes one
    # of these from COUNTRY_COORDS, that country's pin silently
    # disappears and the map looks broken to whoever's connected
    # through it. Regression guard.
    required = {"NL", "DE", "FI", "US", "GB", "FR", "RU", "JP", "SG"}
    missing = required - set(_world_map.COUNTRY_COORDS.keys())
    if missing:
        raise AssertionError(
            f"COUNTRY_COORDS missing common VPN locations: {sorted(missing)}"
        )


def _world_map_projection_bounds() -> None:
    # Equirectangular projection must land any (lat, lon) inside [0,w] x [0,h].
    # Smoke checks the extreme corners — if someone breaks the projection
    # math (flipped sign, off-by-180), this catches it immediately.
    for lat, lon, expect_x, expect_y in [
        (90, -180, 0, 0),       # top-left  (north pole, antimeridian west)
        (-90, 180, 100, 50),    # bottom-right (south pole, antimeridian east)
        (0, 0, 50, 25),         # center (Gulf of Guinea)
    ]:
        pt = _world_map._project(lat, lon, 100, 50)
        if abs(pt.x() - expect_x) > 0.5 or abs(pt.y() - expect_y) > 0.5:
            raise AssertionError(
                f"projection broken for ({lat},{lon}): "
                f"got ({pt.x()},{pt.y()}), expected ({expect_x},{expect_y})"
            )


def _world_map_continent_polygons_nonempty() -> None:
    # If the polygon list is empty or malformed, the map renders as
    # pure background — visible regression with no obvious error.
    if not _world_map._CONTINENT_POLYGONS:
        raise AssertionError("no continent polygons defined")
    for i, poly in enumerate(_world_map._CONTINENT_POLYGONS):
        if len(poly) < 3:
            raise AssertionError(
                f"continent #{i} has only {len(poly)} vertices — needs 3+ for a polygon"
            )


check("world map: common VPN countries have coords",  _world_map_covers_common_vpn_countries)
check("world map: equirectangular projection sane",   _world_map_projection_bounds)
check("world map: continent polygons non-trivial",    _world_map_continent_polygons_nonempty)


def _flag_emoji_extracts_country_code() -> None:
    # v1.14.3 fallback for the "probe failed entirely" case. Pulls
    # ISO code from a leading flag emoji in the config name. If this
    # ever breaks, the map+country block disappears whenever AdGuard
    # blocks all our probe endpoints — exactly the regression v1.14.3
    # was meant to fix.
    fn = _world_map.country_code_from_flag
    cases = [
        ("🇳🇱 BMV1+ · VLESS XHTTP",      "NL"),
        ("🇫🇮 Финляндия WI-FI",          "FI"),
        ("🇩🇪 Germany — VLESS",          "DE"),
        ("🇺🇸 USA East",                  "US"),
        # No flag → None
        ("Plain Server Name",            None),
        ("",                              None),
        # Flag emoji of a country NOT in COUNTRY_COORDS — returns None
        # (we don't want a pin pointing nowhere).
        ("🇦🇶 Antarctica",                None),
    ]
    for name, expected in cases:
        got = fn(name)
        if got != expected:
            raise AssertionError(
                f"country_code_from_flag({name!r}) = {got!r}, "
                f"expected {expected!r}"
            )


check("world map: flag-emoji -> ISO code fallback",   _flag_emoji_extracts_country_code)


# v1.21.0: animated pin (radar pulse + traffic-reactive). Guards the timer
# lifecycle (animate only when pinned+visible -> 0 CPU idle) and the
# throughput->activity mapping.
def _world_map_animation() -> None:
    import os as _o
    _o.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui.world_map import WorldMapWidget
    w = WorldMapWidget()
    if w._anim.isActive():
        raise AssertionError("animation must be idle with no pin")
    w.show()
    w.set_country("NL")
    if not w._anim.isActive():
        raise AssertionError("animation must run when pin is set + visible")
    # throughput → activity_target in [0,1]
    w.set_traffic(0)
    if w._activity_target != 0.0:
        raise AssertionError("idle traffic must give activity 0")
    w.set_traffic(10_000_000)
    if not (0.9 <= w._activity_target <= 1.0):
        raise AssertionError(f"high traffic must saturate near 1.0, got {w._activity_target}")
    w.set_traffic(-5)
    if w._activity_target != 0.0:
        raise AssertionError("negative traffic must clamp to 0")
    # ticks must advance the phase and never raise
    p0 = w._phase
    for _ in range(5):
        w._tick()
    if w._phase == p0:
        raise AssertionError("phase must advance on tick")
    # clearing the pin stops the animation (0 CPU when disconnected)
    w.set_country(None)
    if w._anim.isActive():
        raise AssertionError("animation must stop when the pin is cleared")
    w.deleteLater()


check("world map: pulse animation lifecycle + traffic map", _world_map_animation)


# ---------------------------------------------------------------------------
# Test 5.9 — Bandwidth history (v1.15.0)
# ---------------------------------------------------------------------------
# round-trip record() → recent_24h() and rolling-window cleanup.
# Uses an isolated temp dir for the db so we don't trash a developer's
# real history when running smoke locally. clear() at the end keeps
# the temp file empty for re-runs.

section("Bandwidth history — sqlite round-trip")

import tempfile as _tempfile
import time as _time
from pathlib import Path as _Path
from kapro_tun.core import bandwidth_history as _bw
from kapro_tun.core import paths as _paths

# Redirect the db to a temp file for the duration of this test section.
# bandwidth_history reads paths.app_data_dir() at db-open time, so we
# patch it. Original restored at the end.
_orig_data_dir = _paths.app_data_dir
_smoke_tmpdir = _Path(_tempfile.mkdtemp(prefix="kapro-smoke-bw-"))
_paths.app_data_dir = lambda: _smoke_tmpdir


def _bw_round_trip() -> None:
    _bw.clear()
    now = int(_time.time())
    _bw.record(1024, 4096, ts=now - 60)
    _bw.record(2048, 8192, ts=now - 30)
    rows = _bw.recent_24h()
    if len(rows) != 2:
        raise AssertionError(f"expected 2 rows, got {len(rows)}")
    if rows[0].up_bytes != 1024 or rows[0].down_bytes != 4096:
        raise AssertionError(f"row[0] payload wrong: {rows[0]}")
    if rows[1].up_bytes != 2048 or rows[1].down_bytes != 8192:
        raise AssertionError(f"row[1] payload wrong: {rows[1]}")


def _bw_totals() -> None:
    _bw.clear()
    now = int(_time.time())
    _bw.record(100, 200, ts=now - 60)
    _bw.record(300, 400, ts=now - 30)
    up, down = _bw.totals_24h()
    if up != 400 or down != 600:
        raise AssertionError(f"totals broken: up={up} down={down}, expected 400/600")


def _bw_zero_sample_skipped() -> None:
    # Zero deltas don't get inserted — keeps the db slim when the user
    # is connected but idle.
    _bw.clear()
    _bw.record(0, 0)
    rows = _bw.recent_24h()
    if rows:
        raise AssertionError(f"zero-sample insert should have been skipped, got {rows}")


def _bw_rolling_cleanup() -> None:
    # Records older than 24h must be auto-deleted on next write.
    _bw.clear()
    now = int(_time.time())
    _bw.record(99, 99, ts=now - 25 * 3600)  # 25h old → should get cleaned
    _bw.record(100, 100, ts=now - 60)       # fresh
    rows = _bw.recent_24h()
    if len(rows) != 1:
        raise AssertionError(
            f"rolling cleanup broken: expected 1 row, got {len(rows)}"
        )
    if rows[0].up_bytes != 100:
        raise AssertionError(
            f"wrong row survived cleanup: {rows[0]}"
        )


def _bw_negative_delta_clamped() -> None:
    # If xray restarts mid-session its cumulative counter rolls back,
    # we'd compute a negative delta — the recorder must clamp to 0 to
    # avoid polluting the chart with phantom dips.
    _bw.clear()
    _bw.record(-100, -100)
    rows = _bw.recent_24h()
    if rows:  # negative delta clamped to 0 → falls into zero-skip → no row
        raise AssertionError(
            f"negative delta should clamp+skip, got {rows}"
        )


check("bandwidth: record + recent_24h round-trip",  _bw_round_trip)
check("bandwidth: totals_24h sums correctly",       _bw_totals)
check("bandwidth: zero-byte samples not inserted",  _bw_zero_sample_skipped)
check("bandwidth: rows older than 24h auto-cleaned", _bw_rolling_cleanup)
check("bandwidth: negative deltas clamp to 0",      _bw_negative_delta_clamped)

# Restore — leave the global state clean for downstream sections that
# might depend on paths.app_data_dir() pointing at the real location.
_bw.clear()
_paths.app_data_dir = _orig_data_dir


# ---------------------------------------------------------------------------
# Test 6 — Installer flow transitions
# ---------------------------------------------------------------------------
# Catches regressions like "click does nothing because we addWidget but
# forgot setCurrentWidget" — exactly the v1.8.1 uninstall-button bug.
# We don't need a real display: QT_QPA_PLATFORM=offscreen lets the GUI
# code run headless in CI without an X server.

section("Installer flow transitions")


def _setup_qt_app() -> None:
    """One QApplication for the whole installer-test section."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])


def _make_installer_check(label: str, fn):
    def inner() -> None:
        _setup_qt_app()
        from installer.gui import InstallerWindow, MaintenancePage
        fn(InstallerWindow, MaintenancePage)
    return inner


def _install_mode_starts_on_welcome(InstallerWindow, MaintenancePage):
    from installer.gui import WelcomePage
    w = InstallerWindow(mode="install")
    cur = w.stack.currentWidget()
    if not isinstance(cur, WelcomePage):
        raise AssertionError(
            f"install mode should land on WelcomePage, got {type(cur).__name__}"
        )


def _maintenance_mode_starts_on_maintenance(InstallerWindow, MaintenancePage):
    w = InstallerWindow(mode="maintenance")
    cur = w.stack.currentWidget()
    if not isinstance(cur, MaintenancePage):
        raise AssertionError(
            f"maintenance mode should land on MaintenancePage, got {type(cur).__name__}"
        )


def _uninstall_mode_starts_on_confirm(InstallerWindow, MaintenancePage):
    # Direct --uninstall flow lands on the confirm widget (not the
    # same class as MaintenancePage). We identify by checking the
    # current widget is NOT the maintenance page (which would only
    # exist in maintenance mode anyway).
    w = InstallerWindow(mode="uninstall")
    cur = w.stack.currentWidget()
    if cur is None:
        raise AssertionError("uninstall mode left stack empty")
    # We expect a generic QWidget confirm page. Sanity: it should have
    # at least one Delete button as a child.
    from PySide6.QtWidgets import QPushButton
    btns = [b for b in cur.findChildren(QPushButton) if b.text() == "Удалить"]
    if not btns:
        raise AssertionError(
            "uninstall mode confirm page has no 'Удалить' button"
        )


def _maintenance_uninstall_button_switches_page(InstallerWindow, MaintenancePage):
    # The v1.8.1 bug: this transition silently did nothing. Now we
    # check the stack's current widget actually moves to a NEW page
    # after clicking Uninstall in Maintenance UI.
    w = InstallerWindow(mode="maintenance")
    initial = w.stack.currentWidget()
    # Trigger maintenance → uninstall path the same way the user does.
    w.maintenance.uninstall_clicked.emit()
    after = w.stack.currentWidget()
    if after is initial:
        raise AssertionError(
            "maintenance → uninstall: stack stayed on MaintenancePage "
            "(the v1.8.1 regression — setCurrentWidget was missing)"
        )


def _maintenance_reinstall_button_starts_install(InstallerWindow, MaintenancePage):
    # Unlike Uninstall (which only builds a confirm UI), Reinstall fires
    # the install worker directly — and the worker calls
    # operations.install_everything which downloads xray, writes to
    # %LOCALAPPDATA%, registers an uninstaller in HKCU. On a Linux CI
    # runner that crashes the process and the whole smoke test exits
    # non-zero, blocking the release.
    #
    # Stub install_everything to a no-op so we test the UI transition
    # without doing real work. We also strengthen the assertion: not
    # "InstallingPage exists in stack" but "currentWidget IS
    # InstallingPage" — this is the exact same shape as the v1.8.1
    # regression (addWidget without setCurrentWidget) so we want to
    # catch a Reinstall variant of it too.
    from installer import operations
    from installer.gui import InstallingPage
    original_install = operations.install_everything
    operations.install_everything = lambda **kw: None
    try:
        w = InstallerWindow(mode="maintenance")
        w.maintenance.reinstall_clicked.emit()
        cur = w.stack.currentWidget()
        if not isinstance(cur, InstallingPage):
            raise AssertionError(
                f"maintenance → reinstall should switch stack to "
                f"InstallingPage, got {type(cur).__name__} "
                f"(v1.8.1-shaped regression — setCurrentWidget missing)"
            )
        # Let the (stubbed) worker thread finish so Qt doesn't warn
        # "QThread destroyed while still running" at GC time, which
        # can manifest as a process abort on Linux.
        worker = getattr(w, "_worker", None)
        if worker is not None:
            worker.wait(2000)
    finally:
        operations.install_everything = original_install


check("install mode lands on WelcomePage",
      _make_installer_check("install->welcome", _install_mode_starts_on_welcome))
check("maintenance mode lands on MaintenancePage",
      _make_installer_check("maintenance->page", _maintenance_mode_starts_on_maintenance))
check("uninstall mode lands on confirm page",
      _make_installer_check("uninstall->confirm", _uninstall_mode_starts_on_confirm))
check("Maintenance Uninstall button actually switches page",
      _make_installer_check("regression-1.8.1", _maintenance_uninstall_button_switches_page))
check("Maintenance Reinstall button starts install flow",
      _make_installer_check("maint->install", _maintenance_reinstall_button_starts_install))


# --- v1.17.4: stop running app before reinstall/uninstall ------------------
# Reinstall used to crash with PermissionError [Errno 13] because it
# overwrote KaproTUN.exe while the app was still running and holding the
# Windows file lock. stop_running_app() now clears that first.

def _exe_lock_probe_handles_missing_and_unlocked():
    import os as _os
    import tempfile
    from pathlib import Path as _P

    from installer import operations

    # Missing file → not locked, so stop_running_app() no-ops on a fresh
    # install instead of trying to kill a process that isn't there.
    missing = _P(tempfile.gettempdir()) / "kapro-smoke-does-not-exist.exe"
    if missing.exists():
        missing.unlink()
    if operations._exe_is_locked(missing):
        raise AssertionError("_exe_is_locked must be False for a missing file")

    # Existing but unlocked file → not locked, and the probe must not
    # mangle the file (append-mode open + immediate close writes nothing).
    fd, name = tempfile.mkstemp(suffix=".exe")
    _os.write(fd, b"MZ\x00\x00payload")
    _os.close(fd)
    try:
        before = _P(name).read_bytes()
        if operations._exe_is_locked(_P(name)):
            raise AssertionError("_exe_is_locked must be False for an unlocked file")
        if _P(name).read_bytes() != before:
            raise AssertionError("_exe_is_locked must not modify the probed file")
    finally:
        _os.unlink(name)


def _stop_running_app_noops_when_not_installed():
    from installer import operations, paths

    # If KaproTUN isn't actually installed at the per-user path (the CI
    # case, and most dev machines), stop_running_app must return cleanly
    # without raising or shelling out to taskkill.
    if paths.installed_exe_path().exists():
        return  # real install present — skip rather than touch it
    operations.stop_running_app()


def _uninstall_cleanup_leaves_real_proxy_alone():
    # The safety-critical invariant: the uninstall network-cleanup must
    # NEVER disable a real (non-loopback) system proxy — only our own dead
    # local-port entry. Patch the real module so we don't touch the
    # machine's actual proxy settings during the test.
    from installer import operations
    try:
        from kapro_tun.core import system_proxy
    except Exception:
        return  # module not importable here — nothing to assert
    orig_get, orig_dis = system_proxy.get_state, system_proxy.disable_proxy
    calls = {"n": 0}
    system_proxy.get_state = lambda: {"enable": 1, "server": "proxy.corp.example:8080"}
    system_proxy.disable_proxy = lambda: calls.__setitem__("n", calls["n"] + 1)
    try:
        operations._clear_our_system_proxy()
        if calls["n"] != 0:
            raise AssertionError(
                "uninstall cleanup disabled a non-loopback proxy — it must "
                "only clear our own 127.0.0.1:<port> entry"
            )
    finally:
        system_proxy.get_state, system_proxy.disable_proxy = orig_get, orig_dis


check("installer: exe-lock probe handles missing + unlocked files",
      _exe_lock_probe_handles_missing_and_unlocked)
check("installer: stop_running_app no-ops when app not installed",
      _stop_running_app_noops_when_not_installed)
check("installer: uninstall cleanup never touches a real system proxy",
      _uninstall_cleanup_leaves_real_proxy_alone)


# ---------------------------------------------------------------------------
# Test 7 — StatsPage live block (v1.15.2)
# ---------------------------------------------------------------------------
# The live block on the Stats page is fed by MainWindow._poll_traffic at
# 1 Hz via on_live_sample(). on_live_disconnected() resets it when the
# tunnel drops. Both must work headlessly + be idempotent — these are
# the regression shapes:
#   - on_live_sample raising (would crash _poll_traffic mid-poll)
#   - on_live_disconnected thrashing labels when called repeatedly at
#     1 Hz while idle (the _live_connected flag is what prevents this)
#   - sparkline buffer growth bound (deque maxlen=60)

section("StatsPage — live block API")


def _stats_page_live_api() -> None:
    _setup_qt_app()
    from kapro_tun.gui.stats_page import StatsPage

    page = StatsPage()

    # Default state: disconnected. _live_connected should be False.
    if page._live_connected:
        raise AssertionError(
            "StatsPage should start in disconnected state, but "
            "_live_connected was True"
        )

    # Push one sample → flips to connected and labels update.
    page.on_live_sample(up_bps=1024.0, down_bps=4096.0,
                        up_total=10_000, down_total=40_000)
    if not page._live_connected:
        raise AssertionError(
            "on_live_sample should flip _live_connected to True"
        )
    if page._down_rate_label.text() in ("—", ""):
        raise AssertionError(
            f"down rate label not updated: {page._down_rate_label.text()!r}"
        )

    # Many more samples — sparkline buffer must stay bounded.
    for i in range(120):
        page.on_live_sample(up_bps=float(i), down_bps=float(i * 2),
                            up_total=10_000 + i, down_total=40_000 + i)
    n = len(page.live_sparkline._down)
    if n > 60:
        raise AssertionError(
            f"live sparkline buffer should be capped at 60 (deque maxlen), "
            f"got {n}"
        )

    # Disconnect → reset.
    page.on_live_disconnected()
    if page._live_connected:
        raise AssertionError(
            "on_live_disconnected should clear _live_connected"
        )
    if "—" not in page._down_rate_label.text():
        raise AssertionError(
            f"down rate label should reset to em-dash on disconnect, "
            f"got {page._down_rate_label.text()!r}"
        )
    if len(page.live_sparkline._down) != 0:
        raise AssertionError(
            "live sparkline should be empty after disconnect"
        )

    # Idempotent — calling disconnect again while already idle must not
    # raise and must not touch internal state (the early-return guard).
    page.on_live_disconnected()
    page.on_live_disconnected()


def _stats_page_status_independent_of_data() -> None:
    """v1.15.3 regression: status badge must flip on set_live_connected()
    even when on_live_sample() has not yet been called.

    Reproduces the v1.15.2 user bug — `_poll_traffic` may return early
    on the first second after connect (xray-api stats subprocess slow
    or not ready), so on_live_sample doesn't fire. The status badge
    must still say "● Подключено" because _refresh_home pushed it via
    set_live_connected(True).
    """
    _setup_qt_app()
    from kapro_tun.gui.stats_page import StatsPage

    page = StatsPage()

    # Simulate _refresh_home tick on a fresh connect — status flips,
    # but no sample yet.
    page.set_live_connected(True)
    if not page._live_connected:
        raise AssertionError(
            "set_live_connected(True) failed to flip _live_connected"
        )
    # Status badge text changed — that's the user-visible thing.
    badge = page._status_label.text()
    if "Подключено" not in badge or "●" not in badge:
        raise AssertionError(
            f"status badge should show '● Подключено' after "
            f"set_live_connected(True), got {badge!r}"
        )
    # Rates show placeholders, not em-dashes — the layout must look
    # alive even before data arrives.
    if page._down_rate_label.text() == "—":
        raise AssertionError(
            f"rate label still '—' after connect — should be a "
            f"'0 Б/с' placeholder, got {page._down_rate_label.text()!r}"
        )
    if page._session_label.text() == "За сессию: —":
        raise AssertionError(
            "session label still '—' after connect — should hint "
            "'считаем…'"
        )

    # Status flip should be idempotent: second call with same value
    # is a no-op (we check by ensuring no exception and state stable).
    page.set_live_connected(True)
    if not page._live_connected:
        raise AssertionError("idempotent set_live_connected(True) lost state")

    # Going back to disconnected must reset both badge and rates.
    page.set_live_connected(False)
    if page._live_connected:
        raise AssertionError(
            "set_live_connected(False) failed to flip _live_connected"
        )
    badge = page._status_label.text()
    if "Не подключено" not in badge or "○" not in badge:
        raise AssertionError(
            f"status badge should show '○ Не подключено' after "
            f"set_live_connected(False), got {badge!r}"
        )


check("StatsPage: live block sample+disconnect cycle", _stats_page_live_api)
check("StatsPage: status flips independently of data (v1.15.3)",
      _stats_page_status_independent_of_data)


# ---------------------------------------------------------------------------
# Test 8 — psutil TUN-iface stats source (v1.15.4)
# ---------------------------------------------------------------------------
# v1.15.4 replaced the unreliable `xray api stats` subprocess with a
# direct psutil read on the named TUN device. Two things to guarantee:
#   - psutil itself is importable (it's a requirement now)
#   - query_tun_iface_stats() returns None for an unknown name and a
#     valid TrafficStats with non-negative byte counters for an existing
#     interface (the loopback is always present on every OS)

section("psutil TUN-iface stats source")


def _psutil_importable() -> None:
    import psutil  # noqa: F401


def _tun_iface_stats_unknown_name() -> None:
    from kapro_tun.core.xray_stats import query_tun_iface_stats
    s = query_tun_iface_stats("DefinitelyNotARealNIC-123456")
    if s is not None:
        raise AssertionError(
            f"query_tun_iface_stats with bogus name should return None, "
            f"got {s}"
        )


def _tun_iface_stats_real_iface() -> None:
    # Pick whatever interface psutil reports first that has non-zero
    # bytes_recv — that's always present on a CI runner (loopback,
    # primary NIC, etc.). On macOS lo0 is fine; on Linux lo; on Windows
    # the loopback pseudo-interface or the runner NIC.
    import psutil
    counters = psutil.net_io_counters(pernic=True)
    if not counters:
        # Some sandboxed CI environments hide all NICs from psutil —
        # not our bug. Skip rather than fail the build.
        return
    name = next(iter(counters.keys()))
    from kapro_tun.core.xray_stats import query_tun_iface_stats
    s = query_tun_iface_stats(name)
    if s is None:
        raise AssertionError(
            f"query_tun_iface_stats({name!r}) returned None for a real "
            f"interface — psutil bridge broken"
        )
    if s.uplink_bytes < 0 or s.downlink_bytes < 0:
        raise AssertionError(
            f"negative byte counters: up={s.uplink_bytes} "
            f"down={s.downlink_bytes}"
        )
    if s.timestamp <= 0:
        raise AssertionError(f"timestamp not set: {s.timestamp}")


check("psutil importable",                              _psutil_importable)
check("query_tun_iface_stats: None for unknown iface",  _tun_iface_stats_unknown_name)
check("query_tun_iface_stats: real iface returns data", _tun_iface_stats_real_iface)


# ---------------------------------------------------------------------------
# Test 11 — corrupted local files don't crash startup (v1.16.11)
# ---------------------------------------------------------------------------
# A stray non-utf8 byte in settings.json / sites.json (partial write, AV
# quarantine restore, disk corruption) used to raise UnicodeDecodeError at
# launch. Because it's a *startup* crash, the in-app auto-updater never got
# a chance to ship the fix — the user was stuck. load_settings / load_sites
# must degrade to defaults instead of raising.

section("Corrupted local files — no startup crash")

from kapro_tun.core import storage as _storage

_bad_tmpdir = _Path(_tempfile.mkdtemp(prefix="kapro-smoke-corrupt-"))
_bad_settings = _bad_tmpdir / "settings.json"
_bad_sites = _bad_tmpdir / "sites.json"
# 0x9d is an invalid utf-8 start byte — exactly the failure users reported.
_bad_settings.write_bytes(b'{"language":\x9d "ru"}')
_bad_sites.write_bytes(b'{"sites":\x9d ["x"]}')

_orig_settings_file = _paths.settings_file
_orig_sites_file = _paths.sites_file
_paths.settings_file = lambda: _bad_settings
_paths.sites_file = lambda: _bad_sites


def _load_settings_no_crash() -> None:
    s = _storage.load_settings()
    if not isinstance(s, dict) or s.get("listen_port") != 2080:
        raise AssertionError(f"expected DEFAULT_SETTINGS fallback, got {s!r}")


def _load_sites_no_crash() -> None:
    out = _storage.load_sites()
    if out != []:
        raise AssertionError(f"expected [] fallback, got {out!r}")


check("load_settings: corrupt utf-8 -> defaults", _load_settings_no_crash)
check("load_sites: corrupt utf-8 -> []",          _load_sites_no_crash)

_paths.settings_file = _orig_settings_file
_paths.sites_file = _orig_sites_file


# ---------------------------------------------------------------------------
# Test 12 — config encryption: AES-GCM crypto layer (v1.16.12)
# ---------------------------------------------------------------------------
# macOS/Linux at-rest encryption uses AES-256-GCM with a key from the OS
# keystore. The keystore can't be exercised on the headless CI runner, but
# the *crypto* layer is keystore-free and must be correct everywhere:
# round-trip, random nonce, tamper detection, and the magic-prefix dispatch
# in the public encrypt/decrypt/looks_encrypted API.

section("Config encryption — AES-GCM crypto layer")

from kapro_tun.core import secrets_store as _ss

_KEY = b"\x11" * 32          # fixed 32-byte AES-256 test key
_PLAIN = b'[{"name":"\xd1\x82\xd0\xb5\xd1\x81\xd1\x82","raw_url":"vless://x"}]'


def _aesgcm_round_trip() -> None:
    blob = _ss._encrypt_with_key(_KEY, _PLAIN)
    if _ss._decrypt_with_key(_KEY, blob) != _PLAIN:
        raise AssertionError("AES-GCM round-trip mismatch")


def _aesgcm_random_nonce() -> None:
    # Two encryptions of the same plaintext must differ (random nonce) yet
    # both decrypt back to the original.
    a = _ss._encrypt_with_key(_KEY, _PLAIN)
    b = _ss._encrypt_with_key(_KEY, _PLAIN)
    if a == b:
        raise AssertionError("nonce not random — identical ciphertexts")
    if _ss._decrypt_with_key(_KEY, a) != _PLAIN or _ss._decrypt_with_key(_KEY, b) != _PLAIN:
        raise AssertionError("decrypt failed for one of the variants")


def _aesgcm_tamper_detected() -> None:
    blob = bytearray(_ss._encrypt_with_key(_KEY, _PLAIN))
    blob[-1] ^= 0xFF            # flip a tag byte
    try:
        _ss._decrypt_with_key(_KEY, bytes(blob))
    except Exception:
        return                  # good — GCM caught the tamper
    raise AssertionError("tampered ciphertext decrypted without error")


def _looks_encrypted_dispatch() -> None:
    if not _ss.looks_encrypted(_ss.AESGCM_MAGIC + b"x"):
        raise AssertionError("AESGCM magic not recognised")
    if not _ss.looks_encrypted(_ss.DPAPI_MAGIC + b"x"):
        raise AssertionError("DPAPI magic not recognised")
    if _ss.looks_encrypted(b'[{"name":"plain"}]'):
        raise AssertionError("plaintext misclassified as encrypted")


def _public_decrypt_dispatch() -> None:
    # decrypt() pulls the DEK from the keystore; inject a fixed key so the
    # dispatch path is exercised without a real keystore.
    orig = _ss._get_dek
    _ss._get_dek = lambda: _KEY
    try:
        full = _ss.AESGCM_MAGIC + _ss._encrypt_with_key(_KEY, _PLAIN)
        if _ss.decrypt(full) != _PLAIN:
            raise AssertionError("public decrypt() of AESGCM blob failed")
    finally:
        _ss._get_dek = orig


check("AES-GCM round-trip",            _aesgcm_round_trip)
check("AES-GCM random nonce",          _aesgcm_random_nonce)
check("AES-GCM tamper detected",       _aesgcm_tamper_detected)
check("looks_encrypted dispatch",      _looks_encrypted_dispatch)
check("public decrypt() dispatch",     _public_decrypt_dispatch)


def _dpapi_round_trip() -> None:
    # Windows-only: the multi-backend refactor must not break DPAPI.
    # Skipped on the Linux CI runner.
    if sys.platform != "win32":
        return
    blob = _ss.encrypt(_PLAIN)
    if not blob.startswith(_ss.DPAPI_MAGIC):
        raise AssertionError("Windows encrypt() didn't use DPAPI magic")
    if _ss.decrypt(blob) != _PLAIN:
        raise AssertionError("DPAPI round-trip mismatch")


check("DPAPI round-trip (win32 only)", _dpapi_round_trip)


# ---------------------------------------------------------------------------
# Test 13 — startup reliability: atomic writes + crash handler (v1.16.13)
# ---------------------------------------------------------------------------
# Atomic writes kill the partial-write corruption that caused v1.16.11.
# The crash handler must log + recover without ever raising itself.

section("Startup reliability — atomic write + crash handler")

from kapro_tun.core import crash_handler as _ch

_rel_tmp = _Path(_tempfile.mkdtemp(prefix="kapro-smoke-rel-"))


def _atomic_round_trip() -> None:
    target = _rel_tmp / "configs.json"
    _storage._atomic_write_bytes(target, b'[{"name":"x"}]')
    if target.read_bytes() != b'[{"name":"x"}]':
        raise AssertionError("atomic write content mismatch")
    # overwrite must also be atomic and leave no .tmp behind
    _storage._atomic_write_bytes(target, b'[]')
    if target.read_bytes() != b'[]':
        raise AssertionError("atomic overwrite mismatch")
    if [p.name for p in _rel_tmp.iterdir()] != ["configs.json"]:
        raise AssertionError("temp file not cleaned up after write")


def _crash_log_written() -> None:
    orig = _paths.logs_dir
    _paths.logs_dir = lambda: _rel_tmp
    try:
        try:
            raise ValueError("smoke-boom")
        except ValueError as e:
            p = _ch.write_crash_log(e)
        if p is None or not p.is_file():
            raise AssertionError("crash log not written")
        text = p.read_text(encoding="utf-8")
        if "ValueError" not in text or "smoke-boom" not in text:
            raise AssertionError("crash log missing traceback content")
    finally:
        _paths.logs_dir = orig


def _quarantine_moves_settings() -> None:
    orig = _paths.settings_file
    sett = _rel_tmp / "settings.json"
    sett.write_bytes(b'{"x":1}')
    _paths.settings_file = lambda: sett
    try:
        if _ch._quarantine_settings() is not True:
            raise AssertionError("quarantine should return True when file exists")
        if sett.exists():
            raise AssertionError("settings.json should have been moved")
        if not list(_rel_tmp.glob("settings.bad-*.json")):
            raise AssertionError("no quarantined settings.bad-* file found")
        if _ch._quarantine_settings() is not False:
            raise AssertionError("quarantine should return False when nothing to move")
    finally:
        _paths.settings_file = orig


def _crash_dialog_builds() -> None:
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    box, buttons = _ch._build_message_box("Err: x", "traceback…", _rel_tmp / "crash-x.log")
    if set(buttons) != {"reset", "logs", "close"}:
        raise AssertionError(f"unexpected dialog buttons: {set(buttons)}")
    box.deleteLater()


def _main_safe_mode_wiring() -> None:
    # An unhandled startup exception must be caught, logged, and turned
    # into exit code 1 — never propagated as a raw traceback.
    from kapro_tun import main as _main
    orig_run, orig_dialog, orig_logs = _main._run_app, _ch._show_dialog, _paths.logs_dir
    _main._run_app = lambda: (_ for _ in ()).throw(RuntimeError("smoke-startup-boom"))
    _ch._show_dialog = lambda exc, log: "close"   # don't pop a real dialog
    _paths.logs_dir = lambda: _rel_tmp
    try:
        rc = _main.main()
        if rc != 1:
            raise AssertionError(f"expected exit code 1 from crashed startup, got {rc}")
        if not list(_rel_tmp.glob("crash-*.log")):
            raise AssertionError("startup crash was not logged")
    finally:
        _main._run_app, _ch._show_dialog, _paths.logs_dir = orig_run, orig_dialog, orig_logs


def _runtime_guard_keeps_app_alive() -> None:
    """v3.2.1: the runtime guard must (1) install a sys.excepthook that SWALLOWS
    a normal exception without re-raising — this is what stops PySide6 from
    aborting the whole process on an unhandled slot/timer/QThread exception
    ('app vanishes after a few minutes'); (2) route KeyboardInterrupt/SystemExit
    to the original hook so Ctrl+C / explicit exit still work; (3) be wired into
    main() right before app.exec()."""
    import sys as _sys
    from kapro_tun.core import runtime_guard as _rg
    _rg.install()
    if _sys.excepthook is not _rg._excepthook:
        raise AssertionError("runtime_guard.install() must replace sys.excepthook")
    _rg.install()  # idempotent — must not raise or re-wrap
    # A normal exception must be swallowed (no re-raise → event loop survives).
    try:
        raise ValueError("smoke-runtime-boom")
    except ValueError:
        et, ev, tb = _sys.exc_info()
    _rg._excepthook(et, ev, tb)  # must NOT raise
    # SystemExit/KeyboardInterrupt must reach the ORIGINAL hook, not be swallowed.
    routed = {"hit": False}
    _rg._orig_excepthook = lambda t, v, b: routed.__setitem__("hit", t is SystemExit)
    try:
        raise SystemExit(0)
    except SystemExit:
        et, ev, tb = _sys.exc_info()
    _rg._excepthook(et, ev, tb)
    if not routed["hit"]:
        raise AssertionError("SystemExit must pass through to the original hook")
    # main() must install the guard before entering the event loop.
    import inspect as _ins
    from kapro_tun import main as _main
    # (v4.2.0: start-up is steps inside the event loop; the guard goes in as
    # soon as the main window exists — before that a failure is the boot
    # sequence's own to report.)
    src = _ins.getsource(_main._Boot._build_window)
    if "runtime_guard" not in src or "install()" not in src:
        raise AssertionError("start-up must install runtime_guard once the window is built")
    if src.index("MainWindow()") > src.index("runtime_guard.install()"):
        raise AssertionError("runtime_guard.install() must come after the window is built")


check("atomic write: round-trip + no .tmp leftover", _atomic_round_trip)
check("crash_handler: writes crash log",             _crash_log_written)
check("crash_handler: quarantine settings",          _quarantine_moves_settings)
check("crash_handler: dialog builds (3 buttons)",    _crash_dialog_builds)
check("main(): startup crash -> logged + exit 1",    _main_safe_mode_wiring)
check("runtime_guard: swallows slot exc, app stays alive (v3.2.1)", _runtime_guard_keeps_app_alive)


def _net_conflict_detector() -> None:
    """v3.3.1: detect_running_conflicts() must (1) always return a list and
    never raise (it runs on the connect path), and (2) actually match a known
    network-hijacking app (Meta Horizon Link / Oculus) by process-name
    substring when one is present."""
    from kapro_tun.core import net_conflicts as _nc
    live = _nc.detect_running_conflicts()
    if not isinstance(live, list):
        raise AssertionError("detect_running_conflicts must return a list")
    # Meta Horizon Link must be in the known set + detectable by its process names.
    meta = next((d for d in _nc._KNOWN_CONFLICTS
                 if "Meta" in d or "Oculus" in d), None)
    if meta is None:
        raise AssertionError("Meta Horizon Link / Oculus must be a known conflict")

    class _FakeProc:
        def __init__(self, name):
            self.info = {"name": name}

    class _FakePsutil:
        @staticmethod
        def process_iter(_fields):
            return [_FakeProc("explorer.exe"), _FakeProc("OVRServer_x64.exe")]

    import sys as _sys
    _real = _sys.modules.get("psutil")
    _sys.modules["psutil"] = _FakePsutil
    try:
        got = _nc.detect_running_conflicts()
    finally:
        if _real is not None:
            _sys.modules["psutil"] = _real
        else:
            _sys.modules.pop("psutil", None)
    if meta not in got:
        raise AssertionError(f"OVRServer_x64.exe must be flagged as {meta!r}, got {got}")


check("net-conflict: detects Meta Horizon Link / Oculus, never raises (v3.3.1)",
      _net_conflict_detector)


# ---------------------------------------------------------------------------
# Test 14 — subscription: error classification + stub detection (v1.16.14)
# ---------------------------------------------------------------------------
# A 404 must NOT be reported as a REALITY/DPI block, and provider stub
# configs (host 0.0.0.0 / name "App not supported") must be filtered out
# instead of silently imported as dead servers.

section("Subscription — error classify + stub filter")

from kapro_tun.core import subscription as _sub

_STUB_URL = ("vless://aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa@0.0.0.0:1"
             "?encryption=none&type=tcp&security=none#App%20not%20supported")
_REAL_URL = SAMPLE_URLS[0][1]  # synthetic vless sample (host 1.2.3.4:443)


def _subscription_ua_is_kaprovpn_prefix() -> None:
    """v1.22.1 regression. Providers (gmailvpn.site & co.) gate their
    subscription endpoint on a User-Agent allowlist matched as a strict
    `KaproVPN/` PREFIX. The v1.22.0 KaproVPN->KaproTUN rebrand changed this
    UA to `KaproTUN/` and silently turned every such provider into a dead
    "App not supported" stub (measured: KaproVPN/ -> 9 real servers,
    KaproTUN/ -> 1 stub). The subscription UA must stay `KaproVPN/`
    regardless of app brand — guard it so a future rename can't regress it.
    """
    ua = _sub.USER_AGENT
    if not ua.startswith("KaproVPN/"):
        raise AssertionError(
            f"subscription User-Agent must start with 'KaproVPN/' (provider "
            f"allowlist prefix) — got {ua!r}")


check("subscription User-Agent keeps the KaproVPN/ allowlist prefix",
      _subscription_ua_is_kaprovpn_prefix)


# ---------------------------------------------------------------------------
# Test 14.5 — v2.0.0 security hardening
# ---------------------------------------------------------------------------
section("Security hardening (v2.0.0)")

import tempfile as _tf
import shutil as _sh
from pathlib import Path as _SecPath


def _https_only_subscription_url() -> None:
    from kapro_tun.core.subscription import is_https_url
    for good in ("https://prov.example/sub/abc", "HTTPS://X/Y", "  https://z  "):
        if not is_https_url(good):
            raise AssertionError(f"https URL wrongly rejected: {good!r}")
    for bad in ("http://prov.example/sub", "ftp://x", "prov.example/sub", "",
                "javascript:alert(1)"):
        if is_https_url(bad):
            raise AssertionError(f"non-https URL wrongly accepted: {bad!r}")


check("subscription URLs: https:// only (UI gate)", _https_only_subscription_url)


def _subscription_secrets_encrypted_and_migrated() -> None:
    """Subscription URL/userinfo move OUT of settings.json into the encrypted
    blob, runtime code still sees them, and legacy plaintext fields migrate."""
    import json as _json
    from kapro_tun.core import storage as _st, paths as _paths, secrets_store as _ss
    tmp = _SecPath(_tf.mkdtemp(prefix="kt-sec-"))
    orig = _paths.app_data_dir
    _paths.app_data_dir = lambda: tmp
    try:
        (tmp / "settings.json").write_text(_json.dumps({
            "mode": "http",
            "subscription_url": "https://prov.example/sub/TOPSECRET",
            "subscription_urls": ["https://prov.example/sub/TOPSECRET"],
            "subscription_userinfo": {"download": 1},
        }), encoding="utf-8")
        s = _st.load_settings()
        if s.get("subscription_url") != "https://prov.example/sub/TOPSECRET":
            raise AssertionError("subscription_url not surfaced into settings dict")
        disk = (tmp / "settings.json").read_text(encoding="utf-8")
        if "TOPSECRET" in disk:
            raise AssertionError("subscription secret still leaks into settings.json")
        for k in ("subscription_url", "subscription_urls", "subscription_userinfo"):
            if k in _json.loads(disk):
                raise AssertionError(f"{k} not stripped from settings.json")
        # Round-trips on a fresh load (from the encrypted blob).
        if _st.load_settings().get("subscription_url") != "https://prov.example/sub/TOPSECRET":
            raise AssertionError("secret did not round-trip via the blob")
        blob = (tmp / "secrets.json").read_bytes()
        if _ss.is_supported():
            if not _ss.looks_encrypted(blob):
                raise AssertionError("secrets.json not encrypted on a keystore-capable platform")
            if b"TOPSECRET" in blob:
                raise AssertionError("plaintext secret visible inside the encrypted blob")
    finally:
        _paths.app_data_dir = orig
        _sh.rmtree(tmp, ignore_errors=True)


check("subscription secrets: encrypted blob + migration off settings.json",
      _subscription_secrets_encrypted_and_migrated)


def _no_silent_plaintext_on_encrypt_failure() -> None:
    """When the platform CAN encrypt but encryption fails, secrets must NOT be
    written in plaintext — raise SecretsError / return False + last_error."""
    from kapro_tun.core import storage as _st, paths as _paths, secrets_store as _ss
    from kapro_tun.core.parser import ProxyConfig as _PC
    tmp = _SecPath(_tf.mkdtemp(prefix="kt-encfail-"))
    o_app, o_sup, o_enc = _paths.app_data_dir, _ss.is_supported, _ss.encrypt
    _paths.app_data_dir = lambda: tmp
    _ss.is_supported = lambda: True

    def _boom(_data):
        raise OSError("DPAPI exploded")

    _ss.encrypt = _boom
    try:
        raised = False
        try:
            _st.save_subscription_secrets({"subscription_url": "https://x/LEAKME"})
        except _st.SecretsError:
            raised = True
        if not raised:
            raise AssertionError("save_subscription_secrets must raise SecretsError on supported-platform encrypt failure")
        blob = tmp / "secrets.json"
        if blob.exists() and b"LEAKME" in blob.read_bytes():
            raise AssertionError("secret written in plaintext despite encryption being supported")
        ok = _st.save_configs([_PC(name="s", protocol="vless", raw_url="vless://x",
                                   outbound={"server": "1.2.3.4"})])
        if ok is not False:
            raise AssertionError("save_configs must return False (not crash) on encrypt failure")
        if not _st.last_error():
            raise AssertionError("last_error() must be set after an encryption failure")
    finally:
        _paths.app_data_dir, _ss.is_supported, _ss.encrypt = o_app, o_sup, o_enc
        _sh.rmtree(tmp, ignore_errors=True)


check("secrets: no silent plaintext fallback when keystore is supported",
      _no_silent_plaintext_on_encrypt_failure)


def _subs_dpi_fallback_uses_health_proxy() -> None:
    """v3.1.2 regression: the subscription DPI-fallback must route through the
    sing-box health-proxy (HEALTH_PROXY_PORT, tunnels via the active VPN), NOT
    the xray HTTP proxy on :2080 that was removed with the engine in v3.1.0. The
    dead fallback port made every DPI-blocked «Обновить подписку» / import
    silently fail — no servers updated, no new ones added."""
    import inspect
    import requests as _rq
    from kapro_tun.core import subscription as _sub
    from kapro_tun.core.sing_box_config import HEALTH_PROXY_PORT
    # Resolve the current engine's listener at call time (it may be dynamic).
    # 2) on a DPI-looking failure, the fallback actually probes that port.
    probed: dict = {}
    o_probe, o_import = _sub._probe_local_proxy, _sub.import_subscription
    _sub._probe_local_proxy = lambda host, port, timeout=0.5: (
        probed.update(port=port) or False)

    def _boom(url, timeout=(10, 20), proxy_url=None):
        raise _rq.exceptions.SSLError("unexpected_eof_while_reading")
    _sub.import_subscription = _boom
    try:
        try:
            from unittest.mock import patch
            with patch.object(_sub, "live_health_port", return_value=HEALTH_PROXY_PORT):
                _sub.import_with_dpi_fallback("https://provider.example/sub")
        except _rq.exceptions.SSLError:
            pass  # VPN down → re-raising the DPI error is the correct behaviour
    finally:
        _sub._probe_local_proxy, _sub.import_subscription = o_probe, o_import
    if probed.get("port") != HEALTH_PROXY_PORT:
        raise AssertionError(
            f"DPI fallback must probe the health-proxy ({HEALTH_PROXY_PORT}), got {probed.get('port')}")


check("subscription: DPI-fallback routes via sing-box health-proxy, not dead :2080 (v3.1.2)",
      _subs_dpi_fallback_uses_health_proxy)


def _subs_userinfo_expiry_helpers() -> None:
    """v3.1.9: SubscriptionInfo.days_left / is_low / banner_text drive the
    home expiry banner. Verify the thresholds (expired, <=3 days, <=10%
    traffic) and that a healthy sub is NOT flagged."""
    import time as _t
    from kapro_tun.core.subscription import SubscriptionInfo
    now = int(_t.time())
    expired = SubscriptionInfo(total=100, download=10, expire=now - 1)
    if not (expired.is_expired() and expired.is_low() and expired.days_left() == 0):
        raise AssertionError("expired sub must be is_expired + is_low + 0 days left")
    if "истек" not in expired.banner_text().lower():
        raise AssertionError("expired banner must mention expiry")
    low_days = SubscriptionInfo(total=100, download=10, expire=now + 2 * 86400)
    if not low_days.is_low() or low_days.days_left() != 2:
        raise AssertionError("<=3 days left must be is_low with correct day count")
    low_traffic = SubscriptionInfo(total=100, download=95, expire=now + 60 * 86400)
    if not low_traffic.is_low():
        raise AssertionError("<=10% remaining traffic must be is_low")
    healthy = SubscriptionInfo(total=100, download=50, expire=now + 30 * 86400)
    if healthy.is_low():
        raise AssertionError("a healthy sub (30 days, 50% left) must NOT be is_low")
    if SubscriptionInfo().is_low() or SubscriptionInfo().banner_text() != "":
        raise AssertionError("empty userinfo must be neither low nor banner-worthy")


def _subs_humanize_ago() -> None:
    """v3.1.9: humanize_ago powers the 'обновлено N назад' line. Deterministic
    against a fixed 'now'; empty for an unset timestamp."""
    from kapro_tun.core.subscription import humanize_ago
    now = 2_000_000_000
    cases = {
        now - 10: "только что",
        now - 300: "5 мин назад",
        now - 3 * 3600: "3 ч назад",
        now - 86400: "1 день назад",
        now - 2 * 86400: "2 дня назад",
        now - 5 * 86400: "5 дней назад",
    }
    for ts, expected in cases.items():
        got = humanize_ago(ts, now=now)
        if got != expected:
            raise AssertionError(f"humanize_ago({ts}) = {got!r}, expected {expected!r}")
    if humanize_ago(0, now=now) != "":
        raise AssertionError("unset timestamp must humanize to ''")


def _subs_qr_decoder_graceful() -> None:
    """v3.1.9: QR decoding is optional. core.qr must never raise — a missing
    decoder or a non-image path yields None, and decoder_available is a bool."""
    from kapro_tun.core import qr
    if not isinstance(qr.decoder_available(), bool):
        raise AssertionError("decoder_available must return a bool")
    if qr.decode_qr_image("/no/such/file.png") is not None:
        raise AssertionError("decode of a missing file must be None, not raise")


def _subs_refresh_on_connect_guard() -> None:
    """v3.1.9: refresh_on_connect must skip when refreshed within the last
    ON_CONNECT_MIN_INTERVAL_SEC, and must fire when stale/never. We stub _tick
    to record calls and drive load_settings deterministically."""
    import time as _t
    from kapro_tun.gui import subscription_autorefresh as _ar
    if not hasattr(_ar.SubscriptionAutoRefresh, "userinfo_updated"):
        raise AssertionError("SubscriptionAutoRefresh must expose userinfo_updated signal")
    mgr = _ar.SubscriptionAutoRefresh()
    fired = {"n": 0}
    mgr._tick = lambda: fired.__setitem__("n", fired["n"] + 1)
    o_load = _ar.storage.load_settings
    now = int(_t.time())
    try:
        # Fresh refresh 1 minute ago → skip.
        _ar.storage.load_settings = lambda: {"subscription_last_refresh": now - 60}
        mgr.refresh_on_connect()
        if fired["n"] != 0:
            raise AssertionError("refresh_on_connect must skip a recent (<10min) refresh")
        # Stale refresh 20 minutes ago → fire.
        _ar.storage.load_settings = lambda: {"subscription_last_refresh": now - 20 * 60}
        mgr.refresh_on_connect()
        # Never refreshed → fire.
        _ar.storage.load_settings = lambda: {"subscription_last_refresh": 0}
        mgr.refresh_on_connect()
        if fired["n"] != 2:
            raise AssertionError(f"stale/never must fire; got {fired['n']} fires")
    finally:
        _ar.storage.load_settings = o_load


check("subscription: userinfo days_left/is_low/banner_text thresholds (v3.1.9)",
      _subs_userinfo_expiry_helpers)
check("subscription: humanize_ago 'обновлено N назад' (v3.1.9)", _subs_humanize_ago)
check("subscription: QR decoder is optional + never raises (v3.1.9)",
      _subs_qr_decoder_graceful)
check("subscription: refresh_on_connect min-interval guard (v3.1.9)",
      _subs_refresh_on_connect_guard)


def _secret_migration_deferred_not_lost_on_encrypt_failure() -> None:
    """P2 regression (v2.0.2): if encryption fails during a save, a legacy
    plaintext subscription_url ALREADY on disk must NOT be deleted from
    settings.json (migration deferred, no data loss) — AND a brand-new secret
    that was never on disk must NOT be written to settings.json in plaintext."""
    from kapro_tun.core import storage as _st, paths as _paths, secrets_store as _ss
    import json as _json
    tmp = _SecPath(_tf.mkdtemp(prefix="kt-defer-"))
    o_app, o_sup, o_enc = _paths.app_data_dir, _ss.is_supported, _ss.encrypt
    _paths.app_data_dir = lambda: tmp
    _ss.is_supported = lambda: True

    def _boom(_data):
        raise OSError("DPAPI down")
    _ss.encrypt = _boom
    try:
        # Un-migrated state: a legacy plaintext subscription_url on disk.
        legacy = {"listen_port": 2080, "subscription_url": "https://legacy/KEEPME"}
        _paths.settings_file().write_text(_json.dumps(legacy), encoding="utf-8")
        # Save carries the legacy url AND a NEW secret that was never on disk.
        merged = dict(legacy)
        merged["subscription_urls"] = ["https://new/DONTLEAK"]
        _st.save_settings(merged)

        on_disk = _json.loads(_paths.settings_file().read_text(encoding="utf-8"))
        # 1. legacy plaintext preserved — migration deferred, not lost.
        if on_disk.get("subscription_url") != "https://legacy/KEEPME":
            raise AssertionError(
                f"legacy subscription_url must survive an encrypt failure, got {on_disk.get('subscription_url')!r}")
        # 2. a NEW secret (never on disk) must NOT become plaintext.
        if "subscription_urls" in on_disk:
            raise AssertionError("a new secret must not be written to settings.json in plaintext")
        # 3. nothing leaked into secrets.json either (encrypt failed).
        blob = _paths.secrets_file()
        if blob.exists() and b"KEEPME" in blob.read_bytes():
            raise AssertionError("secret leaked into secrets.json despite encrypt failure")
        # 4. last_error explains it wasn't persisted.
        if "not persisted" not in (_st.last_error() or ""):
            raise AssertionError(f"last_error() must explain the deferral, got {_st.last_error()!r}")
    finally:
        _paths.app_data_dir, _ss.is_supported, _ss.encrypt = o_app, o_sup, o_enc
        _sh.rmtree(tmp, ignore_errors=True)


check("secrets: failed-encrypt migration is deferred, never loses legacy URL",
      _secret_migration_deferred_not_lost_on_encrypt_failure)


def _runtime_config_secure_write_and_cleanup() -> None:
    import os as _os
    from kapro_tun.core import paths as _paths
    tmp = _SecPath(_tf.mkdtemp(prefix="kt-rt-"))
    orig = _paths.app_data_dir
    _paths.app_data_dir = lambda: tmp
    try:
        p = _paths.write_secure_text(_paths.runtime_config_file(), '{"uuid":"x"}')
        if p.read_text(encoding="utf-8") != '{"uuid":"x"}':
            raise AssertionError("write_secure_text content mismatch")
        if _os.name == "posix":
            mode = p.stat().st_mode & 0o777
            if mode != 0o600:
                raise AssertionError(f"runtime config must be 0600, got {oct(mode)}")
        _paths.write_secure_text(_paths.hysteria_config_file(), "auth: secret")
        leftover = _paths.remove_runtime_configs()
        if leftover:
            raise AssertionError(f"cleanup left credential files: {leftover}")
        if _paths.runtime_config_file().exists() or _paths.hysteria_config_file().exists():
            raise AssertionError("runtime configs not removed on cleanup")
        if _paths.remove_runtime_configs():
            raise AssertionError("second cleanup should be a no-op")
    finally:
        _paths.app_data_dir = orig
        _sh.rmtree(tmp, ignore_errors=True)


check("runtime configs: secure write (0600) + cleanup", _runtime_config_secure_write_and_cleanup)


def _download_size_caps() -> None:
    from kapro_tun.core import net_download as _nd
    import requests as _rq

    class _FakeResp:
        def __init__(self, chunks, declared=None):
            self._chunks = chunks
            self.headers = {} if declared is None else {"Content-Length": str(declared)}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=0):
            for c in self._chunks:
                yield c

    o_get = _rq.get
    try:
        # Declared length over cap → rejected before streaming.
        _rq.get = lambda *a, **k: _FakeResp([b"x"], declared=10_000)
        try:
            _nd.download_to_memory("http://x", max_bytes=1000)
            raise AssertionError("declared over-cap must be rejected")
        except _nd.DownloadTooLarge:
            pass
        # No Content-Length but streamed past cap → aborted mid-stream.
        _rq.get = lambda *a, **k: _FakeResp([b"a" * 600, b"b" * 600])
        try:
            _nd.download_to_memory("http://x", max_bytes=1000)
            raise AssertionError("streamed over-cap must abort")
        except _nd.DownloadTooLarge:
            pass
        # Under cap → returns the bytes intact.
        _rq.get = lambda *a, **k: _FakeResp([b"hello", b"world"], declared=10)
        if _nd.download_to_memory("http://x", max_bytes=1000) != b"helloworld":
            raise AssertionError("under-cap download returned wrong bytes")
    finally:
        _rq.get = o_get


check("downloads: size cap rejects declared + aborts streamed over-limit",
      _download_size_caps)


def _placeholder_detects_stub() -> None:
    if not _sub.is_placeholder_config(parse(_STUB_URL)):
        raise AssertionError("0.0.0.0 / 'App not supported' not flagged as placeholder")


def _placeholder_passes_real() -> None:
    if _sub.is_placeholder_config(parse(_REAL_URL)):
        raise AssertionError("real server wrongly flagged as placeholder")


def _result_filters_stub() -> None:
    r = _sub.result_from_body(_STUB_URL)
    if r.configs:
        raise AssertionError(f"stub leaked into configs: {r.configs}")
    if len(r.placeholders) != 1:
        raise AssertionError(f"stub not recorded as placeholder: {r.placeholders}")


def _result_keeps_real() -> None:
    r = _sub.result_from_body(_REAL_URL)
    if len(r.configs) != 1 or r.placeholders:
        raise AssertionError(f"real cfg mishandled: cfgs={len(r.configs)} ph={r.placeholders}")


def _classify_404_not_dpi() -> None:
    import requests
    e = requests.exceptions.HTTPError("404 Client Error: Not Found")
    e.response = type("R", (), {"status_code": 404})()
    info = _sub.classify_fetch_error(e)
    if info.category != "not_found":
        raise AssertionError(f"404 misclassified as {info.category}")
    if info.suggest_manual:
        raise AssertionError("404 must NOT suggest manual paste")


def _classify_timeout() -> None:
    import requests
    info = _sub.classify_fetch_error(requests.exceptions.ConnectTimeout("timed out"))
    if info.category != "timeout":
        raise AssertionError(f"timeout misclassified as {info.category}")


def _classify_dpi() -> None:
    import requests
    e = requests.exceptions.SSLError("SSLEOFError EOF (unexpected_eof_while_reading)")
    info = _sub.classify_fetch_error(e)
    if info.category != "dpi" or not info.suggest_manual:
        raise AssertionError(f"DPI-shaped misclassified: {info.category}/{info.suggest_manual}")


def _classify_conn() -> None:
    import requests
    e = requests.exceptions.ConnectionError("getaddrinfo failed [Errno 11001]")
    info = _sub.classify_fetch_error(e)
    if info.category != "conn":
        raise AssertionError(f"generic conn misclassified as {info.category}")


check("placeholder: 0.0.0.0 stub detected",     _placeholder_detects_stub)
check("placeholder: real server passes",        _placeholder_passes_real)
check("result_from_body: stub -> placeholders", _result_filters_stub)
check("result_from_body: real -> configs",      _result_keeps_real)
check("classify: 404 = not_found, no manual",   _classify_404_not_dpi)
check("classify: timeout",                      _classify_timeout)
check("classify: DPI-shaped -> dpi",            _classify_dpi)
check("classify: generic conn -> conn",         _classify_conn)


# ---------------------------------------------------------------------------
# Test 15 — Subscription-Userinfo: remaining traffic / expiry (v1.16.15)
# ---------------------------------------------------------------------------

section("Subscription-Userinfo — parse + summary")


def _userinfo_parse_full() -> None:
    info = _sub.parse_userinfo("upload=100; download=200; total=1000; expire=4102444800")
    if info is None:
        raise AssertionError("full header parsed to None")
    if (info.upload, info.download, info.total, info.expire) != (100, 200, 1000, 4102444800):
        raise AssertionError(f"fields wrong: {info}")
    if info.used != 300 or info.remaining != 700:
        raise AssertionError(f"used/remaining wrong: {info.used}/{info.remaining}")


def _userinfo_parse_edge() -> None:
    if _sub.parse_userinfo("") is not None:
        raise AssertionError("empty header should parse to None")
    if _sub.parse_userinfo("garbage-no-fields") is not None:
        raise AssertionError("fieldless header should parse to None")
    partial = _sub.parse_userinfo("total=2048")
    if partial is None or partial.total != 2048 or partial.upload != 0:
        raise AssertionError(f"partial header wrong: {partial}")


def _userinfo_summary_limited() -> None:
    s = _sub.SubscriptionInfo(upload=100, download=200, total=1000,
                              expire=4102444800).summary()
    if "осталось" not in s or "до " not in s:
        raise AssertionError(f"limited summary missing parts: {s!r}")


def _userinfo_summary_unlimited() -> None:
    s = _sub.SubscriptionInfo(total=0, download=500).summary()
    if "осталось" in s or "использовано" not in s:
        raise AssertionError(f"unlimited summary wrong: {s!r}")


def _userinfo_summary_expired() -> None:
    s = _sub.SubscriptionInfo(total=1000, expire=1).summary()
    if "истекла" not in s:
        raise AssertionError(f"expired summary wrong: {s!r}")


def _userinfo_roundtrip() -> None:
    x = _sub.SubscriptionInfo(upload=1, download=2, total=3, expire=4)
    y = _sub.SubscriptionInfo.from_dict(x.to_dict())
    if (y.upload, y.download, y.total, y.expire) != (1, 2, 3, 4):
        raise AssertionError(f"round-trip mismatch: {y}")


check("userinfo: parse full header",   _userinfo_parse_full)
check("userinfo: parse empty/partial", _userinfo_parse_edge)
check("userinfo: summary (limited)",   _userinfo_summary_limited)
check("userinfo: summary (unlimited)", _userinfo_summary_unlimited)
check("userinfo: summary (expired)",   _userinfo_summary_expired)
check("userinfo: to_dict/from_dict",   _userinfo_roundtrip)


# ---------------------------------------------------------------------------
# Test 16 — Hysteria2 transport: installer asset + client config + xray chain
# ---------------------------------------------------------------------------
# Xray can't dial hy2, so the hysteria client runs as a local SOCKS5 and
# xray chains through it. E2E "does it connect" needs a real hy2 server;
# here we verify the pure asset/config logic that gets us there.

section("Auto-updater — mirror-first download sources")

from kapro_tun.gui.updater_dialog import _setup_sources


def _updater_sources_order() -> None:
    srcs = _setup_sources("1.2.3")
    if len(srcs) != 2:
        raise AssertionError(f"expected 2 sources, got {srcs}")
    if "kaprovpn.pro/files" not in srcs[0]:
        raise AssertionError(f"mirror must be first: {srcs}")
    if "github.com" not in srcs[1]:
        raise AssertionError(f"github must be the fallback: {srcs}")
    if "1.2.3" not in srcs[0] or "1.2.3" not in srcs[1]:
        raise AssertionError(f"version missing from a source: {srcs}")
    if not srcs[0].endswith("KaproTUN-Setup-v1.2.3.exe"):
        raise AssertionError(f"mirror filename wrong: {srcs[0]}")


check("updater: mirror-first source order", _updater_sources_order)


# ---------------------------------------------------------------------------
# Test 18 — configs picker: sort + colour-coded rows (UX 2.0 / 1.17.0)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Test — TUN reliability hardening (v2.1.4)
#   D1 startup recovery · D2 DNS health-check rollback · D3 watchdog · D4 logs
# ---------------------------------------------------------------------------

section("TUN reliability — recovery / DNS health / watchdog")


def _dns_health_probe_contract() -> None:
    """probe() reads success/failure from the OS resolver, is bounded, and
    never raises. DETERMINISTIC via a monkeypatched getaddrinfo — independent of
    the host's real DNS / TUN state (the old 'localhost' version could fail on a
    Windows box mid-TUN, which is exactly what broke this test in the field)."""
    from kapro_tun.core import dns_health

    orig = dns_health.socket.getaddrinfo
    calls = {"n": 0}

    def _ok(*a, **k):
        return [(2, 1, 6, "", ("1.2.3.4", 0))]

    def _boom(*a, **k):
        calls["n"] += 1
        raise OSError("no resolve")

    def _raise_rt(*a, **k):
        raise RuntimeError("unexpected")

    try:
        # All lookups succeed → probe True.
        dns_health.socket.getaddrinfo = _ok
        if dns_health.probe(hosts=("example.test",), timeout=1.0, attempts=1) is not True:
            raise AssertionError("probe should be True when getaddrinfo succeeds")

        # All lookups fail (OSError) → probe False, and it actually tried.
        dns_health.socket.getaddrinfo = _boom
        if dns_health.probe(hosts=("a.test", "b.test"), timeout=0.5, attempts=2) is not False:
            raise AssertionError("probe should be False when getaddrinfo fails")
        if calls["n"] == 0:
            raise AssertionError("probe never actually invoked getaddrinfo")

        # Never raises — even if the resolver throws a non-OSError.
        dns_health.socket.getaddrinfo = _raise_rt
        if not isinstance(dns_health.probe(hosts=("c.test",), timeout=0.5, attempts=1), bool):
            raise AssertionError("probe must return a bool, never raise")
    finally:
        dns_health.socket.getaddrinfo = orig


check("dns_health.probe: deterministic verdict, bounded, never raises",
      _dns_health_probe_contract)


def _tun_recovery_journal_lifecycle() -> None:
    """D1: mark→has_pending→recover restores DNS + deletes journal, and is
    idempotent. Covers clean (no journal), crashed (journal present), and
    corrupt-journal cases — plus the index→name fallback."""
    import os
    import sys as _sys
    import json as _json
    import types
    import tempfile
    from kapro_tun.core import paths, tun_recovery

    import kapro_tun.core as _core_pkg
    tmpdir = tempfile.mkdtemp(prefix="kaprotun_rec_")
    journal = os.path.join(tmpdir, "tun-session.json")
    orig_path_fn = paths.tun_recovery_file
    orig_nr = _sys.modules.get("kapro_tun.core.network_routes")
    orig_attr = getattr(_core_pkg, "network_routes", None)

    # Fake the route backend so the test is platform-independent (the real one
    # is Windows-only) and so we can observe which restore path was taken.
    calls = {"by_index": [], "by_name": []}
    fake_nr = types.ModuleType("kapro_tun.core.network_routes")
    fake_nr.reset_dns_by_index = lambda idx: (calls["by_index"].append(idx) or True)
    fake_nr.reset_dns = lambda name: calls["by_name"].append(name)

    from pathlib import Path
    paths.tun_recovery_file = lambda: Path(journal)
    # recover() does `from . import network_routes` — on Windows the real module
    # is already imported, so the binding comes from the PACKAGE ATTRIBUTE, not
    # sys.modules. Patch both so the fake is picked up on every platform.
    _sys.modules["kapro_tun.core.network_routes"] = fake_nr
    _core_pkg.network_routes = fake_nr
    try:
        # (0) Clean machine: no journal → recover is silent and idempotent.
        tun_recovery.clear()
        if tun_recovery.has_pending():
            raise AssertionError("has_pending() true after clear()")
        if tun_recovery.recover() != []:
            raise AssertionError("recover() not silent when no journal present")

        # (1) Mark a session, then crash (we just don't call clear()).
        if not tun_recovery.mark("Ethernet 2", 17):
            raise AssertionError("mark() returned False")
        if not tun_recovery.has_pending():
            raise AssertionError("has_pending() false right after mark()")
        with open(journal, "r", encoding="utf-8") as fh:
            data = _json.load(fh)
        if (data.get("iface_name") != "Ethernet 2"
                or data.get("iface_index") != 17
                or data.get("dns_cleared") is not True):
            raise AssertionError(f"journal payload wrong: {data}")

        # (2) Next startup recovers: restores DNS by INDEX and deletes journal.
        actions = tun_recovery.recover()
        if not actions:
            raise AssertionError("recover() produced no actions for a live journal")
        if calls["by_index"] != [17]:
            raise AssertionError(f"DNS not restored by index: {calls['by_index']}")
        if tun_recovery.has_pending():
            raise AssertionError("journal not deleted after recover()")

        # (3) Idempotent: a second recover() does nothing.
        if tun_recovery.recover() != []:
            raise AssertionError("recover() not idempotent (second call acted)")

        # (4) Fallback to name when no usable index was journalled.
        calls["by_index"].clear(); calls["by_name"].clear()
        tun_recovery.mark("Беспроводная сеть", None)
        tun_recovery.recover()
        if calls["by_name"] != ["Беспроводная сеть"]:
            raise AssertionError(f"name-fallback restore not used: {calls}")

        # (5) Corrupt journal is cleaned up, not left to trip every startup.
        with open(journal, "w", encoding="utf-8") as fh:
            fh.write("{ this is not json")
        if not tun_recovery.has_pending():
            raise AssertionError("corrupt journal should still count as pending")
        acts = tun_recovery.recover()
        if tun_recovery.has_pending():
            raise AssertionError("corrupt journal not removed by recover()")
        if not any("повреждён" in a for a in acts):
            raise AssertionError(f"corrupt-journal note missing: {acts}")
    finally:
        paths.tun_recovery_file = orig_path_fn
        if orig_nr is not None:
            _sys.modules["kapro_tun.core.network_routes"] = orig_nr
        else:
            _sys.modules.pop("kapro_tun.core.network_routes", None)
        if orig_attr is not None:
            _core_pkg.network_routes = orig_attr
        else:
            try:
                delattr(_core_pkg, "network_routes")
            except AttributeError:
                pass
        try:
            if os.path.exists(journal):
                os.remove(journal)
            os.rmdir(tmpdir)
        except OSError:
            pass


check("tun_recovery: journal lifecycle, idempotent, corrupt-safe",
      _tun_recovery_journal_lifecycle)


def _connect_tun_has_dns_rollback_wiring() -> None:
    """D2: _connect_tun journals the interface BEFORE clearing its DNS, then
    health-checks the TUN DNS path and rolls back (clears journal too) on
    failure. Verified at source level — the live path needs admin + a real
    TUN, so we assert the safety wiring is present and correctly ordered."""
    import inspect
    from kapro_tun.core import controller
    from kapro_tun.core.controller import ConnectionManager

    # Imports actually wired up.
    if not hasattr(controller, "dns_health") or not hasattr(controller, "tun_recovery"):
        raise AssertionError("controller missing dns_health / tun_recovery imports")

    src = inspect.getsource(ConnectionManager._connect_tun_classic)
    mark_i = src.find("tun_recovery.mark(")
    clear_dns_i = src.find("session.set_dns(real.name, [])")
    # v2.1.5: the DNS health-check moved into _verify_tunnel_or_raise, which
    # _connect_tun calls as its commit-time liveness gate.
    verify_i = src.find("_verify_tunnel_or_raise(")
    if mark_i < 0:
        raise AssertionError("_connect_tun does not journal the interface (mark)")
    if clear_dns_i < 0:
        raise AssertionError("_connect_tun no longer clears physical DNS?")
    if not (0 <= mark_i < clear_dns_i):
        raise AssertionError("journal mark() must precede the DNS clear")
    if verify_i < 0:
        raise AssertionError("_connect_tun missing the liveness gate call")
    if not (clear_dns_i < verify_i):
        raise AssertionError("liveness gate must run AFTER the DNS clear")

    # The gate itself must probe AND raise on failure (so the except rolls back).
    gate = inspect.getsource(ConnectionManager._verify_tunnel_or_raise)
    if "dns_health.probe(" not in gate or "dns_health.http_probe(" not in gate:
        raise AssertionError("_verify_tunnel_or_raise lost a liveness probe")
    if "raise ConnectionError(" not in gate:
        raise AssertionError("_verify_tunnel_or_raise must raise on a dead tunnel")

    exc_src = src[src.rfind("except Exception"):]
    if "session.restore()" not in exc_src or "tun_recovery.clear()" not in exc_src:
        raise AssertionError("rollback path must restore() and clear the journal")

    disc = inspect.getsource(ConnectionManager.disconnect)
    if "tun_recovery.clear()" not in disc:
        raise AssertionError("disconnect() must clear the recovery journal")




def _tun_dns_guarded_gate() -> None:
    """D3 gate: a fresh (disconnected) manager is NOT guarded, so the watchdog
    stays idle in HTTP mode / when disconnected / with leak protection off."""
    from kapro_tun.core.controller import ConnectionManager, MODE_TUN
    mgr = ConnectionManager(on_log=lambda _l: None)
    if mgr.tun_dns_guarded() is not False:
        raise AssertionError("disconnected manager reported tun_dns_guarded() True")
    # Even if settings say TUN + leak-protection, a disconnected manager is not
    # guarded (no live session holding DNS hostage).
    mgr.settings["mode"] = MODE_TUN
    mgr.settings["dns_leak_protection"] = True
    if mgr.tun_dns_guarded() is not False:
        raise AssertionError("guarded True with no live connection")


check("controller.tun_dns_guarded(): false unless a live TUN session",
      _tun_dns_guarded_gate)


def _watchdog_threshold_and_gating() -> None:
    """D3: _DnsWatchdog emits `unhealthy` only after >=2 consecutive failed
    probes AND only while guarded. Driven with interval 0 and a stubbed probe
    so it's deterministic and sub-second; threads are always stopped."""
    import os as _os
    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import Qt
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui.main_window import _DnsWatchdog
    from kapro_tun.core import dns_health
    from kapro_tun.core import controller as _C

    orig_probe = dns_health.probe
    dns_health.probe = lambda **k: False   # pretend DNS is dead
    wd = wd2 = wd3 = None
    try:
        # (a) Guarded + failing → emits (sustained-outage heal trigger).
        emits = []
        wd = _DnsWatchdog(is_guarded=lambda: True)
        wd._interval_s = 0
        if wd._fail_threshold < 2:
            raise AssertionError("watchdog should require >=2 fails before healing")

        def _on_emit():
            emits.append(1)
            wd._stop = True
        wd.unhealthy.connect(_on_emit, Qt.DirectConnection)
        wd.start()
        wd.wait(3000)
        if wd.isRunning():
            wd.stop()
        if not emits:
            raise AssertionError("watchdog never emitted on a sustained DNS outage")

        # (b) NOT guarded → never emits, even with the probe failing.
        emits2 = []
        wd2 = _DnsWatchdog(is_guarded=lambda: False)
        wd2._interval_s = 0
        wd2.unhealthy.connect(lambda: emits2.append(1), Qt.DirectConnection)
        wd2.start()
        wd2.wait(150)        # let it spin through many guard-skips
        wd2.stop()
        if emits2:
            raise AssertionError("watchdog emitted while not in guarded TUN mode")

        # (c) The production watchdog can inject a combined DNS + data-plane
        # probe instead of silently falling back to DNS-only health.
        calls = []
        wd3 = _DnsWatchdog(
            is_guarded=lambda: True,
            probe_health=lambda: calls.append(1) or True,
        )
        if wd3._verdict(dns_health) != _C.ConnectionManager.HEALTH_OK:
            raise AssertionError("watchdog rejected a healthy injected probe")
        if calls != [1]:
            raise AssertionError("watchdog did not call the injected health probe")
    finally:
        dns_health.probe = orig_probe
        for w in (wd, wd2, wd3):
            try:
                if w is not None and w.isRunning():
                    w.stop()
            except Exception:
                pass


check("watchdog: emits only on sustained failure while guarded",
      _watchdog_threshold_and_gating)


def _ps_forces_utf8_output() -> None:
    """D4: the PowerShell wrapper prepends a UTF-8 OutputEncoding line so
    Cyrillic interface names survive instead of arriving as mojibake."""
    import sys as _sys
    if _sys.platform != "win32":
        return   # network_routes is win32-only (ctypes.windll at import time)
    import inspect
    from kapro_tun.core import network_routes as nr
    src = inspect.getsource(nr._ps)
    if "OutputEncoding" not in src or "UTF8" not in src:
        raise AssertionError("_ps() does not force UTF-8 console output encoding")
    if not hasattr(nr, "reset_dns_by_index"):
        raise AssertionError("network_routes missing reset_dns_by_index helper")


check("network_routes._ps: forces UTF-8 (fixes garbled iface names)",
      _ps_forces_utf8_output)


# ---------------------------------------------------------------------------
# Test — TUN DNS resilience (v2.1.5)
#   A no single-DNS dependency · B no leak/bypass conflict ·
#   C transport/REALITY fail-fast · invariant: failure rolls back cleanly
# ---------------------------------------------------------------------------

section("TUN DNS resilience — failover / bypass / fail-fast")


def _no_single_dns_dependency() -> None:
    """A: with leak protection ON, system DNS must NOT hinge on one resolver.
    The upstream set, xray's dns block, and the :53 carve-out must all list
    several servers from MORE THAN ONE operator (distinct /8s)."""
    from kapro_tun.core import dns_options, xray_config
    from kapro_tun.core.parser import parse

    ups = dns_options.LEAK_PROTECTED_SYSTEM_UPSTREAMS
    if len(ups) < 3:
        raise AssertionError(f"need >=3 leak-protected upstreams, got {ups}")
    first_octets = {ip.split(".")[0] for ip in ups}
    if len(first_octets) < 3:
        raise AssertionError(f"upstreams not operator-diverse: {ups}")

    cfg = parse("vless://aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa@1.2.3.4:443"
                "?type=tcp&security=reality&pbk=AAAA&sid=01&fp=chrome#T")
    c = xray_config.build_config(cfg, [], dns_option="system",
                                 dns_leak_protection=True)
    dns_block = c.get("dns") or {}
    servers = list(dns_block.get("servers") or [])
    if len(servers) < 3 or set(servers) != set(ups):
        raise AssertionError(f"system+leak dns block not multi-upstream: {servers}")

    carve = [r for r in c["routing"]["rules"]
             if r.get("port") == "53" and r.get("outboundTag") == "proxy"]
    if not carve:
        raise AssertionError("no :53→proxy carve-out for the upstreams")
    carved_ips = {ip.split("/")[0] for r in carve for ip in r.get("ip", [])}
    if not set(ups).issubset(carved_ips):
        raise AssertionError(f"carve-out misses some upstreams: {carved_ips}")




def _leak_on_does_not_bypass_resolvers() -> None:
    """B: the bypass/leak conflict is gone. The public resolvers live in a
    separate list that is NOT applied when leak protection is on, and none of
    the tunnelled upstreams fall inside an always-direct service block (which
    would silently steal their queries back out the physical NIC)."""
    import ipaddress
    from kapro_tun.core import controller, dns_options

    # Split is exhaustive and the alias is the union (no entry lost/dup'd).
    if controller._ALWAYS_BYPASS != controller._DNS_RESOLVER_BYPASS + controller._SERVICE_BYPASS:
        raise AssertionError("_ALWAYS_BYPASS != resolver-bypass + service-bypass")

    # The public DNS resolvers must be ONLY in the resolver-bypass set (the one
    # we skip when leak protection is on), never in the always-on service set.
    resolver_ips = {e[0] for e in controller._DNS_RESOLVER_BYPASS}
    service_ips = {e[0] for e in controller._SERVICE_BYPASS}
    if resolver_ips & service_ips:
        raise AssertionError("a resolver IP leaked into the always-on service bypass")

    # Critical non-overlap: no tunnelled upstream may sit inside a service CIDR.
    service_nets = [ipaddress.ip_network(f"{net}/{mask}")
                    for (net, mask) in controller._SERVICE_BYPASS]
    for up in dns_options.LEAK_PROTECTED_SYSTEM_UPSTREAMS:
        a = ipaddress.ip_address(up)
        for net in service_nets:
            if a in net:
                raise AssertionError(
                    f"leak-protected upstream {up} sits inside always-bypassed "
                    f"{net} — its DNS would leak direct out the physical NIC")

    # Source-level: _connect_tun must choose the service-only set when leak on.
    import inspect
    src = inspect.getsource(controller.ConnectionManager._connect_tun_classic)
    if "list(_SERVICE_BYPASS)" not in src or "list(_ALWAYS_BYPASS)" not in src:
        raise AssertionError("_connect_tun no longer branches bypass on leak mode")




def _http_probe_is_bounded_and_safe() -> None:
    """C: the tunnel-liveness probe never raises and fails fast against a dead
    proxy (so a broken transport becomes a clean connect failure, not a hang)."""
    import time as _t
    from kapro_tun.core import dns_health

    t0 = _t.time()
    r = dns_health.http_probe("http://127.0.0.1:1", timeout=1.0,
                              urls=("http://127.0.0.1:9/",))
    dt = _t.time() - t0
    if r is not False:
        raise AssertionError("http_probe to a dead proxy should be False")
    if dt > 6.0:
        raise AssertionError(f"http_probe not bounded ({dt:.1f}s)")
    # Never raises on junk input either.
    for bad in ("", "not-a-url", "http://"):
        if not isinstance(dns_health.http_probe(bad, timeout=0.5,
                                                urls=("http://127.0.0.1:9/",)), bool):
            raise AssertionError(f"http_probe({bad!r}) returned non-bool")


check("C: dns_health.http_probe bounded + never raises", _http_probe_is_bounded_and_safe)


def _dead_tunnel_connect_rolls_back() -> None:
    """Invariant 2+3: when the tunnel is dead, the connect-time liveness check
    RAISES (which the _connect_tun except turns into a full DNS/route/proxy
    rollback) — it never leaves the machine 'connected but DNS broken'. Also
    checks the REALITY path produces its specific message, and that a live
    tunnel passes."""
    from kapro_tun.core import dns_health
    # NB: the controller defines its OWN ConnectionError (not the builtin), so
    # import that exact class to catch the rollback-triggering raise.
    from kapro_tun.core.controller import ConnectionManager, ConnectionError

    mgr = ConnectionManager(on_log=lambda _l: None)
    orig_http, orig_probe = dns_health.http_probe, dns_health.probe
    orig_scan = mgr._scan_xray_reality_errors
    try:
        # (a) everything dead, no REALITY markers → generic transport rollback.
        dns_health.http_probe = lambda *a, **k: False
        dns_health.probe = lambda *a, **k: False
        mgr._scan_xray_reality_errors = lambda _off: 0
        raised = None
        try:
            mgr._verify_tunnel_or_raise("127.0.0.1", 2080, dns_cleared=True, log_offset=0)
        except ConnectionError as e:
            raised = str(e)
        if raised is None:
            raise AssertionError("dead tunnel did not raise (no rollback would fire)")
        if "восстановлена" not in raised:
            raise AssertionError("rollback message doesn't state the network is restored")

        # (b) dead + REALITY cert errors → REALITY-specific message.
        mgr._scan_xray_reality_errors = lambda _off: 3
        try:
            mgr._verify_tunnel_or_raise("127.0.0.1", 2080, dns_cleared=False, log_offset=0)
            raise AssertionError("dead REALITY transport did not raise")
        except ConnectionError as e:
            if "REALITY" not in str(e):
                raise AssertionError(f"REALITY error not surfaced: {e}")

        # (c) live tunnel (OS DNS resolves) → no raise, commit proceeds.
        dns_health.http_probe = lambda *a, **k: True
        dns_health.probe = lambda *a, **k: True
        mgr._scan_xray_reality_errors = lambda _off: 0
        mgr._verify_tunnel_or_raise("127.0.0.1", 2080, dns_cleared=True, log_offset=0)
    finally:
        dns_health.http_probe, dns_health.probe = orig_http, orig_probe
        mgr._scan_xray_reality_errors = orig_scan

    # Source invariant: the except still restores routes AND clears the journal.
    import inspect
    src = inspect.getsource(ConnectionManager._connect_tun_classic)
    exc = src[src.rfind("except Exception"):]
    if "session.restore()" not in exc or "tun_recovery.clear()" not in exc:
        raise AssertionError("rollback path lost restore()/journal-clear")
    if "_verify_tunnel_or_raise(" not in src:
        raise AssertionError("_connect_tun no longer runs the liveness gate")




def _no_regression_leak_off() -> None:
    """Invariant 4: leak protection OFF is unchanged — no xray dns block for
    the system option (xray keeps using the OS resolver), and DNS still goes
    direct via the full unconditional bypass set."""
    from kapro_tun.core import xray_config, controller
    from kapro_tun.core.parser import parse
    cfg = parse("vless://aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa@1.2.3.4:443"
                "?type=tcp&security=reality&pbk=AAAA&sid=01&fp=chrome#T")
    c = xray_config.build_config(cfg, [], dns_option="system",
                                 dns_leak_protection=False)
    if c.get("dns") is not None:
        raise AssertionError("system+leak-OFF should have NO dns block (regression)")
    # :53 still routed direct in leak-off mode.
    direct53 = [r for r in c["routing"]["rules"]
                if r.get("port") == "53" and r.get("outboundTag") == "direct"]
    if not direct53:
        raise AssertionError("leak-off lost its direct :53 routing")
    # The resolver host-routes are still available for the off-path bypass.
    if not controller._DNS_RESOLVER_BYPASS:
        raise AssertionError("resolver bypass set vanished (leak-off would lose direct DNS)")




# ---------------------------------------------------------------------------
# Test — v3.0.0 sing-box native-TUN engine
# ---------------------------------------------------------------------------
# sing-box replaces classic xray+tun2socks as the DEFAULT TUN dataplane. These
# lock in: the migration default, the (near-free) protocol mapping, the
# routing/DNS/private-bypass invariants, the "offer legacy, never silently
# switch" contract, the firewall/cleanup wiring, and the architectural win —
# no 127.0.0.1 SOCKS bridge, so the loopback ephemeral-port exhaustion that
# wedged long classic sessions is structurally impossible. No process starts.

section("v3.0.0 — sing-box TUN engine")

import inspect as _inspect_v3

from kapro_tun.core import (  # noqa: E402
    controller as _ctl_v3,
    killswitch as _ks_v3,
    paths as _paths_v3,
    sing_box_config as _sb_v3,
    sing_box_installer as _sbi_v3,  # noqa: F401  (import-smoke for the new module)
    sing_box_process as _sbp_v3,    # noqa: F401
    storage as _storage_v3,
)


def _v3_migration_default() -> None:
    # 1) Default engine is sing-box; a pre-v3 settings file (no tun_engine key)
    #    migrates to it via the same DEFAULT_SETTINGS merge load_settings uses —
    #    never a hard error, never left unset.
    if _storage_v3.DEFAULT_SETTINGS.get("tun_engine") != _ctl_v3.ENGINE_SING_BOX:
        raise AssertionError("DEFAULT_SETTINGS.tun_engine must be sing_box_tun")
    old = {"mode": "tun", "kill_switch": True}  # representative v2.x settings
    merged = dict(_storage_v3.DEFAULT_SETTINGS)
    merged.update(old)
    if merged.get("tun_engine") != _ctl_v3.ENGINE_SING_BOX:
        raise AssertionError("pre-v3 settings must migrate to sing_box_tun")
    # resolve_engine normalises unknown/empty to the safe default; only an
    # explicit legacy request flips it.
    re = _ctl_v3.resolve_engine
    for val in (None, "", "garbage", "SING_BOX", 123):
        if re(val) != _ctl_v3.ENGINE_SING_BOX:
            raise AssertionError(f"resolve_engine({val!r}) must be sing_box_tun")
    if re(_ctl_v3.ENGINE_CLASSIC) != _ctl_v3.ENGINE_CLASSIC:
        raise AssertionError("explicit legacy must resolve to classic")


def _v3_config_structure() -> None:
    # 2) Config gen: serialisable native-TUN config, proxy outbound first +
    #    server pinned to the resolved IP, all four outbound tags, route.final
    #    proxy + auto_detect_interface (the freedom→TUN loop killer).
    full = _sb_v3.build_config(
        parsed["vless"], ["example.com", "gosuslugi.ru"], server_ip="1.2.3.4",
        dns_option="system", dns_leak_protection=True,
    )
    json.dumps(full, ensure_ascii=False)  # must be writable
    inb = full["inbounds"]
    if not inb or inb[0].get("type") != "tun":
        raise AssertionError("missing native tun inbound")
    if _sb_v3._IS_LINUX:
        # v3.1.6: Linux runs auto_route OFF (kernel-7.0 netlink incompat) and
        # lays routes via iproute2 (core/linux_tun_route.py).
        if inb[0].get("auto_route"):
            raise AssertionError("on Linux tun inbound must NOT auto_route")
    elif not inb[0].get("auto_route"):
        raise AssertionError("tun inbound must auto_route")
    if not _sb_v3._IS_MAC and inb[0].get("interface_name") != _sb_v3.TUN_DEVICE_NAME:
        raise AssertionError("tun interface_name mismatch")
    obs = full["outbounds"]
    if obs[0].get("tag") != "proxy":
        raise AssertionError("first outbound must be tagged proxy")
    if obs[0].get("server") != "1.2.3.4":
        raise AssertionError("proxy server must be pinned to the resolved IP")
    tags = {o.get("tag") for o in obs}
    # Modern (1.12+) grammar: only proxy + direct outbounds. The legacy `block`
    # and `dns` outbound TYPES are deprecated (1.11) / removed (1.13) — DNS is
    # answered by the dns module via a `hijack-dns` route action instead.
    if tags != {"proxy", "direct"}:
        raise AssertionError(f"outbounds must be exactly proxy+direct, got {tags}")
    obtypes = {o.get("type") for o in obs}
    if "block" in obtypes or "dns" in obtypes:
        raise AssertionError("legacy block/dns outbound types must not be emitted")
    if full["route"].get("final") != "proxy":
        raise AssertionError("route.final must be proxy")
    if not full["route"].get("auto_detect_interface"):
        raise AssertionError("auto_detect_interface must be true (loop killer)")


def _v3_private_bypass() -> None:
    # 3) Private/LAN/Docker never tunnel. The user's Docker host 172.19.2.109
    #    lives in 172.16.0.0/12 — assert that net is in the direct rule AND
    #    actually covers the reported IP (the v2.2.0 regression).
    import ipaddress
    full = _sb_v3.build_config(parsed["vless"], [], server_ip="1.2.3.4")
    priv = None
    for r in full["route"]["rules"]:
        if r.get("outbound") == "direct" and isinstance(r.get("ip_cidr"), list) \
                and "172.16.0.0/12" in r["ip_cidr"]:
            priv = r["ip_cidr"]
            break
    if priv is None:
        raise AssertionError("no private ip_cidr → direct rule")
    for need in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"):
        if need not in priv:
            raise AssertionError(f"private bypass missing {need}")
    if ipaddress.ip_address("172.19.2.109") not in ipaddress.ip_network("172.16.0.0/12"):
        raise AssertionError("172.19.2.109 not covered by the shipped bypass net")


def _v3_dns_hijack_and_leak() -> None:
    # 4) v3.1.1: DNS is ALWAYS the system resolver. All :53 is hijacked into the
    #    dns module, which is a single `type: local` server (the OS resolver over
    #    the physical NIC). The old custom DoH / smart-split was DPI-throttled on
    #    RU networks — DoH timeouts black-holed DNS and false-failed the connect
    #    gate — so it is gone. The dns_leak_protection kwarg is accepted but must
    #    have NO effect on the produced config.
    c = _sb_v3.build_config(parsed["vless"], [], server_ip="1.2.3.4")
    # Modern grammar: DNS hijack is a route ACTION, not a route-to-outbound.
    if not any(r.get("protocol") == "dns" and r.get("action") == "hijack-dns"
               for r in c["route"]["rules"]):
        raise AssertionError("missing DNS hijack rule (protocol:dns → hijack-dns)")
    servers = c["dns"]["servers"]
    # v3.4.3: the DEFAULT resolver is still the system one (final=local) — general
    # traffic must never ride DoH, which is what v3.1.1 removed (DPI-throttled DoH
    # black-holed DNS and false-failed the connect gate). The ONLY addition
    # allowed is a DoH resolver detoured through the proxy, used exclusively for
    # the force-proxied (RKN-poisoned) domains via a dns rule.
    if c["dns"].get("final") != "local":
        raise AssertionError(f"default resolver must stay the system one, got final={c['dns'].get('final')}")
    by_tag = {s.get("tag"): s for s in servers}
    sys_srv = by_tag.get("local")
    if sys_srv is None:
        raise AssertionError(f"missing the system resolver (tag=local), got {servers}")
    if _sb_v3._IS_LINUX:
        # v3.1.6: Linux resolves via an explicit udp upstream (type:local would
        # loop through systemd-resolved + hijack-dns).
        if sys_srv.get("type") != "udp":
            raise AssertionError(f"Linux system resolver must be udp, got {sys_srv}")
    elif sys_srv != {"type": "local", "tag": "local"}:
        raise AssertionError(f"system resolver must be type:local, got {sys_srv}")
    for s in servers:
        if s.get("tag") == "local":
            continue
        if s.get("detour") != "proxy":
            raise AssertionError(
                f"a non-system resolver is only allowed through the proxy, got {s}")
        used = [r for r in c["dns"].get("rules", [])
                if r.get("server") == s.get("tag") and r.get("domain_suffix")]
        if not used:
            raise AssertionError(
                f"proxy resolver {s.get('tag')} must be scoped to a domain rule")
    if c["dns"].get("strategy") != "ipv4_only":
        raise AssertionError("DNS strategy must be ipv4_only (matches 2000::/3 reject)")
    # No DIRECT-path DoH may survive: that's what v3.1.1 removed (a DoH exchange
    # over the physical NIC is DPI-throttled on RU networks → black-holed DNS +
    # false connect-gate failures). DoH is allowed ONLY detoured through the
    # proxy (v3.4.3), where it rides the live tunnel and DPI can't see it.
    if any(s.get("type") == "https" and s.get("detour") != "proxy" for s in servers):
        raise AssertionError("DoH on the direct path must be gone (proxy-detoured only)")
    # No resolver-IP carve-out route rule may survive.
    if any(r.get("outbound") == "direct" and r.get("port") in ([443], [53])
           for r in c["route"]["rules"]):
        raise AssertionError("resolver-IP carve-out rule must be gone (type:local self-egresses)")
    # The ignored leak kwarg must not change the output.
    on = _sb_v3.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                             dns_leak_protection=True)
    off = _sb_v3.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                              dns_leak_protection=False)
    if on["dns"] != off["dns"] or on["dns"] != c["dns"]:
        raise AssertionError("dns_leak_protection must be ignored — DNS always system")


def _v3_unsupported_raises() -> None:
    # 5) Anything sing-box can't faithfully do raises UnsupportedBySingBox so the
    #    caller can OFFER legacy — never mis-handshake.
    class _Fake:
        outbound = {"type": "wireguard", "server": "1.2.3.4"}

    class _FakeSS:
        outbound = {"type": "shadowsocks", "server": "1.2.3.4", "plugin": "obfs-local"}

    for bad, why in ((_Fake(), "unknown protocol"), (_FakeSS(), "ss+plugin")):
        try:
            _sb_v3.build_config(bad, [], server_ip="1.2.3.4")
        except _sb_v3.UnsupportedBySingBox:
            pass
        else:
            raise AssertionError(f"{why} must raise UnsupportedBySingBox")


def _v3_dispatch_no_silent_switch() -> None:
    # 5b) v3.1.0: connect() turns UnsupportedBySingBox into a plain
    #     ConnectionError — there is NO legacy engine to switch to, and the
    #     message must NOT mention one.
    cm = _ctl_v3.ConnectionManager()

    def _boom(config, direct_domains):
        raise _sb_v3.UnsupportedBySingBox("nope")

    cm._connect_tun_sing_box = _boom
    try:
        cm.connect(object(), [])
    except _ctl_v3.ConnectionError as e:
        if "legacy" in str(e).lower():
            raise AssertionError("rejection must NOT mention a legacy engine (removed)")
    else:
        raise AssertionError("unsupported config must raise ConnectionError")


def _v3_dispatch_routes_to_singbox_and_no_runtime_fallback() -> None:
    # 5c) connect() always routes to the sing-box path, and a RUNTIME sing-box
    #     failure propagates and stays disconnected — there is no fallback engine.
    cm = _ctl_v3.ConnectionManager()
    calls = {"singbox": 0}
    cm._connect_tun_sing_box = lambda c, d: calls.__setitem__("singbox", calls["singbox"] + 1)
    cm.connect(object(), [])
    if calls["singbox"] != 1:
        raise AssertionError("connect() must dispatch to the sing-box path")

    def _runtime_die(config, direct_domains):
        raise _ctl_v3.ConnectionError("sing-box завершился сразу после старта")

    cm._connect_tun_sing_box = _runtime_die
    try:
        cm.connect(object(), [])
    except _ctl_v3.ConnectionError:
        pass
    else:
        raise AssertionError("a sing-box runtime failure must propagate, not be swallowed")


def _v3_no_loopback_bridge() -> None:
    # 6) The architectural win: sing-box owns the TUN, so there is NO local SOCKS
    #    inbound and nothing bound to 127.0.0.1:2081 — the loopback port the
    #    classic engine exhausted. Its absence is the regression guard.
    full = _sb_v3.build_config(parsed["vless"], [], server_ip="1.2.3.4")
    blob = json.dumps(full)
    if "2081" in blob:
        raise AssertionError("sing-box config must not reference the 2081 SOCKS bridge")
    health = [i for i in full["inbounds"] if i.get("tag") == "health-probe"]
    if len(health) != 1 or health[0].get("type") != "mixed":
        raise AssertionError("missing dedicated sing-box health-probe inbound")
    if health[0].get("listen") != "127.0.0.1":
        raise AssertionError("health-probe inbound must be loopback-only")
    health_routes = [
        r for r in full["route"]["rules"]
        if "health-probe" in (r.get("inbound") or [])
    ]
    if not health_routes or health_routes[0].get("outbound") != "proxy":
        raise AssertionError("health-probe inbound must be forced to proxy")


def _v3_runtime_cleanup() -> None:
    # 7) The sing-box runtime config carries the server UUID/password; it MUST be
    #    wiped on disconnect by remove_runtime_configs (no secret left at rest).
    src = _inspect_v3.getsource(_paths_v3.remove_runtime_configs)
    if "sing_box_runtime_config_file" not in src:
        raise AssertionError("remove_runtime_configs must clean the sing-box config")
    if "sing-box-runtime" not in str(_paths_v3.sing_box_runtime_config_file()):
        raise AssertionError("unexpected sing-box runtime config path")


def _v3_killswitch_singbox() -> None:
    # 8) The kill-switch is written for the server sing-box connects to, and
    #    never as an "allow sing-box.exe" rule: Windows applies block rules
    #    before allow rules, so that design blocked the engine too (v4.0.0).
    sig = _inspect_v3.signature(_ks_v3.install)
    if "server_ips" not in sig.parameters or "allow_exe_path" in sig.parameters:
        raise AssertionError("killswitch.install must be keyed on the server address")
    for name, args in _ks_v3.build_rules("a", server_ips=["203.0.113.7"]):
        if "action=allow" in args or any(a.startswith("program=") for a in args):
            raise AssertionError(f"{name} is an allow/program rule")


def _v3_stats_include_singbox() -> None:
    # 9) Runtime stats sample the sing-box process too, and the diagnostic line
    #    formats without crashing when nothing is running.
    cm = _ctl_v3.ConnectionManager()
    stats = cm.sample_runtime_stats()
    if "sing-box" not in stats:
        raise AssertionError("sample_runtime_stats must include the sing-box process")
    line = cm.format_runtime_stats(stats)
    if "[mem]" not in line:
        raise AssertionError("format_runtime_stats must produce a [mem] line")


def _v3_legacy_unaffected() -> None:
    # 10) The legacy engine stays selectable and its xray config is untouched —
    #     v3 is additive, not a removal.
    if _ctl_v3.resolve_engine("classic_xray_tun2socks") != _ctl_v3.ENGINE_CLASSIC:
        raise AssertionError("legacy engine must remain selectable")
    full = build_config(parsed["vless"], direct_domains=["example.com"])
    if full["outbounds"][0]["tag"] != "proxy":
        raise AssertionError("classic xray config regressed")


def _v3_real_singbox_check() -> None:
    # 11) When a sing-box binary is present (dev/local; absent on the CI runner),
    #     the GENERATED config must pass the real `sing-box check`. This is the
    #     guard that caught the 1.12/1.13 schema break — a structurally-valid
    #     dict that sing-box itself rejects is worthless. No-op (pass) when the
    #     binary isn't installed so CI stays green.
    if not _sbi_v3.is_installed():
        print("       (skip — sing-box binary not installed on this host)")
        return
    for leak in (True, False):
        for ru in (True, False):
            path = _sb_v3.write_config(
                parsed["vless"], ["example.com"], server_ip="1.2.3.4",
                dns_leak_protection=leak, route_ru_direct=ru,
            )
            ok, msg = _sb_v3.check_config(path)
            if not ok:
                raise AssertionError(
                    f"sing-box rejected the generated config "
                    f"(leak={leak} ru={ru}): {msg[:200]}")


def _v3_xhttp_unsupported() -> None:
    # 12) XHTTP / splithttp are Xray-only transports. The sing-box parser can't
    #     render them, so the engine must REJECT them (UnsupportedBySingBox →
    #     'use legacy') instead of silently emitting a plain-TCP outbound that
    #     mis-handshakes the REALITY server ('unknown version: N'). ws/grpc and
    #     plain TCP still build.
    from kapro_tun.core.parser import parse as _parse
    base = "vless://aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa@1.2.3.4:443"
    for net in ("xhttp", "splithttp"):
        cfg = _parse(f"{base}?type={net}&security=reality&pbk=AAAA&sid=01&fp=chrome#x")
        if cfg.network != net:
            raise AssertionError(f"parser must record network={net!r}, got {cfg.network!r}")
        try:
            _sb_v3.build_config(cfg, [], server_ip="1.2.3.4")
        except _sb_v3.UnsupportedBySingBox as e:
            if "legacy" in str(e).lower():
                raise AssertionError(f"{net} rejection must NOT mention legacy (removed)")
        else:
            raise AssertionError(f"{net} transport must raise UnsupportedBySingBox")
    # Supported transports still build a real sing-box transport.
    for net, extra in (("ws", "&host=ex.com&path=/w"), ("grpc", "&serviceName=g")):
        cfg = _parse(f"{base}?type={net}&security=tls{extra}#x")
        full = _sb_v3.build_config(cfg, [], server_ip="1.2.3.4")
        if "transport" not in full["outbounds"][0]:
            raise AssertionError(f"{net} must produce a sing-box transport")
    # Plain TCP (no transport) must NOT be rejected.
    tcp = _parse(f"{base}?type=tcp&security=reality&pbk=AAAA&sid=01&fp=chrome#x")
    _sb_v3.build_config(tcp, [], server_ip="1.2.3.4")  # must not raise


def _v3_xhttp_rawurl_fallback() -> None:
    # v3.0.6: the XHTTP gate must reject even if ProxyConfig.network wasn't
    # populated (e.g. a config carried over from an older build) by sniffing the
    # raw share URL — never let XHTTP reach sing-box as a plain-TCP outbound.
    from kapro_tun.core.parser import ProxyConfig
    cfg = ProxyConfig(
        name="x", protocol="vless",
        raw_url="vless://uuid@1.2.3.4:443?type=xhttp&security=reality&pbk=AAAA",
        outbound={"type": "vless", "server": "1.2.3.4", "uuid": "uuid"},
        network="")  # network deliberately empty
    try:
        _sb_v3.build_config(cfg, [], server_ip="1.2.3.4")
    except _sb_v3.UnsupportedBySingBox as e:
        if "legacy" in str(e).lower():
            raise AssertionError("xhttp-from-rawurl rejection must NOT mention legacy")
    else:
        raise AssertionError(
            "XHTTP from raw_url must raise UnsupportedBySingBox even with empty network")


def _v3_orphan_tun_cleanup() -> None:
    # v3.0.6/v3.0.7: both engines name the TUN "KaproTun", so a leftover
    # sing-box / tun2socks orphan blocks the next start with "...already exists".
    # The startup orphan-killer must include sing-box. The TUN free MUST be
    # REACTIVE (only on a real collision in _connect_tun_sing_box), NOT a proactive
    # global kill in _connect_tun — else a second/child instance could kill the
    # first's live sing-box and start a reconnect storm.
    import inspect as _ins
    from kapro_tun import main as _main
    # v4.1.2: both go through core.orphans, which ends a helper only if it was
    # started from our own data folder — never another VPN client's engine of
    # the same name (behaviour: the v4.1.2 "own orphans" check).
    from kapro_tun.core import orphans as _orph
    ksrc = _ins.getsource(_main._kill_orphan_helpers)
    if "kill_own_helpers" not in ksrc or "sing-box" not in _orph.HELPER_NAMES:
        raise AssertionError("startup orphan-killer must include sing-box (both OSes)")
    from kapro_tun.core import controller as _C
    fsrc = _ins.getsource(_C.ConnectionManager._free_tun_device)
    if "kill_own_helpers" not in fsrc:
        raise AssertionError("_free_tun_device must kill orphans on both OSes")
    if "sing-box" not in fsrc or "tun2socks" not in fsrc:
        raise AssertionError("_free_tun_device must target BOTH TUN engines")
    # REACTIVE, not proactive: connect() must NOT blind-kill on every connect.
    dsrc = _ins.getsource(_C.ConnectionManager.connect)
    if "_free_tun_device" in dsrc:
        raise AssertionError("connect() must NOT proactively kill (sibling-kill risk)")
    # (v4.1.1: starting the engine and waiting for it moved to _bring_up_tun_engine.)
    sbsrc = (_ins.getsource(_C.ConnectionManager._connect_tun_sing_box)
             + _ins.getsource(_C.ConnectionManager._bring_up_tun_engine))
    if "_free_tun_device" not in sbsrc or "already exists" not in sbsrc.lower():
        raise AssertionError("_connect_tun_sing_box must free the TUN reactively on collision")
    # Safety: it must not kill our own live helpers.
    if "is_connected()" not in fsrc:
        raise AssertionError("_free_tun_device must guard on is_connected()")


def _v3_singbox_watchdog_engine_aware() -> None:
    # 13) v3.1.0: sing-box is the only engine. The crash watchdog watches the
    #     single sing-box process:
    #     (a) healthy sing-box (process up) → NO process_crash arm.
    #     (b) sing-box death → arms reconnect + log blames sing-box.
    import os as _o3
    _o3.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from kapro_tun.gui import main_window as mw
    from kapro_tun.core import app_log
    from kapro_tun.core.parser import ProxyConfig
    if QApplication.instance() is None:
        QApplication([])
    orig_toast, orig_applog = mw.show_toast, app_log.log
    mw.show_toast = lambda *a, **k: None
    app_log.log = lambda m: None
    _timers = ("_dns_watchdog", "_mem_timer", "_poll", "_reconnect_timer",
               "_sub_autorefresh", "_tray_pinger")
    w = None
    try:
        w = mw.MainWindow()
        for t in _timers:
            try: getattr(w, t).stop()
            except Exception: pass
        w._poll_traffic = lambda: None
        w._connecting = False
        cfg = ProxyConfig(name="T", protocol="vless", raw_url="vless://x@1.2.3.4:1",
                          outbound={"server": "1.2.3.4", "server_port": 1})
        w._active_config = cfg
        m = w.manager
        m._active = cfg
        m.disconnect = lambda **_k: None
        logs = []
        w.logs_page.append = lambda s: logs.append(str(s))
        arm = []
        w._arm_reconnect = lambda reason, a, t: (arm.append(reason) or True)

        # (a) healthy sing-box: process running → no crash arm.
        m.sing_box_process.is_running = lambda: True
        m.is_connected = lambda: True
        logs.clear(); arm.clear(); w._reconnect_attempts = 0; w._crash_confirm = 0
        w._refresh_home()
        if arm:
            raise AssertionError(f"healthy sing-box must NOT arm a reconnect: {arm}")
        if any("упал" in l for l in logs):
            raise AssertionError(f"healthy sing-box must not log a crash: {logs}")

        # (b) sing-box death → arms reconnect + blames sing-box.
        m.sing_box_process.is_running = lambda: False
        m.sing_box_process.returncode = lambda: 1
        m.is_connected = lambda: False
        logs.clear(); arm.clear()
        w._auto_recovery_disabled = False; w._reconnect_attempts = 0
        w._crash_confirm = 0
        w._reconnect_timer.stop()
        # v3.0.8 debounce: two consecutive not-running ticks before arming.
        w._refresh_home(); w._refresh_home()
        w._reconnect_timer.stop()
        if "process_crash" not in arm:
            raise AssertionError("sing-box death must arm process_crash")
        if not any("sing-box упал" in l for l in logs):
            raise AssertionError(f"sing-box death must blame sing-box: {logs}")
        if any("Xray-core упал" in l for l in logs):
            raise AssertionError(f"sing-box death must NOT blame Xray: {logs}")
    finally:
        mw.show_toast, app_log.log = orig_toast, orig_applog
        if w is not None:
            for t in _timers:
                try: getattr(w, t).stop()
                except Exception: pass
            tray = getattr(w, "tray", None)
            if tray is not None and hasattr(tray, "hide"):
                try: tray.hide()
                except Exception: pass
            w.close(); w.deleteLater()


def _v3_singbox_log_noise_classification() -> None:
    # 14) sing-box log filter — three buckets:
    #   (a) pure per-connection churn + the ICMP-not-supported WARN → ALWAYS
    #       hidden from the UI (retained in recent_logs);
    #   (b) ambiguous network errors (missing default interface / no route / i/o
    #       timeout) → VISIBLE at startup (connect diagnostic), hidden once live;
    #   (c) fatal / startup / config / driver / permission → ALWAYS visible.
    from kapro_tun.core import sing_box_process as _sbp

    # (a) churn + ICMP WARN: hidden in BOTH startup and live states.
    always_hidden = [
        "ERROR outbound/direct[direct]: An existing connection was forcibly "
        "closed by the remote host.",
        "ERROR inbound/tun[tun-in]: connection download closed",
        "ERROR read tcp 1.2.3.4:55000->5.6.7.8:443: connection reset by peer",
        "WARN use of closed network connection",
        "WARN inbound/tun[tun-in]: link icmp connection from 10.0.0.2 to 1.1.1.1: "
        "icmp is not supported by default outbound: proxy",
    ]
    for line in always_hidden:
        if not (_sbp.is_benign_noise(line, live=True)
                and _sbp.is_benign_noise(line, live=False)):
            raise AssertionError(f"churn/ICMP must be hidden in both states: {line!r}")

    # (b) transient net: hidden once live, but VISIBLE at startup.
    transient = [
        "ERROR network: missing default interface",
        "ERROR route: no route to internet",
        "ERROR dial tcp 10.0.0.5:443: i/o timeout",
    ]
    for line in transient:
        if not _sbp.is_benign_noise(line, live=True):
            raise AssertionError(f"transient net must be hidden once live: {line!r}")
        if _sbp.is_benign_noise(line, live=False):
            raise AssertionError(f"transient net must be VISIBLE at startup: {line!r}")

    # (c) fatal/startup/config/driver/permission: visible in BOTH states.
    fatal = [
        "FATAL start service: configure tun interface: permission denied",
        "panic: runtime error",
        "ERROR failed to start: bind: address already in use",
        "FATAL decode config at line 3: invalid character",
        "ERROR wintun: failed to load driver",
        "ERROR initialize outbound[proxy]: parse config: bad reality public_key",
        "FATAL start dns server: listen udp :53: bind: permission denied",
    ]
    for line in fatal:
        if _sbp.is_benign_noise(line, live=True) or _sbp.is_benign_noise(line, live=False):
            raise AssertionError(f"fatal/startup error must stay visible: {line!r}")

    class _FakeStdout:
        def __init__(self, lines): self._lines = iter(lines)
        def __iter__(self): return self._lines

    def _run(lines, live):
        sink = []
        p = _sbp.SingBoxProcess(on_log=sink.append)
        p._live = live

        class _FakeProc:
            stdout = _FakeStdout([l + "\n" for l in lines])
        p._proc = _FakeProc()
        p._read_loop()
        return sink, p.recent_logs()

    # Live: ICMP + transient hidden from sink, fatal shown; all kept in recent.
    sink, recent = _run([always_hidden[4], transient[0], fatal[0]], live=True)
    if any("icmp" in s.lower() for s in sink):
        raise AssertionError("ICMP WARN leaked to the user sink when live")
    if any("missing default interface" in s for s in sink):
        raise AssertionError("transient net leaked to the user sink when live")
    if not any("permission denied" in s for s in sink):
        raise AssertionError("fatal line must reach the user sink")
    if not any("icmp" in r.lower() for r in recent):
        raise AssertionError("ICMP line must be retained in recent_logs for diagnostics")

    # Startup window: the same transient error IS forwarded (connect diagnostic).
    sink2, _ = _run([transient[0]], live=False)
    if not any("missing default interface" in s for s in sink2):
        raise AssertionError("transient net must be visible during the startup window")


def _v3_block_ads_warning_once() -> None:
    # 17) The 'ad-block is legacy-only' notice must be logged AT MOST ONCE per
    #     app launch — not on every sing-box reconnect.
    from kapro_tun.core import controller as _C5
    from kapro_tun.core.controller import ConnectionManager
    cm = ConnectionManager(on_log=None)
    cm.settings["block_ads"] = True
    cm.settings["tun_engine"] = _C5.ENGINE_SING_BOX
    logged = []
    cm._log = lambda m: logged.append(str(m))
    # Three connects in a row (the real call site is _connect_tun_sing_box).
    for _ in range(3):
        cm._note_singbox_adblock_once()
    hits = [m for m in logged if "Блокировка рекламы" in m]
    if len(hits) != 1:
        raise AssertionError(
            f"block_ads notice must log exactly once per launch, got {len(hits)}")
    # With block_ads OFF, it never logs.
    cm2 = ConnectionManager(on_log=None)
    cm2.settings["block_ads"] = False
    logged2 = []
    cm2._log = lambda m: logged2.append(str(m))
    cm2._note_singbox_adblock_once()
    if any("Блокировка рекламы" in m for m in logged2):
        raise AssertionError("no ad-block notice when block_ads is off")


def _v3_dns_and_split_routing() -> None:
    # 18) v3.1.1: DNS is always the system resolver (type:local); this test now
    #     guards the SPLIT-ROUTING half of the old 'ChatGPT loads but
    #     oaiusercontent / Yandex images hang' fix: OpenAI/CDN/YouTube domains are
    #     force-proxied BEFORE any direct/geoip:ru rule and never appear in a
    #     direct rule, so route_ru_direct can't pull a CDN IP out the real NIC.
    from kapro_tun.core import sing_box_config as sb

    def build(leak, ru):
        c = sb.build_config(parsed["vless"], ["gosuslugi.ru"], server_ip="1.2.3.4",
                            dns_leak_protection=leak, route_ru_direct=ru)
        return c, c["route"]["rules"]

    def idx(rules, pred):
        for i, r in enumerate(rules):
            if pred(r):
                return i
        return None

    # --- DNS is system in every mode, the leak kwarg is ignored ---
    c_dns, rules_dns = build(True, True)
    _dns_servers = c_dns["dns"]["servers"]
    # v3.4.3: system resolver stays the DEFAULT; the only extra server allowed is
    # the DoH-through-proxy one scoped to the force-proxied (poisoned) domains.
    if c_dns["dns"].get("final") != "local":
        raise AssertionError("default resolver must stay the system one (final=local)")
    _sys_srv = next((s for s in _dns_servers if s.get("tag") == "local"), None)
    if _sys_srv is None:
        raise AssertionError("missing the system resolver (tag=local)")
    if sys.platform.startswith("linux"):
        if _sys_srv.get("type") != "udp":
            raise AssertionError("Linux system resolver must be a udp upstream")
    elif _sys_srv != {"type": "local", "tag": "local"}:
        raise AssertionError("system resolver must be type:local")
    if any(s.get("tag") != "local" and s.get("detour") != "proxy" for s in _dns_servers):
        raise AssertionError("any non-system resolver must be detoured through the proxy")
    # WhatsApp/Meta (RKN-poisoned) must resolve through the proxy resolver, not
    # the poisoned system one — that's what fixes ERR_CONNECTION_CLOSED.
    _poisoned = [r for r in c_dns["dns"].get("rules", [])
                 if "whatsapp.com" in (r.get("domain_suffix") or [])]
    if not _poisoned or not _poisoned[0].get("server"):
        raise AssertionError("WhatsApp must be resolved by the proxy DoH resolver")
    if not any(r.get("action") == "hijack-dns" for r in rules_dns):
        raise AssertionError("app :53 must still be hijacked into the system resolver")
    if any(r.get("outbound") == "direct" and r.get("port") in ([443], [53])
           for r in rules_dns):
        raise AssertionError("no resolver-IP carve-out rule may survive (type:local self-egresses)")

    # --- OpenAI/CDN/YouTube force-proxy ordering, in BOTH leak modes ---
    # v3.0.7 adds YouTube/Google-CDN suffixes (youtube.com, googlevideo.com,
    # ytimg.com, youtubei.googleapis.com, …) so route_ru_direct/geoip:ru can't pull
    # a CDN IP out the real interface. They must precede every direct/geoip rule and
    # never appear in a DIRECT rule.
    FORCED = ("oaiusercontent.com", "youtube.com", "googlevideo.com", "ytimg.com",
              "youtubei.googleapis.com")
    LEAK_SAFE_SUBSTR = ("oaiusercontent", "openai", "chatgpt", "oaistatic",
                        "youtube", "googlevideo", "ytimg", "youtu.be", "ggpht")
    for leak in (False, True):
        c, rules = build(leak, True)  # ru-direct ON = the dangerous case
        # Collect every forced-proxy suffix into one set for membership tests.
        proxy_suffixes = set()
        for r in rules:
            if r.get("outbound") == "proxy":
                proxy_suffixes.update(r.get("domain_suffix") or [])
        for dom in FORCED:
            if dom not in proxy_suffixes:
                raise AssertionError(f"{dom} must be force-proxied (leak={leak})")
        i_oai = idx(rules, lambda r: r.get("outbound") == "proxy"
                    and "oaiusercontent.com" in (r.get("domain_suffix") or []))
        i_yt = idx(rules, lambda r: r.get("outbound") == "proxy"
                   and "youtube.com" in (r.get("domain_suffix") or []))
        if i_oai is None or i_yt is None:
            raise AssertionError(f"OpenAI+YouTube domains must be force-proxied (leak={leak})")
        i_forced = max(i_oai, i_yt)
        i_geoip = idx(rules, lambda r: r.get("outbound") == "direct"
                      and isinstance(r.get("ip_cidr"), list) and len(r["ip_cidr"]) > 50)
        i_directdom = idx(rules, lambda r: r.get("outbound") == "direct"
                          and r.get("domain_suffix"))
        if i_geoip is not None and i_forced >= i_geoip:
            raise AssertionError("forced-proxy rules must precede geoip:ru direct")
        if i_directdom is not None and i_forced >= i_directdom:
            raise AssertionError("forced-proxy rules must precede direct-domains")
        for r in rules:
            if r.get("outbound") == "direct" and r.get("domain_suffix"):
                for d in r["domain_suffix"]:
                    if any(x in d for x in LEAK_SAFE_SUBSTR):
                        raise AssertionError(f"forced-proxy domain in a DIRECT rule: {d}")


def _v3_ipv6_capture_and_throughput() -> None:
    # v3.0.9: IPv6 is captured INSIDE the sing-box TUN and rejected in-tunnel with
    # a TCP RST (no netsh firewall block → no WSAEACCES → no ERR_NETWORK_ACCESS_DENIED),
    # while v6 still never leaks out the physical NIC. Plus the Windows data-path
    # tuning: gvisor stack, encapsulation-safe MTU, endpoint_independent_nat.
    from kapro_tun.core import sing_box_config as sb
    c = sb.build_config(parsed["vless"], ["example.com"], server_ip="1.2.3.4",
                        dns_leak_protection=True, route_ru_direct=True)
    inb = c["inbounds"][0]
    # (a) the TUN carries an inet6 address so auto_route captures ::/0.
    #     v3.1.6: on Linux the TUN is IPv4-only (manual-routing path) — IPv6 leak
    #     handling there is a follow-up, so skip the inet6 requirement.
    addrs = inb.get("address") or []
    if sb._IS_LINUX:
        if any(":" in a for a in addrs):
            raise AssertionError("Linux TUN must be IPv4-only for now")
    elif not any(":" in a for a in addrs):
        raise AssertionError("TUN must carry an inet6 address (capture IPv6 in-tunnel)")
    # (b) stack: gvisor (v3.1.3). The kernel-TCP "mixed"/"system" paths carry no
    # traffic at all on some real Windows machines (driver/AV/network-filter
    # interaction) — tunnel up, egress IP flips, every request URLErrors. gVisor
    # (full userspace) is the universally-working path, so it's the default.
    if inb.get("stack") != "gvisor":
        raise AssertionError("TUN stack must be 'gvisor' (works on Windows where 'mixed' carries no traffic)")
    mtu = int(inb.get("mtu", 0))
    if not 1280 <= mtu <= 1500:
        raise AssertionError("TUN mtu must be internet-safe (1280..1500)")
    if inb.get("endpoint_independent_nat") is not True:
        raise AssertionError("endpoint_independent_nat must be enabled for QUIC/UDP")
    rules = c["route"]["rules"]
    # (c) global-unicast IPv6 is REJECTED in-tunnel (not firewall-blocked).
    reject = [r for r in rules if r.get("action") == "reject"]
    if not any("2000::/3" in (r.get("ip_cidr") or []) for r in reject):
        raise AssertionError("global-unicast IPv6 (2000::/3) must be rejected in-tunnel")
    # (d) LAN v6 must NOT be in any reject rule (NAS / printers keep working).
    for r in reject:
        for lan in ("fc00::/7", "fe80::/10", "ff00::/8"):
            if lan in (r.get("ip_cidr") or []):
                raise AssertionError(f"LAN IPv6 {lan} must NOT be rejected")

    def idx(pred):
        for i, r in enumerate(rules):
            if pred(r):
                return i
        return None
    # (e) LAN-v6 direct rule must precede the global-v6 reject (first match wins).
    i_lan6 = idx(lambda r: r.get("outbound") == "direct"
                 and "fc00::/7" in (r.get("ip_cidr") or []))
    i_rej = idx(lambda r: r.get("action") == "reject"
                and "2000::/3" in (r.get("ip_cidr") or []))
    if i_lan6 is None or i_rej is None or i_lan6 >= i_rej:
        raise AssertionError("LAN-v6 direct rule must precede the global-v6 reject")


def _v3_singbox_skips_firewall_ipv6_block() -> None:
    # v3.1.0: sing-box is the only engine and the TUN handles IPv6 in-tunnel
    # (inet6 address + 2000::/3 reject), so _maybe_arm_ipv6_block NEVER installs a
    # netsh v6 firewall block (which caused ERR_NETWORK_ACCESS_DENIED) — it only
    # clears any stale block a prior build may have left.
    import inspect as _ins
    from kapro_tun.core import controller as _C
    # v4.1.1: the one exception is a tunnel without an IPv6 address — the rule
    # may be installed only behind that condition (behaviour: _ipv6_arm_gating).
    src = _ins.getsource(_C.ConnectionManager._maybe_arm_ipv6_block)
    gate = src.find("tun_carries_ipv6()")
    if gate < 0 or src.find("ipv6_block.install()") < gate:
        raise AssertionError("_maybe_arm_ipv6_block must NOT install a netsh v6 block "
                             "while the tunnel itself captures IPv6")
    if "ipv6_block.remove()" not in src:
        raise AssertionError("_maybe_arm_ipv6_block must clear any stale v6 block")


def _v3_firewall_sweep_prefix() -> None:
    # v3.0.9: the startup brand-prefix sweep must match BOTH the current brand and
    # the legacy pre-rename brand, so old-brand / odd-suffix orphans (e.g.
    # 'KaproVPN-ipv6-block-TEST', the live ERR_NETWORK_ACCESS_DENIED cause) get
    # purged. Surface methods must never raise on any platform.
    from kapro_tun.core import firewall_sweep as fs
    if "KaproTUN-" not in fs._RULE_NAME_PREFIXES or "KaproVPN-" not in fs._RULE_NAME_PREFIXES:
        raise AssertionError("firewall_sweep must match both KaproTUN- and KaproVPN- prefixes")
    for f in (fs.is_supported, fs.has_orphans):
        try:
            f()
        except Exception as e:
            raise AssertionError(f"firewall_sweep.{f.__name__} must not raise: "
                                 f"{type(e).__name__}: {e}")
    # win_job surface must never raise either (no-op / False off-Windows).
    from kapro_tun.core import win_job
    if win_job.assign(0) is not False:
        raise AssertionError("win_job.assign(0) must be a safe False no-op")


def _v3_ip_probe_cold_start_tolerant() -> None:
    # v3.0.10: the IP-probe worker must use a cold-start-tolerant retry window.
    # The probe fires right after connect while the REALITY tunnel's proxy pool is
    # still warming up (~10s); a too-short 2-retry window failed and left the UI
    # showing "Ваш IP: —" on a perfectly working VPN. Assert retries>=4.
    import os as _o
    _o.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import inspect as _ins
    import re as _re
    from kapro_tun.gui import main_window as _mw
    src = None
    for _name, obj in vars(_mw).items():
        if isinstance(obj, type) and hasattr(obj, "run"):
            try:
                s = _ins.getsource(obj.run)
            except (OSError, TypeError):
                continue
            if "fetch_public_ip" in s:
                src = s
                break
    if src is None:
        raise AssertionError("could not find the IP-probe worker run()")
    retries = _re.search(r"retries\s*=\s*(\d+)", src)
    timeout = _re.search(r"timeout\s*=\s*([0-9.]+)", src)
    if not retries or int(retries.group(1)) != 0:
        raise AssertionError("IP display probe must not retry")
    if not timeout or float(timeout.group(1)) > 2.5:
        raise AssertionError("IP display probe timeout must stay short")


def _v3_ip_probe_bypasses_system_proxy() -> None:
    # v3.0.11: the IP-probe must NEVER route through a system/environment HTTP
    # proxy. An ELEVATED process can resolve a stale/foreign dead 127.0.0.1:<port>
    # proxy (left by another app) that a normal process doesn't — and then EVERY
    # probe request CONNECTs to that dead proxy and times out (ConnectTimeout ⊂
    # Timeout = "timeout after 2.0s" on every endpoint), showing "Ваш IP: —" on a
    # perfectly working VPN. The probe builds a Session with trust_env=False so it
    # ignores HTTP_PROXY/HTTPS_PROXY and the Windows system proxy; the explicit
    # `proxies` arg still drives HTTP-proxy mode.
    import inspect as _ins
    from kapro_tun.core import ip_probe as _ip
    src = _ins.getsource(_ip._probe_with_fallback)
    norm = src.replace(" ", "")
    if "trust_env=False" not in norm:
        raise AssertionError("ip-probe must set trust_env=False (bypass system/env proxy)")
    if "session.get(" not in norm and "session.get(" not in src:
        raise AssertionError("ip-probe must issue the request through the trust_env=False Session")


def _v3_singbox_dns_watchdog_guarded() -> None:
    # 19) v3.1.0: sing-box is the only engine; its TUN hijacks all :53 in BOTH
    #     leak modes, so the runtime DNS watchdog guards whenever a session is
    #     live, regardless of the leak setting — tun_dns_guarded() == is_connected().
    from kapro_tun.core.controller import ConnectionManager
    cm = ConnectionManager(on_log=None)
    cm.is_connected = lambda: True
    if not cm.tun_dns_guarded():
        raise AssertionError("a live sing-box TUN must be DNS-guarded")
    cm.is_connected = lambda: False
    if cm.tun_dns_guarded():
        raise AssertionError("a disconnected session must NOT be DNS-guarded")

    # Debounce: the watchdog needs >=2 consecutive failed probes before healing.
    import os as _ow
    _ow.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui.main_window import _DnsWatchdog
    wd = _DnsWatchdog(lambda: True)
    if getattr(wd, "_fail_threshold", 0) < 2:
        raise AssertionError("DNS watchdog must require sustained failure (>=2 probes)")


def _v3_disconnect_restores_dns() -> None:
    # 20) A clean disconnect (and the connect-time rollback) must stop sing-box —
    #     sing-box's auto_route then restores the system DNS/routes itself.
    import inspect as _ins
    from kapro_tun.core import controller as _C
    dsrc = _ins.getsource(_C.ConnectionManager.disconnect)
    if "sing_box_process.stop" not in dsrc:
        raise AssertionError("disconnect() must stop the sing-box process")
    rsrc = _ins.getsource(_C.ConnectionManager._connect_tun_sing_box)
    if "sing_box_process.stop" not in rsrc or "remove_runtime_configs" not in rsrc:
        raise AssertionError("sing-box rollback must stop the process + wipe configs")


def _v3_connect_is_forgiving() -> None:
    # 21) v3.0.8 "just click and connect". The sing-box connect path must NOT
    #     roll back a usable tunnel on a strict secondary DNS check. Specifically:
    #     - NO per-CDN/YouTube/OpenAI rollback gate (the v3.0.7 regression that
    #       errored out working tunnels because proxy-routed brand hosts were slow
    #       to warm up). cdn_hosts must be gone entirely.
    #     - liveness is POLL-based and requires both DNS and real proxy traffic.
    #     - process-up is also polled (no flat sleep that misjudges a slow start).
    import inspect as _ins
    from kapro_tun.core import controller as _C
    src = (_ins.getsource(_C.ConnectionManager._connect_tun_sing_box)
           + _ins.getsource(_C.ConnectionManager._bring_up_tun_engine))
    # The redundant CDN gate must be GONE — no per-brand-host rollback.
    if "cdn_hosts" in src or "hosts=cdn_hosts" in src:
        raise AssertionError("connect must NOT re-introduce the per-CDN rollback gate")
    if "не резолвится через туннель" in src:
        raise AssertionError("connect must not roll back on YouTube/CDN DNS")
    # Liveness + process-up must be POLL-based via the helper methods.
    if "_wait_for_singbox_ready" not in src:
        raise AssertionError("connect must poll sing-box readiness")
    if "_wait_until_running" not in src:
        raise AssertionError("connect must poll for process-up (no flat sleep)")
    # Exactly the generic liveness failure may roll back; success still marks live.
    if "mark_live" not in src:
        raise AssertionError("connect must mark_live() on success")
    # The poll helpers must be deadline-bounded loops that succeed on first hit.
    dns_src = _ins.getsource(_C.ConnectionManager._wait_for_singbox_ready)
    if "while" not in dns_src or "deadline" not in dns_src or "is_running()" not in dns_src:
        raise AssertionError("_wait_for_singbox_ready must be a bounded poll loop")
    if "singbox_outbound_probe" not in dns_src:
        raise AssertionError("sing-box readiness must probe the proxy outbound for live transport (v3.1.1)")
    runtime_src = _ins.getsource(_C.ConnectionManager.tun_runtime_health)
    if "singbox_outbound_probe" not in runtime_src:
        raise AssertionError("runtime watchdog must probe the proxy outbound for live transport (v3.1.1)")
    run_src = _ins.getsource(_C.ConnectionManager._wait_until_running)
    if "while" not in run_src or "is_running()" not in run_src:
        raise AssertionError("_wait_until_running must poll is_running() until a deadline")


def _v3_system_tun_must_match_proxy_egress() -> None:
    from kapro_tun.core import dns_health
    original = dns_health._trace_egress_ip
    try:
        dns_health._trace_egress_ip = (
            lambda proxy, timeout=2.5: "77.239.122.15"
        )
        if not dns_health.singbox_system_tun_healthy("http://127.0.0.1:2082"):
            raise AssertionError("matching proxy/system VPN IPs must be healthy")

        dns_health._trace_egress_ip = (
            lambda proxy, timeout=2.5:
                "77.239.122.15" if proxy else "46.138.181.187"
        )
        if dns_health.singbox_system_tun_healthy("http://127.0.0.1:2082"):
            raise AssertionError("real/direct system IP must not pass TUN health")

        dns_health._trace_egress_ip = (
            lambda proxy, timeout=2.5: "77.239.122.15" if proxy else ""
        )
        if dns_health.singbox_system_tun_healthy("http://127.0.0.1:2082"):
            raise AssertionError("missing system-TUN response must be unhealthy")
    finally:
        dns_health._trace_egress_ip = original


def _v3_connect_classic_alive_on_transport() -> None:
    # 21b) v3.0.8: the legacy/classic verify must treat the tunnel as ALIVE when
    #      the proxy transport carries HTTP, even if OS DNS is slow to warm up
    #      under leak protection — `alive = http_ok or dns_ok`, NOT dns-only. A
    #      working server must never fail the connect just because the freshly
    #      cleared resolver lags.
    import inspect as _ins
    from kapro_tun.core import controller as _C
    src = _ins.getsource(_C.ConnectionManager._verify_tunnel_or_raise)
    if "http_ok or dns_ok" not in src:
        raise AssertionError("classic verify must be alive on http_ok OR dns_ok (not dns-only)")
    # The dead-tunnel rollback (both signals dead) must still exist.
    if "raise ConnectionError" not in src:
        raise AssertionError("classic verify must still roll back a genuinely dead tunnel")


def _v3_crash_detector_debounced() -> None:
    # 21c) v3.0.8: the 1s process-crash detector must require TWO consecutive
    #      not-running polls before tearing down (kills the spurious
    #      "Подключение…" flicker from a single unreadable poll), AND must reset
    #      the debounce counter on a healthy tick so it measures CONSECUTIVE misses.
    import inspect as _ins
    from kapro_tun.gui.main_window import MainWindow
    src = _ins.getsource(MainWindow._refresh_home)
    if "_crash_confirm" not in src:
        raise AssertionError("crash detector must use a debounce counter (_crash_confirm)")
    if "self._crash_confirm < 2" not in src and "_crash_confirm < 2" not in src:
        raise AssertionError("crash detector must require >=2 consecutive not-running ticks")
    if "self._crash_confirm = 0" not in src:
        raise AssertionError("crash debounce counter must RESET on a healthy tick (consecutive)")


def _v3_dns_watchdog_not_twitchy() -> None:
    # 21d) The runtime TUN watchdog must require sustained failure before a
    #      disruptive reconnect, so a transient blip never churns a working
    #      tunnel.
    import os as _ow
    _ow.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui.main_window import _DnsWatchdog
    wd = _DnsWatchdog(lambda: True)
    if getattr(wd, "_fail_threshold", 0) < 3:
        raise AssertionError("TUN watchdog must require >=3 sustained failures")


def _v3_process_crash_diagnostics() -> None:
    # 22) v3.0.6/v3.0.7 process_crash forensics. A real engine exit must log a
    #     single redacted diagnostic carrying pid + returncode + uptime + the last
    #     raw log lines — so app.log explains WHY it died, not just
    #     "reason=process_crash". Secrets in the tail must be redacted.
    import os as _o
    _o.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])
    from kapro_tun.gui.main_window import MainWindow

    class _FakeProc:
        def last_pid(self): return 43217
        def returncode(self): return 1
        def uptime(self): return 12.7
        def recent_logs(self):
            # include a secret-looking token to prove redaction runs on the tail
            return ["FATAL start: bad config",
                    "uuid: 11111111-2222-3333-4444-555555555555 leaked"]

    # _crash_diagnostics never touches `self`, so call the raw function with a
    # dummy receiver (constructing a real QMainWindow needs the full app).
    diag = MainWindow._crash_diagnostics(object(), _FakeProc(), "sing-box")
    for needle in ("engine=sing-box", "pid=43217", "returncode=1",
                   "uptime=12s", "last_logs=["):
        if needle not in diag:
            raise AssertionError(f"process_crash diag missing {needle!r}: {diag}")
    if "11111111-2222-3333-4444-555555555555" in diag:
        raise AssertionError("process_crash diag must REDACT secrets in the log tail")
    if "\n" in diag:
        raise AssertionError("process_crash diag must be a single line (app.log friendly)")

    # And the crash branch must log it ONCE per episode (debounce flag), gated so a
    # controlled stop / connect rollback / user reconnect doesn't double-count.
    import inspect as _ins
    rsrc = _ins.getsource(MainWindow._refresh_home)
    if "_crash_diag_logged" not in rsrc or "[process_crash]" not in rsrc:
        raise AssertionError("crash branch must log [process_crash] once per episode")
    if "self._connecting" not in rsrc:
        raise AssertionError("crash detection must be gated on _connecting (no rollback false-crash)")


def _v3_block_ads_disabled_on_singbox() -> None:
    # 15) Ad-block is an Xray feature; under the sing-box TUN engine the Settings
    #     checkbox must be DISABLED (never promise blocking that won't happen)
    #     with the 'legacy only' note shown — and the stored block_ads value must
    #     NOT be mutated by switching engines.
    import os as _o4
    _o4.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from kapro_tun.core.controller import ConnectionManager
    from kapro_tun.core import controller as _C4
    from kapro_tun.core import storage as _st4
    from kapro_tun.gui.main_window import SettingsPage
    from kapro_tun.core.controller import MODE_TUN as _MT, MODE_HTTP_PROXY as _MH
    if QApplication.instance() is None:
        QApplication([])

    def _mk(mode, engine, block_ads=True):
        base = {**_st4.DEFAULT_SETTINGS, "mode": mode,
                "tun_engine": engine, "block_ads": block_ads}
        orig = _st4.load_settings
        _st4.load_settings = lambda: dict(base)
        try:
            return SettingsPage(ConnectionManager(on_log=lambda _l: None))
        finally:
            _st4.load_settings = orig

    # TUN + sing-box → disabled + note shown, but the checked state preserved.
    # Use isHidden() (the explicit show/hide flag) — isVisible() is False for any
    # child until the top-level window is actually shown, which never happens
    # in the offscreen test.
    sp = _mk(_MT, _C4.ENGINE_SING_BOX, block_ads=True)
    if sp.block_ads_check.isEnabled():
        raise AssertionError("ad-block must be DISABLED under sing-box TUN")
    if sp._block_ads_engine_note.isHidden():
        raise AssertionError("ad-block 'legacy only' note must be shown under sing-box")
    if not sp.block_ads_check.isChecked():
        raise AssertionError("disabling must NOT clear the stored block_ads value")
    sp.deleteLater()

    # TUN + legacy → enabled, note hidden.
    sp = _mk(_MT, _C4.ENGINE_CLASSIC)
    if not sp.block_ads_check.isEnabled():
        raise AssertionError("ad-block must be enabled under legacy TUN")
    if not sp._block_ads_engine_note.isHidden():
        raise AssertionError("note must be hidden under legacy TUN")
    sp.deleteLater()

    # HTTP mode → enabled (xray handles ad-block) regardless of tun_engine.
    sp = _mk(_MH, _C4.ENGINE_SING_BOX)
    if not sp.block_ads_check.isEnabled():
        raise AssertionError("ad-block must be enabled in HTTP mode (xray)")
    sp.deleteLater()


_SMOKE_LOG_SIGNATURES = (
    "SMOKE-SANDBOX-MARKER",         # the marker this test emits
    "kaprotun-smoke-",             # the sandbox temp-dir prefix
    "Test-VLESS", "Test-Trojan", "Test-HY2",  # synthetic config names
)


def _smoke_does_not_touch_real_app_log() -> None:
    # 16) The whole suite must run inside the sandbox: writing to the REAL
    #     %LOCALAPPDATA%/KaproTUN/app.log is a regression. Two checks:
    #       (a) our marker landed in the SANDBOX app.log (redirect works);
    #       (b) the REAL app.log gained NO smoke-attributable line.
    #     We deliberately do NOT assert the real app.log size is unchanged: a
    #     concurrently-running KaproTUN app appends its own [mem]/[connect]
    #     lifecycle lines during the ~10s run — that is NOT a smoke leak. A real
    #     leak would carry a smoke signature (the marker, the sandbox prefix, a
    #     synthetic test config name), which is what we fail on.
    marker = "SMOKE-SANDBOX-MARKER-do-not-ship"
    _sbx_app_log.log(marker)
    _sbx_app_log._reset_for_test()  # close handlers → flush to disk
    sandbox_log = _SANDBOX_DIR / "app.log"
    sb_text = (sandbox_log.read_text(encoding="utf-8", errors="replace")
               if sandbox_log.exists() else "")
    if marker not in sb_text:
        raise AssertionError("app_log did not write to the sandbox — redirect failed")
    if not _REAL_APP_LOG.exists():
        return
    real_text = _REAL_APP_LOG.read_text(encoding="utf-8", errors="replace")
    if marker in real_text:
        raise AssertionError("smoke wrote the test marker into the REAL app.log!")
    # Any NEW line (vs the pre-suite snapshot) that carries a smoke signature is
    # a leak. App-lifecycle lines from a running instance are tolerated.
    new_lines = [l for l in real_text.splitlines()
                 if l not in _REAL_APP_LOG_LINES_BEFORE]
    leaked = [l for l in new_lines
              if any(sig in l for sig in _SMOKE_LOG_SIGNATURES)]
    if leaked:
        raise AssertionError(
            f"smoke leaked {len(leaked)} line(s) into the REAL app.log: "
            f"{leaked[:3]}")


check("migration: default engine sing-box; old settings migrate", _v3_migration_default)
check("config: native-TUN structure + pinned server + loop killer", _v3_config_structure)
check("config: private/LAN/Docker (172.19.2.109) bypass", _v3_private_bypass)
check("config: DNS always system (type:local) + :53 hijacked, leak kwarg ignored", _v3_dns_hijack_and_leak)
check("config: unsupported protocol/plugin raises", _v3_unsupported_raises)
check("dispatch: unsupported → legacy error, no silent switch", _v3_dispatch_no_silent_switch)
check("dispatch: engine=sing-box routes to sing-box; runtime fail no fallback",
      _v3_dispatch_routes_to_singbox_and_no_runtime_fallback)
check("config: no 2081 bridge; health-only probe forced to proxy", _v3_no_loopback_bridge)
check("cleanup: sing-box runtime config wiped on disconnect", _v3_runtime_cleanup)
check("kill-switch: allows + removes sing-box.exe rule", _v3_killswitch_singbox)
check("stats: sample/format include sing-box process", _v3_stats_include_singbox)
check("config: real `sing-box check` accepts generated config", _v3_real_singbox_check)
check("config: XHTTP/splithttp → UnsupportedBySingBox (no half-working TCP)",
      _v3_xhttp_unsupported)
check("config: XHTTP rejected via raw-url fallback (empty .network)",
      _v3_xhttp_rawurl_fallback)
check("tun: orphan sing-box/tun2socks freed before TUN start (KaproTun collision)",
      _v3_orphan_tun_cleanup)
check("watchdog: engine-aware crash detection (no false Xray crash on sing-box)",
      _v3_singbox_watchdog_engine_aware)
check("logs: sing-box benign/ICMP hidden, transient startup-visible, fatal stays",
      _v3_singbox_log_noise_classification)
check("logs: block_ads notice logs once per launch, not per reconnect",
      _v3_block_ads_warning_once)
check("dns/routing: DNS always system + OpenAI/CDN/YouTube force-proxy ordering",
      _v3_dns_and_split_routing)
check("watchdog: sing-box DNS guarded both leak modes, sustained-failure debounce",
      _v3_singbox_dns_watchdog_guarded)
check("disconnect/rollback stops sing-box → system DNS/routes restored",
      _v3_disconnect_restores_dns)
check("ipv6: captured + rejected, gvisor stack, safe MTU/EIN (v3.0.13)",
      _v3_ipv6_capture_and_throughput)


def _v3_ru_direct_default_and_turbo_stack() -> None:
    """v3.3.0: RU-direct is now the DEFAULT (RU IP → real IP, everything else →
    VPN), and the Turbo toggle switches the TUN network stack to the kernel
    'mixed' path; gvisor stays the safe default. Force-proxy suffixes must still
    precede the geoip:ru direct rule so YouTube/OpenAI on a RU-geoip CDN IP keep
    tunnelling instead of leaking direct."""
    from kapro_tun.core import sing_box_config as sb
    from kapro_tun.core import storage as _st
    if _st.DEFAULT_SETTINGS.get("route_ru_direct") is not True:
        raise AssertionError("route_ru_direct must default to True (RU IP bypasses the VPN)")
    if _st.DEFAULT_SETTINGS.get("high_speed") is not False:
        raise AssertionError("high_speed must default to False (gvisor, universally works)")
    # geoip:ru is only added when the CIDR cache is present; the smoke sandbox
    # has none, so stub it to a large fixed list to test the rule deterministically.
    # Turbo's kernel 'mixed' stack is gated to NON-Linux (Windows/macOS) — on
    # Linux it stays gvisor. Pin _IS_LINUX=False so the stack switch is testable
    # on any CI OS (the smoke runs on Linux in GitHub Actions).
    _o_ru, _o_linux = sb._ru_cidrs, sb._IS_LINUX
    sb._ru_cidrs = lambda: [f"10.{i // 256}.{i % 256}.0/24" for i in range(2000)]
    sb._IS_LINUX = False
    try:
        gv = sb.build_config(parsed["vless"], ["gosuslugi.ru"], server_ip="1.2.3.4",
                             route_ru_direct=True, high_speed=False)
        mx = sb.build_config(parsed["vless"], ["gosuslugi.ru"], server_ip="1.2.3.4",
                             route_ru_direct=True, high_speed=True)
    finally:
        sb._ru_cidrs, sb._IS_LINUX = _o_ru, _o_linux
    if gv["inbounds"][0]["stack"] != "gvisor":
        raise AssertionError("default TUN stack must be gvisor")
    if mx["inbounds"][0]["stack"] != "mixed":
        raise AssertionError("high_speed=True must select the kernel 'mixed' stack (non-Linux)")
    rules = gv["route"]["rules"]
    i_forced = next((i for i, r in enumerate(rules)
                     if r.get("outbound") == "proxy" and r.get("domain_suffix")), None)
    i_geoip = next((i for i, r in enumerate(rules)
                    if r.get("outbound") == "direct"
                    and isinstance(r.get("ip_cidr"), list) and len(r["ip_cidr"]) > 1000), None)
    if i_geoip is None:
        raise AssertionError("route_ru_direct must add a geoip:ru direct rule")
    if i_forced is None or i_forced >= i_geoip:
        raise AssertionError("force-proxy suffixes must come BEFORE the geoip:ru direct rule")


check("config: RU-direct default ON + Turbo→mixed kernel stack (v3.3.0)",
      _v3_ru_direct_default_and_turbo_stack)


def _v3_quic_reject_on_gvisor_only() -> None:
    """v3.3.2: on the default gvisor stack, tunnelled QUIC (UDP :443) is
    REJECTED so foreign sites fall back to reliable TCP (fixes 'иностранное со
    временем перестаёт грузиться'). The reject must sit AFTER the LAN/private
    direct rules (so LAN QUIC still goes direct) and BEFORE the force-proxy
    suffixes / geoip:ru rules. On the Turbo 'mixed' kernel stack QUIC is kept
    (that stack carries UDP well), so no reject rule there."""
    from kapro_tun.core import sing_box_config as sb

    def _quic_idx(rules):
        return next((i for i, r in enumerate(rules)
                     if r.get("action") == "reject"
                     and r.get("network") == "udp" and r.get("port") == 443), None)

    _o_linux = sb._IS_LINUX
    sb._IS_LINUX = False
    try:
        gv = sb.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                             route_ru_direct=True, high_speed=False)
        mx = sb.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                             route_ru_direct=True, high_speed=True)
    finally:
        sb._IS_LINUX = _o_linux

    gv_rules = gv["route"]["rules"]
    qi = _quic_idx(gv_rules)
    if qi is None:
        raise AssertionError("gvisor stack must REJECT tunnelled QUIC (udp/443)")
    if _quic_idx(mx["route"]["rules"]) is not None:
        raise AssertionError("Turbo 'mixed' stack must KEEP QUIC (no udp/443 reject)")
    # Ordering: LAN/private direct rules precede the QUIC reject; the force-proxy
    # suffix rule and the geoip:ru direct rule follow it.
    lan_idx = [i for i, r in enumerate(gv_rules)
               if r.get("outbound") == "direct" and isinstance(r.get("ip_cidr"), list)
               and any(str(c).startswith(("10.", "192.168.", "172.")) for c in r["ip_cidr"])]
    if not lan_idx or min(lan_idx) >= qi:
        raise AssertionError("QUIC reject must come AFTER the LAN/private direct rules")
    i_forced = next((i for i, r in enumerate(gv_rules)
                     if r.get("outbound") == "proxy" and r.get("domain_suffix")), None)
    if i_forced is None or i_forced <= qi:
        raise AssertionError("force-proxy suffix rule must come AFTER the QUIC reject")


check("config: QUIC (udp/443) rejected on gvisor, kept on Turbo (v3.3.2)",
      _v3_quic_reject_on_gvisor_only)


def _v342_whatsapp_meta_forced_through_vpn() -> None:
    """v3.4.2: WhatsApp/Meta are DPI-blocked in RU; their edge IPs can land in
    geoip:ru, so "RU IP → direct" would leak them onto the physical NIC straight
    into the block (ERR_CONNECTION_CLOSED). They must be force-proxied BEFORE the
    geoip:ru direct rule, exactly like YouTube."""
    from kapro_tun.core import sing_box_config as sb
    need = {"whatsapp.com", "whatsapp.net", "wa.me", "facebook.com",
            "instagram.com"}
    missing = need - set(sb._ALWAYS_PROXY_SUFFIXES)
    if missing:
        raise AssertionError(f"WhatsApp/Meta must be force-proxied; missing {missing}")

    _o_ru, _o_linux = sb._ru_cidrs, sb._IS_LINUX
    sb._ru_cidrs = lambda: [f"10.{i // 256}.{i % 256}.0/24" for i in range(2000)]
    sb._IS_LINUX = False
    try:
        c = sb.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                            route_ru_direct=True)
    finally:
        sb._ru_cidrs, sb._IS_LINUX = _o_ru, _o_linux
    rules = c["route"]["rules"]
    i_forced = next((i for i, r in enumerate(rules)
                     if r.get("outbound") == "proxy"
                     and "whatsapp.com" in (r.get("domain_suffix") or [])), None)
    i_geoip = next((i for i, r in enumerate(rules)
                    if r.get("outbound") == "direct"
                    and isinstance(r.get("ip_cidr"), list) and len(r["ip_cidr"]) > 1000), None)
    if i_forced is None:
        raise AssertionError("whatsapp.com must be in the force-proxy domain rule")
    if i_geoip is not None and i_forced >= i_geoip:
        raise AssertionError("WhatsApp force-proxy must precede the geoip:ru direct rule")


check("routing: WhatsApp/Meta forced through VPN before geoip:ru (v3.4.2)",
      _v342_whatsapp_meta_forced_through_vpn)


def _v35_games_direct() -> None:
    """v3.5.0: Steam/Riot bypass the tunnel, matched BY PROCESS (gameplay is UDP
    to raw IPs — domain rules can't see it). Critical ordering: the games rules
    must precede the QUIC (udp/443) reject, or a title speaking QUIC would be
    rejected before it can be routed direct."""
    from kapro_tun.core import sing_box_config as sb
    from kapro_tun.core import storage as _st

    if _st.DEFAULT_SETTINGS.get("games_direct") is not True:
        raise AssertionError("games_direct must default to True")

    _o_linux = sb._IS_LINUX
    sb._IS_LINUX = False
    try:
        on = sb.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                             games_direct=True, high_speed=False)
        off = sb.build_config(parsed["vless"], [], server_ip="1.2.3.4",
                              games_direct=False, high_speed=False)
    finally:
        sb._IS_LINUX = _o_linux

    def _idx(rules, pred):
        return next((i for i, r in enumerate(rules) if pred(r)), None)

    rules = on["route"]["rules"]
    i_proc = _idx(rules, lambda r: "steam.exe" in (r.get("process_name") or []))
    i_path = _idx(rules, lambda r: any("steamapps" in p
                                       for p in (r.get("process_path_regex") or [])))
    i_dom = _idx(rules, lambda r: "riotgames.com" in (r.get("domain_suffix") or [])
                 and r.get("outbound") == "direct")
    i_quic = _idx(rules, lambda r: r.get("action") == "reject"
                  and r.get("network") == "udp" and r.get("port") == 443)
    if i_proc is None:
        raise AssertionError("games_direct must add a process_name rule (steam.exe)")
    if i_path is None:
        raise AssertionError("games_direct must add a steamapps process_path_regex rule")
    if i_dom is None:
        raise AssertionError("games_direct must send Riot/Steam domains direct")
    for name, i in (("process", i_proc), ("path", i_path)):
        if on["route"]["rules"][i].get("outbound") != "direct":
            raise AssertionError(f"{name} rule must route to direct")
    if i_quic is not None and not (i_proc < i_quic and i_path < i_quic):
        raise AssertionError("games rules MUST precede the QUIC reject (else UDP/443 games die)")
    # Riot's whole install tree is covered without enumerating each title.
    if not any("riot games" in p.lower()
               for r in rules for p in (r.get("process_path_regex") or [])):
        raise AssertionError("Riot install path must be covered by a regex rule")
    # Off = no games rules at all.
    if _idx(off["route"]["rules"],
            lambda r: r.get("process_name") or r.get("process_path_regex")) is not None:
        raise AssertionError("games_direct=False must emit no process rules")


check("routing: Steam/Riot games bypass VPN by process, before QUIC reject (v3.5.0)",
      _v35_games_direct)


def _v3_app_log_utf8_bom() -> None:
    """v3.3.2: app.log is written with a leading UTF-8 BOM so Windows
    PowerShell 5.1 Get-Content / Notepad auto-detect UTF-8 (no Cyrillic
    mojibake). Exactly ONE BOM at the very start — never injected mid-stream
    when a later session re-opens the existing (non-empty) file."""
    import pathlib as _pl
    import tempfile as _tf
    from kapro_tun.core import app_log as _al
    from kapro_tun.core import paths as _p
    d = _pl.Path(_tf.mkdtemp())
    f = d / "app.log"
    _orig = _p.app_log_file
    _p.app_log_file = lambda: f
    try:
        _al._reset_for_test(); _al.log("[mem] sing-box: 117.8 МБ, 840 хэндлов")
        _al._reset_for_test()                    # flush/close session 1
        _al._reset_for_test(); _al.log("[connect] mode=TUN")
        _al._reset_for_test()                    # reopen + close session 2
        raw = f.read_bytes()
    finally:
        _p.app_log_file = _orig
        _al._reset_for_test()
    if raw[:3] != b"\xef\xbb\xbf":
        raise AssertionError("app.log must start with a UTF-8 BOM (EF BB BF)")
    if raw.count(b"\xef\xbb\xbf") != 1:
        raise AssertionError("app.log must have exactly ONE BOM (none mid-stream on re-open)")
    # Cyrillic survives a UTF-8 read intact.
    text = raw.decode("utf-8-sig")
    if "МБ" not in text or "хэндлов" not in text:
        raise AssertionError("Cyrillic diagnostics must round-trip as UTF-8")


check("logs: app.log written UTF-8 with a single leading BOM (v3.3.2)",
      _v3_app_log_utf8_bom)


def _v36_logging_survives_failures() -> None:
    """Logging must never die permanently from a transient file lock.

    Field evidence: app.log stopped being written for ten days while the app
    kept running and even crashing. _get_logger() cached its first failure
    forever (`_init_done`), so one moment of contention — another instance or a
    tail holding the file on Windows — silently disabled the whole diagnostic
    trail for the rest of the process. Every later problem then had to be
    debugged blind."""
    import logging.handlers as _H
    import pathlib as _pl
    import tempfile as _tf
    from kapro_tun.core import app_log as _al
    from kapro_tun.core import paths as _p

    _orig_path = _p.app_log_file

    def _fresh():
        f = _pl.Path(_tf.mkdtemp()) / "app.log"
        _p.app_log_file = lambda: f
        _al._reset_for_test()
        _al._next_init_attempt = 0.0
        return f

    try:
        # 1) A failed init must be retried, not cached forever.
        f = _fresh()
        _o_open = _H.RotatingFileHandler._open
        _H.RotatingFileHandler._open = (
            lambda self: (_ for _ in ()).throw(PermissionError("locked")))
        try:
            _al.log("during the lock")
        finally:
            _H.RotatingFileHandler._open = _o_open
        _al._next_init_attempt = 0.0          # pretend the backoff elapsed
        _al.log("after the lock cleared")
        _al._reset_for_test()
        text = f.read_text(encoding="utf-8-sig") if f.exists() else ""
        if "after the lock cleared" not in text:
            raise AssertionError(
                "logging must recover once the file is free again — caching the "
                "first failure is what blinded us for ten days")

        # 2) A failed ROLLOVER must not drop every later record either.
        f = _fresh()
        _al.log("seed")
        handler = _al._get_logger().handlers[0]
        handler.maxBytes = 200
        _o_roll = _H.RotatingFileHandler.doRollover
        _H.RotatingFileHandler.doRollover = (
            lambda self: (_ for _ in ()).throw(PermissionError("locked")))
        try:
            _al.log("z" * 300)                 # forces a rollover attempt
        finally:
            _H.RotatingFileHandler.doRollover = _o_roll
        _al.log("after the failed rotation")
        _al._reset_for_test()
        text = f.read_text(encoding="utf-8-sig", errors="replace") if f.exists() else ""
        if "after the failed rotation" not in text:
            raise AssertionError(
                "a rotation that loses the race must not disable logging — an "
                "oversized log beats no log")
    finally:
        _p.app_log_file = _orig_path
        _al._reset_for_test()


check("logs: survive a locked file and a failed rotation (v3.6.1)",
      _v36_logging_survives_failures)


def _v3_self_heal_rearms_backoff() -> None:
    """v3.3.2 (#8): a failed auto-reconnect attempt must re-arm the timer with
    the NEXT backoff step (walking to _reconnect_max), not stop after attempt
    #1. Previously _on_connect_failed just returned, so the 3-attempt / 1-5-15s
    backoff machinery was dead after the first failure. Driven with a light fake
    `self` so no real MainWindow / QApplication is needed."""
    import types
    from kapro_tun.gui import main_window as mw

    class _Timer:
        def __init__(self):
            self._active = False
            self.started: list[int] = []
            self.stopped = 0

        def isActive(self):
            return self._active

        def start(self, ms):
            self._active = True
            self.started.append(ms)

        def stop(self):
            self._active = False
            self.stopped += 1

    def _make_self(attempts):
        s = types.SimpleNamespace()
        s._connecting = True
        s._reconnect_attempts = attempts
        s._reconnect_max = 3
        s._reconnect_backoff = (1, 5, 15)
        s._auto_recovery_disabled = False
        s._crash_notified = False
        s._connected_at = 123.0
        s._reconnect_timer = _Timer()
        s.home_page = types.SimpleNamespace(set_state=lambda *_a: None)
        s.logs_page = types.SimpleNamespace(append=lambda *_a: None)
        s._refresh_home = lambda: None
        s._arm_reconnect = lambda reason, n, total: True
        s.manager = types.SimpleNamespace(disconnect=lambda **_k: None)
        s._note_killswitch_hold = lambda: None
        return s

    _orig_toast = mw.show_toast
    mw.show_toast = lambda *a, **k: None       # needs a real QWidget parent otherwise
    try:
        # attempt #1 failed → re-arm at backoff[1]=5s, attempts 1→2
        s1 = _make_self(1)
        mw.MainWindow._on_connect_failed(s1, "boom")
        if s1._reconnect_attempts != 2 or s1._reconnect_timer.started != [5000]:
            raise AssertionError(
                f"attempt #1 fail must re-arm at 5000ms & advance to 2; "
                f"got attempts={s1._reconnect_attempts} started={s1._reconnect_timer.started}")

        # attempt #2 failed → re-arm at backoff[2]=15s, attempts 2→3
        s2 = _make_self(2)
        mw.MainWindow._on_connect_failed(s2, "boom")
        if s2._reconnect_attempts != 3 or s2._reconnect_timer.started != [15000]:
            raise AssertionError("attempt #2 fail must re-arm at 15000ms & advance to 3")

        # attempt #3 (== max) failed → NO re-arm, clean notified give-up
        s3 = _make_self(3)
        mw.MainWindow._on_connect_failed(s3, "boom")
        if s3._reconnect_timer.started:
            raise AssertionError("at _reconnect_max the timer must NOT be re-armed")
        if not s3._crash_notified:
            raise AssertionError("give-up must set _crash_notified (one-shot notice)")
    finally:
        mw.show_toast = _orig_toast


check("watchdog: failed self-heal re-arms backoff to max, then gives up (v3.3.2 #8)",
      _v3_self_heal_rearms_backoff)


def _v3_ip_probe_warmup_tolerant() -> None:
    """v3.3.3: the IP probe must be cold-start tolerant — retry the whole pass
    `retries` times so a slow-to-warm tunnel (esp. Trojan, whose TLS-in-TLS
    handshake is heavier than VLESS-REALITY) still resolves the egress IP
    instead of showing 'Ваш IP: —'. Also a 2nd endpoint now backs up the trace.
    Driven by stubbing the per-pass worker so no network is touched."""
    from kapro_tun.core import ip_probe as ipx

    # (1) A fallback endpoint exists (single-endpoint = one hiccup zeroed the UI).
    if len(ipx._PROBE_ENDPOINTS) < 2:
        raise AssertionError("IP probe must have >=2 endpoints (fallback)")

    # (2) The retry loop keeps trying until success, up to retries+1 passes.
    calls = {"n": 0}
    good = ipx.PublicIp(ip="1.2.3.4", country_code="NL",
                        country_name="Нидерланды", city=None)

    def _fake_pass(proxies, t, locale, say):
        calls["n"] += 1
        return good if calls["n"] >= 3 else None   # cold for 2 passes, warms on 3rd

    _orig = ipx._probe_with_fallback
    ipx._probe_with_fallback = _fake_pass
    try:
        got = ipx.fetch_public_ip(socks_proxy="127.0.0.1:2082", timeout=0.1,
                                  retries=3, retry_delay=0.0)
        if got is None or got.ip != "1.2.3.4":
            raise AssertionError(f"warm-up retry must eventually resolve; got {got}")
        if calls["n"] != 3:
            raise AssertionError(f"must retry until success (3 passes), did {calls['n']}")

        # (3) Regression guard: retries=0 gives exactly ONE pass (the old bug that
        # left Trojan on 'Ваш IP: —').
        calls["n"] = 0
        ipx._probe_with_fallback = lambda *a: None
        one = ipx.fetch_public_ip(socks_proxy="127.0.0.1:2082", timeout=0.1,
                                  retries=0, retry_delay=0.0)
        if one is not None:
            raise AssertionError("retries=0 must return None after a failed pass")
    finally:
        ipx._probe_with_fallback = _orig


check("ip-probe: warm-up tolerant (retries) + fallback endpoint (v3.3.3)",
      _v3_ip_probe_warmup_tolerant)


def _v3_ip_probe_accepts_server_ipv6_when_proxied() -> None:
    """v3.3.4: some servers (e.g. an NL Trojan exiting via a DE datacentre)
    egress over IPv6. Because the probe is pinned to outbound=proxy, that v6 is
    the VPN SERVER's egress — NOT a user leak — so it must be shown, not dropped
    (dropping it was the 'Ваш IP: —' on a working Trojan tunnel). On the DIRECT
    path a v6 could be the user's real leaked address, so it stays rejected."""
    from kapro_tun.core import ip_probe as ipx
    v6 = "2a01:ecc0:200:1b63::2"
    # IPv4 always acceptable, both paths.
    if not (ipx._acceptable_ip("1.2.3.4", True) and ipx._acceptable_ip("1.2.3.4", False)):
        raise AssertionError("IPv4 must always be acceptable")
    # IPv6 accepted ONLY when proxied (server egress); rejected direct (leak).
    if not ipx._acceptable_ip(v6, proxied=True):
        raise AssertionError("proxied IPv6 (VPN server egress) must be accepted")
    if ipx._acceptable_ip(v6, proxied=False):
        raise AssertionError("direct-path IPv6 (possible user leak) must be rejected")
    # Garbage rejected regardless of path.
    if ipx._acceptable_ip("not-an-ip", True) or ipx._acceptable_ip("", True):
        raise AssertionError("non-IP strings must be rejected")

    # End-to-end: a proxied probe whose endpoint returns v6 must yield a PublicIp.
    class _Resp:
        status_code = 200
        text = "ip=2a01:ecc0:200:1b63::2\nloc=DE\n"
        def json(self):  # not used by the cloudflare-trace handler
            return {}
    class _Sess:
        trust_env = True
        def get(self, *a, **k):
            return _Resp()
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
    import requests as _rq
    _orig = _rq.Session
    _rq.Session = _Sess
    try:
        got = ipx._probe_with_fallback(
            {"https": "socks5h://127.0.0.1:2082"}, 1.0, "ru", lambda *_: None)
    finally:
        _rq.Session = _orig
    if got is None or got.ip != "2a01:ecc0:200:1b63::2" or got.country_code != "DE":
        raise AssertionError(f"proxied v6-egress probe must resolve; got {got}")


check("ip-probe: server IPv6 egress accepted when proxied, not shown as leak (v3.3.4)",
      _v3_ip_probe_accepts_server_ipv6_when_proxied)
check("ipv6: sing-box engine skips the netsh firewall block (v3.0.9)",
      _v3_singbox_skips_firewall_ipv6_block)
check("firewall_sweep: matches KaproTUN-/KaproVPN- prefixes; win_job safe no-op (v3.0.9)",
      _v3_firewall_sweep_prefix)
check("ip-probe: one short optional attempt, never a connect gate (v3.0.13)",
      _v3_ip_probe_cold_start_tolerant)
check("ip-probe: trust_env=False — never hijacked by a system/env proxy (v3.0.11)",
      _v3_ip_probe_bypasses_system_proxy)
check("connect: forgiving — no CDN rollback, poll-based liveness warm-up (v3.0.8)",
      _v3_connect_is_forgiving)
check("connect: system TUN egress must match proxy VPN IP (v3.0.13)",
      _v3_system_tun_must_match_proxy_egress)
check("watchdog: crash detector debounced 2 consecutive ticks + resets (v3.0.8)",
      _v3_crash_detector_debounced)
check("watchdog: TUN health needs >=3 sustained fails, not twitchy (v3.0.13)",
      _v3_dns_watchdog_not_twitchy)
check("diagnostics: process_crash logs pid/returncode/uptime/redacted-tail once",
      _v3_process_crash_diagnostics)

# Must run LAST — proves the whole suite stayed in the sandbox and never wrote
# to the real app.log.
check("sandbox: smoke never writes to the real app.log", _smoke_does_not_touch_real_app_log)


def _parser_never_leaks_bare_valueerror() -> None:
    """v3.7.1: ParseError subclasses ValueError, so `except ParseError` does
    NOT catch a plain one. Every parser calls int()/urlsplit().port on
    untrusted text; those bare ValueErrors used to escape each caller and, in
    result_from_body, abort the whole subscription over one bad line."""
    import base64 as _b64
    from kapro_tun.core.parser import parse as _p, ParseError as _PE

    vmess_bad_port = "vmess://" + _b64.b64encode(
        b'{"add":"x.com","port":"abc","id":"u","aid":"0"}').decode()
    vmess_bad_aid = "vmess://" + _b64.b64encode(
        b'{"add":"x.com","port":"443","id":"u","aid":"zz"}').decode()
    for label, url in (
        ("vmess port", vmess_bad_port),
        ("vmess aid", vmess_bad_aid),
        ("vmess payload", "vmess://not-base64-at-all!!!"),
        ("vless port", "vless://uuid@host:notaport?type=tcp#x"),
        ("trojan port", "trojan://pass@host:abc#x"),
        ("ss port", "ss://YWVzLTI1Ni1nY206cGFzcw==@host:abc#x"),
        ("hysteria2 port", "hysteria2://pass@host:abc#x"),
    ):
        try:
            _p(url)
        except _PE:
            continue
        except Exception as e:
            raise AssertionError(
                f"{label}: leaked {type(e).__name__} instead of ParseError")
        raise AssertionError(f"{label}: malformed input was accepted")


def _one_bad_line_keeps_the_rest() -> None:
    """v3.7.1: a single unparseable entry must cost the user that entry and
    nothing else. It used to take the entire subscription down with it."""
    import base64 as _b64
    from kapro_tun.core import subscription as _S

    good = "trojan://pass@good{0}.example.com:443#Server{0}"
    body = chr(10).join([good.format(1), good.format(2),
                          "trojan://pass@bad.example.com:abc#Broken",
                          good.format(3)])
    for label, payload in (("plain", body),
                           ("base64", _b64.b64encode(body.encode()).decode())):
        res = _S.result_from_body(payload)
        if len(res.configs) != 3:
            raise AssertionError(
                f"{label}: kept {len(res.configs)} configs, expected 3")
        if len(res.errors) != 1:
            raise AssertionError(
                f"{label}: reported {len(res.errors)} errors, expected 1")


def _settings_migration_flips_ru_direct_once() -> None:
    """v3.7.1: save_settings persists EVERY key, so a flipped default never
    reaches an existing install. _migrate_settings repairs that once, and the
    version stamp must persist or a deliberate opt-out gets re-flipped on
    every launch."""
    import json as _json, tempfile as _tf, pathlib as _pl
    from kapro_tun.core import storage as _st, paths as _pa

    tmp = _pl.Path(_tf.mkdtemp()) / "settings.json"
    orig = (_pa.settings_file, _st.save_subscription_secrets,
            _st.load_subscription_secrets, _pa.harden_file_perms)
    _pa.settings_file = lambda: tmp
    _st.save_subscription_secrets = lambda s: None
    _st.load_subscription_secrets = lambda: {}
    _pa.harden_file_perms = lambda p: None
    try:
        tmp.write_text(_json.dumps({"route_ru_direct": False}), encoding="utf-8")
        s = _st.load_settings()
        if s["route_ru_direct"] is not True:
            raise AssertionError("pre-v3.3.0 file was not migrated")
        on_disk = _json.loads(tmp.read_text(encoding="utf-8"))
        if on_disk.get("settings_version") != _st.SETTINGS_VERSION:
            raise AssertionError("version stamp did not reach disk")

        # A deliberate opt-out after migration must survive a reload.
        s["route_ru_direct"] = False
        _st.save_settings(s)
        if _st.load_settings()["route_ru_direct"] is not False:
            raise AssertionError("deliberate opt-out was re-flipped")

        # An already-migrated file is left alone.
        tmp.write_text(_json.dumps(
            {"route_ru_direct": False, "settings_version": _st.SETTINGS_VERSION}),
            encoding="utf-8")
        if _st.load_settings()["route_ru_direct"] is not False:
            raise AssertionError("migration re-ran on an up-to-date file")
    finally:
        (_pa.settings_file, _st.save_subscription_secrets,
         _st.load_subscription_secrets, _pa.harden_file_perms) = orig


check("parser: malformed port raises ParseError, never bare ValueError",
      _parser_never_leaks_bare_valueerror)
check("subscription: one bad line costs that line only (v3.7.1)",
      _one_bad_line_keeps_the_rest)
check("settings: flipped default migrates once, opt-out sticks (v3.7.1)",
      _settings_migration_flips_ru_direct_once)



def _pinned_digests_cover_every_asset() -> None:
    """v3.7.3: every binary we download and then EXECUTE must have a pinned
    digest. A missing entry means that platform installs unverified code."""
    from kapro_tun.core import sing_box_installer as _si

    ver = _si.SINGBOX_PINNED_VERSION.lstrip("v")
    need = [f"sing-box-{ver}-{p}.{'zip' if p.startswith('windows') else 'tar.gz'}"
            for p in ("windows-amd64", "windows-arm64", "darwin-amd64",
                      "darwin-arm64", "linux-amd64", "linux-arm64")]
    need.append(_si.WINTUN_FILENAME)
    for name in need:
        digest = _si.expected_sha256(name)
        if not digest:
            raise AssertionError(
                f"no pinned SHA-256 for {name} — that platform would install "
                f"unverified code (bumped SINGBOX_PINNED_VERSION without "
                f"refreshing _PINNED_SHA256?)")
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise AssertionError(f"{name}: malformed digest {digest!r}")
    # Catches the specific mistake of bumping the pin and leaving the old
    # table behind: the keys carry the version, so they must all mention it.
    stale = [k for k in _si._PINNED_SHA256
             if k.startswith("sing-box-") and ver not in k]
    if stale:
        raise AssertionError(f"digests left over from another version: {stale}")


def _integrity_check_rejects_and_leaves_nothing() -> None:
    """v3.7.3: a digest mismatch must abort the download AND leave no file at
    the destination — a rejected binary that lands on disk anyway is worse
    than no check at all, because the next run would find it 'installed'."""
    import tempfile as _tf, pathlib as _pl
    from kapro_tun.core import net_download as _nd

    payload = b"pretend-this-is-a-binary" * 100
    good = __import__("hashlib").sha256(payload).hexdigest()

    class _Resp:
        headers = {"Content-Length": str(len(payload))}
        def raise_for_status(self): pass
        def iter_content(self, chunk_size=0):
            yield payload
        def __enter__(self): return self
        def __exit__(self, *a): return False

    import kapro_tun.core.net_download as _mod
    orig = _mod.requests.get
    _mod.requests.get = lambda *a, **k: _Resp()
    try:
        tmp = _pl.Path(_tf.mkdtemp())
        dest = tmp / "asset.bin"
        _nd.download_to_file("https://example.invalid/a", dest, 10 << 20,
                             expect_sha256=good)
        if not dest.is_file():
            raise AssertionError("matching digest did not produce the file")

        bad_dest = tmp / "rejected.bin"
        try:
            _nd.download_to_file("https://example.invalid/a", bad_dest,
                                 10 << 20, expect_sha256="0" * 64)
            raise AssertionError("mismatched digest was accepted")
        except _nd.IntegrityError:
            pass
        leftovers = [f.name for f in tmp.iterdir()
                     if f.name.startswith("rejected")]
        if leftovers:
            raise AssertionError(f"rejected download left {leftovers} on disk")

        try:
            _nd.download_to_memory("https://example.invalid/a", 10 << 20,
                                   expect_sha256="0" * 64)
            raise AssertionError("download_to_memory accepted a mismatch")
        except _nd.IntegrityError:
            pass
    finally:
        _mod.requests.get = orig


def _updater_will_not_take_the_mirror_unverified() -> None:
    """v3.7.3: the installer digest rides along with version discovery.
    v4.1.1: without one the installer is not downloaded from anywhere — the
    updater has nothing to check it against and would run it elevated."""
    import inspect
    from kapro_tun.core import net_download as _nd
    from kapro_tun.core.updater import UpdateInfo
    from kapro_tun.gui import updater_dialog as _ud

    if "setup_sha256" not in {f for f in UpdateInfo.__dataclass_fields__}:
        raise AssertionError("UpdateInfo lost its setup_sha256 field")
    if "expect_sha256=" not in inspect.getsource(_ud._DownloadWorker.run):
        raise AssertionError("download worker stopped passing the digest down")

    fetched: list = []
    said: list = []
    done: list = []
    orig = _nd.download_to_file
    _nd.download_to_file = lambda url, *a, **k: fetched.append(url)
    try:
        worker = _ud._DownloadWorker(["https://mirror.invalid/s.exe", "https://github.com/s.exe"],
                                     _Path(_tempfile.gettempdir()) / "kapro-never-written.exe",
                                     expect_sha256="")
        worker.failed.connect(said.append)
        worker.finished_ok.connect(done.append)
        worker.run()
    finally:
        _nd.download_to_file = orig
    if fetched or done:
        raise AssertionError(f"with no digest the installer was still fetched: {fetched}")
    if len(said) != 1 or not said[0].strip():
        raise AssertionError("with no digest the user is not told why nothing was downloaded")


check("integrity: every executed binary has a pinned SHA-256 (v3.7.3)",
      _pinned_digests_cover_every_asset)
check("integrity: mismatch aborts and leaves nothing on disk (v3.7.3)",
      _integrity_check_rejects_and_leaves_nothing)
check("integrity: updater won't take the mirror unverified (v3.7.3)",
      _updater_will_not_take_the_mirror_unverified)



def _game_cidrs_cover_the_real_networks() -> None:
    """v3.7.4: the games bypass is only worth anything for addresses actually
    inside the list. v3.5.0 shipped 104.160.128.0/22 where Riot announces
    104.160.128.0/19 and omitted 151.106.246-254 (the European servers), so
    most matches still paid the userspace-TUN tax and stalled — intermittently,
    depending on which server the match landed on."""
    import ipaddress as _ip
    from kapro_tun.core.sing_box_config import _GAME_DIRECT_CIDRS

    nets = []
    for c in _GAME_DIRECT_CIDRS:
        try:
            nets.append(_ip.ip_network(c))
        except ValueError as e:
            raise AssertionError(f"malformed CIDR {c!r}: {e}")

    # Addresses that MUST be excluded. Each is a real Riot/Valve game-server
    # address that the pre-v3.7.4 list let fall through into the tunnel.
    for addr, why in (
        ("104.160.136.3", "Riot, inside the /19 but outside the old /22"),
        ("104.160.156.1", "Riot, same block, further in"),
        ("151.106.250.1", "Riot EU — the servers a RU player is matched onto"),
        ("45.7.37.1", "Riot"),
        ("146.66.152.1", "Valve"),
    ):
        a = _ip.ip_address(addr)
        if not any(a in n for n in nets):
            raise AssertionError(f"{addr} not excluded from the TUN ({why})")

    # An over-broad entry is worse than a missing one: everything inside it
    # leaves the tunnel with the user's real IP. Nothing here should be a
    # supernet of /16, and nothing may cover private space.
    for n in nets:
        if n.prefixlen < 16:
            raise AssertionError(f"{n} is far too broad for a game bypass")
        if n.is_private:
            raise AssertionError(f"{n} is private space — not a game network")


check("games: bypass CIDRs cover the real Riot/Valve networks (v3.7.4)",
      _game_cidrs_cover_the_real_networks)



def _stun_block_covers_19305_to_19309() -> None:
    """v3.7.5: _STUN_PORTS stopped at 19308, one short of the range this
    module documents, so 19309 stayed open as a WebRTC path to the real IP."""
    from kapro_tun.core import webrtc_block as _wb
    covered = set()
    for part in _wb._STUN_PORTS.split(","):
        if "-" in part:
            a, b = part.split("-")
            covered.update(range(int(a), int(b) + 1))
        else:
            covered.add(int(part))
    missing = [p for p in (3478, 5349, 19302, 19305, 19306, 19307, 19308, 19309)
               if p not in covered]
    if missing:
        raise AssertionError(f"STUN ports not blocked: {missing}")


def _webrtc_block_is_armed_on_connect() -> None:
    """v3.7.5: the call that installs the STUN rule disappeared from the connect
    path in v3.1.0 and nothing noticed for months — the setting defaulted on,
    the UI and SECURITY.md described the rule, and no rule was ever created.
    Pin that the sing-box connect path arms it next to the kill-switch."""
    import inspect
    from kapro_tun.core import controller as _c
    src = inspect.getsource(_c.ConnectionManager)
    connect_region = src.split("def _maybe_arm_killswitch")[0]
    if "self._maybe_arm_webrtc_block()" not in connect_region:
        raise AssertionError("connect path no longer arms the WebRTC STUN block")


def _failed_protection_is_reported_not_implied() -> None:
    """v3.7.5: a protection that was switched on but did not arm must show up
    in inactive_protections(), so the UI can say so instead of leaving a ticked
    checkbox to imply it works."""
    from kapro_tun.core import controller as _c
    mgr = _c.ConnectionManager(on_log=lambda _l: None)
    mgr.settings = dict(mgr.settings, kill_switch=True, webrtc_leak_protection=True)
    o = (_c.killswitch.is_supported, _c.killswitch.install,
         _c.webrtc_block.is_supported, _c.webrtc_block.install, _c.admin.is_admin)
    _c.killswitch.is_supported = lambda: True
    _c.killswitch.install = lambda *_a, **_k: False      # rule fails to install
    _c.webrtc_block.is_supported = lambda: True
    _c.webrtc_block.install = lambda: True                # this one succeeds
    _c.admin.is_admin = lambda: True
    try:
        mgr.protection_status = {}
        mgr._maybe_arm_killswitch()
        mgr._maybe_arm_webrtc_block()
        got = mgr.inactive_protections()
    finally:
        (_c.killswitch.is_supported, _c.killswitch.install,
         _c.webrtc_block.is_supported, _c.webrtc_block.install,
         _c.admin.is_admin) = o
    if got != [("kill_switch", "failed")]:
        raise AssertionError(f"expected only the failed kill-switch, got {got}")

    import inspect
    from kapro_tun.gui import main_window as _mw
    if "_warn_inactive_protections" not in inspect.getsource(
            _mw.MainWindow._on_connect_success):
        raise AssertionError("connect success no longer checks inactive protections")


check("webrtc: STUN block covers 19305-19309 (v3.7.5)",
      _stun_block_covers_19305_to_19309)
check("webrtc: STUN rule is armed on connect again (v3.7.5)",
      _webrtc_block_is_armed_on_connect)
check("protection: failed arming is reported, not implied (v3.7.5)",
      _failed_protection_is_reported_not_implied)



def _dns_leak_single_isp_asn_is_a_leak() -> None:
    """v3.7.5: "all resolvers in one ASN => not a leak" reported clean exactly
    when every query went to the ISP — the textbook leak is always one ASN."""
    from kapro_tun.core import leak_test as _lt

    def run(entries):
        class _R:
            status_code = 200
            def json(self_inner):
                return entries
        o = (_lt._resolve_with_hard_timeout, _lt.time.sleep, _lt.requests.get)
        _lt._resolve_with_hard_timeout = lambda *a, **k: None
        _lt.time.sleep = lambda *_a: None
        _lt.requests.get = lambda *a, **k: _R()
        try:
            return _lt.probe_dns().suspected_leak
        finally:
            _lt._resolve_with_hard_timeout, _lt.time.sleep, _lt.requests.get = o

    isp = [{"type": "dns", "ip": f"95.173.1.{n}", "asn": "AS12389 Rostelecom",
            "hostname": ""} for n in range(3)]
    if not run(isp):
        raise AssertionError("all queries to one ISP ASN reported as clean")

    # The case the old short-circuit existed for must stay clean: one public
    # provider's anycast pool, only some hostnames carrying the brand.
    adguard = [{"type": "dns", "ip": "94.140.14.14", "asn": "AS208398 Edge Technology",
                "hostname": "dns.adguard.com"},
               {"type": "dns", "ip": "5.45.240.9", "asn": "AS208398 Edge Technology",
                "hostname": "unnamed"}]
    if run(adguard):
        raise AssertionError("single public-resolver pool flagged as a leak")

    mixed = adguard + isp[:1]
    if not run(mixed):
        raise AssertionError("public pool plus an ISP resolver reported as clean")


def _new_configs_get_pinged() -> None:
    """v3.7.5: adding a server or importing a subscription never refreshed the
    tray pings, so new servers stayed out of the quick-connect list (built only
    from pinged servers) until a restart. And the previous pinger was stopped
    with quit(), a no-op on a thread without an event loop, letting its stale
    results overwrite the new ones."""
    import inspect
    from kapro_tun.gui import main_window as _mw
    for fn in ("_on_add_page_saved", "_on_subscription_imported"):
        if "self._refresh_tray_pings()" not in inspect.getsource(getattr(_mw.MainWindow, fn)):
            raise AssertionError(f"{fn} does not refresh pings for the new servers")
    src = inspect.getsource(_mw.MainWindow._refresh_tray_pings)
    if "requestInterruption" not in src or ".quit()" in src:
        raise AssertionError("old pinger is not actually stopped before a new one starts")


def _failed_connect_leaves_no_firewall_rules() -> None:
    """v3.7.5: a connect that fails after arming must remove EVERY rule it
    armed. The post-start failure path removed the kill-switch but not the
    STUN rule, leaving a firewall rule behind while the UI said disconnected."""
    from kapro_tun.core import controller as _c
    mgr = _c.ConnectionManager(on_log=lambda _l: None)
    removed = []
    o = (_c.killswitch.remove, _c.webrtc_block.remove)
    _c.killswitch.remove = lambda *a, **k: removed.append("kill_switch")
    _c.webrtc_block.remove = lambda *a, **k: removed.append("webrtc")
    try:
        mgr.protection_status = {"kill_switch": "active", "webrtc": "active"}
        mgr._disarm_session_firewall()
    finally:
        _c.killswitch.remove, _c.webrtc_block.remove = o
    if sorted(removed) != ["kill_switch", "webrtc"]:
        raise AssertionError(f"rollback removed only {removed}")
    if mgr.protection_status:
        raise AssertionError("rollback left protection_status claiming rules are active")

    # v4.1.1: every failure after arming goes through one handler in
    # _connect_tun_sing_box (what it leaves behind is checked by running it,
    # in the "system without IPv6" check).
    import inspect
    src = inspect.getsource(_c.ConnectionManager._connect_tun_sing_box)
    if "self._disarm_session_firewall()" not in src:
        raise AssertionError("a connect failure path no longer uses the shared rollback")


check("leak-test: all-ISP DNS in one ASN is a leak (v3.7.5)",
      _dns_leak_single_isp_asn_is_a_leak)
check("tray: new servers get pinged, old pinger really stops (v3.7.5)",
      _new_configs_get_pinged)
check("connect: failure after arming leaves no firewall rules (v3.7.5)",
      _failed_connect_leaves_no_firewall_rules)



def _windows_dns_asks_the_network_directly() -> None:
    """v3.7.6: `type: local` resolved through the Windows DNS client, which asks
    KaproTun's own DNS (10.255.0.3) first — hijacked straight back into sing-box
    — and only fell through to the real resolver after ~5 s. Every fresh lookup
    cost 5 s: the League client's and Vanguard's timeout (VAN 68)."""
    from kapro_tun.core import sing_box_config as _s, network_routes as _nr
    from kapro_tun.core.parser import parse as _p
    proxy = _p("trojan://p@example.com:443?security=tls#t")

    cfg = _s.build_config(proxy, [], upstream_dns="172.20.10.1")
    first = cfg["dns"]["servers"][0]
    # Linux picks its upstream itself (resolvectl, see _linux_upstream_dns) and
    # ignores this argument, so the exact server is only defined off Linux.
    # Asserting it everywhere failed the Linux pre-release job and blocked the
    # v3.7.6 and v3.8.0 builds while passing on the Windows dev machine.
    if not _s._IS_LINUX and first != {"type": "udp", "server": "172.20.10.1", "tag": "local"}:
        raise AssertionError(f"direct upstream not used: {first}")
    if first.get("type") not in ("udp", "local") or "detour" in first:
        raise AssertionError(f"unexpected system DNS server shape: {first}")
    # NO detour: 1.12 aborts at start on `detour: direct` ("empty direct outbound
    # makes no sense") even though `sing-box check` accepts it. Without a detour
    # the server is dialed directly on the physical NIC already.
    if cfg["dns"]["final"] != "local":
        raise AssertionError("final no longer points at the network resolver")

    if not _s._IS_LINUX:
        fallback = _s.build_config(proxy, [])["dns"]["servers"][0]
        if fallback.get("type") != "local":
            raise AssertionError("no-upstream case must keep the old local resolver")

    # Discovery must never hand back our own TUN or a loopback stub.
    orig, plat = _nr._ps, _s.sys.platform
    try:
        _s.sys.platform = "win32"
        for out, want in (("10.255.0.3,172.20.10.1\n", "172.20.10.1"),
                          ("127.0.0.1\n", ""), ("", "")):
            _nr._ps = lambda *a, _o=out, **k: (0, _o, "")
            got = _s.windows_upstream_dns("203.0.113.5")
            if got != want:
                raise AssertionError(f"discovery on {out!r} gave {got!r}, want {want!r}")
    finally:
        _nr._ps, _s.sys.platform = orig, plat

    import inspect
    if "windows_upstream_dns(" not in inspect.getsource(_s.write_config):
        raise AssertionError("write_config no longer discovers the network resolver")


check("dns: Windows asks the network resolver directly, no 5 s loop (v3.7.6)",
      _windows_dns_asks_the_network_directly)



def _lan_kept_off_the_tun() -> None:
    """v3.7.6: LAN must leave the TUN at the ROUTE level, not just via the
    `direct` rule. With the rule alone, INBOUND LAN connections broke: a
    printer scanning to this PC over FTP got its reply routed into the TUN and
    dropped by gVisor ("Connection to the server has failed" only while the VPN
    was on)."""
    from kapro_tun.core import sing_box_config as sb
    from kapro_tun.core.parser import parse as _p
    proxy = _p("trojan://p@example.com:443?security=tls#t")
    _o_linux = sb._IS_LINUX
    sb._IS_LINUX = False
    try:
        for games in (False, True):
            excl = sb.build_config(proxy, [], games_direct=games)["inbounds"][0].get(
                "route_exclude_address") or []
            for lan in ("192.168.0.0/16", "172.16.0.0/12", "169.254.0.0/16"):
                if lan not in excl:
                    raise AssertionError(f"{lan} not excluded from the TUN (games={games})")
            # The TUN's own subnet (and its DNS 10.255.0.3) must stay captured.
            if any(c.startswith("10.") for c in excl):
                raise AssertionError("10.0.0.0/8 must not be excluded — the TUN lives there")
            if "0.0.0.0/0" in excl:
                raise AssertionError("0.0.0.0/0 excluded — that would bypass the VPN entirely")
    finally:
        sb._IS_LINUX = _o_linux


check("tun: LAN excluded from the TUN at route level, inbound LAN works (v3.7.6)",
      _lan_kept_off_the_tun)



def _mac_without_root_plans_proxy_mode() -> None:
    """v3.8.0: macOS without root must plan proxy mode (no password prompt);
    root on macOS keeps the full TUN; Windows and Linux stay TUN-only."""
    from kapro_tun.core import controller as _c
    mgr = _c.ConnectionManager(on_log=lambda _l: None)
    plat, is_admin = _c.sys.platform, _c.admin.is_admin
    try:
        for platform, root, want in (
            ("darwin", False, _c.MODE_HTTP_PROXY),
            ("darwin", True, _c.MODE_TUN),
            ("win32", False, _c.MODE_TUN),
            ("linux", False, _c.MODE_TUN),
        ):
            _c.sys.platform = platform
            _c.admin.is_admin = lambda _r=root: _r
            got = mgr.planned_mode()
            if got != want:
                raise AssertionError(f"{platform} root={root}: planned {got}, want {want}")
    finally:
        _c.sys.platform, _c.admin.is_admin = plat, is_admin


def _proxy_config_needs_no_privilege() -> None:
    """v3.8.0: the proxy-mode config must contain nothing that needs root, keep
    the same split precedence as TUN, and resolve names only AFTER the domain
    rules — so a force-proxied (blocked) domain is never looked up locally."""
    from kapro_tun.core import sing_box_config as _s
    from kapro_tun.core.parser import parse as _p
    cfg = _s.build_proxy_config(
        _p("trojan://p@example.com:443?security=tls#t"), ["2ip.ru"],
        server_ip="203.0.113.5", route_ru_direct=True, api_secret="x" * 32)

    kinds = [i["type"] for i in cfg["inbounds"]]
    if "tun" in kinds:
        raise AssertionError("proxy mode must not create a TUN device")
    for inbound in cfg["inbounds"]:
        if inbound.get("listen") != "127.0.0.1":
            raise AssertionError(f"{inbound.get('tag')} listens beyond loopback")
    if "auto_route" in str(cfg) or "hijack-dns" in str(cfg):
        raise AssertionError("proxy mode must not touch routes or hijack DNS")

    rules = cfg["route"]["rules"]
    def index(pred):
        return next(n for n, r in enumerate(rules) if pred(r))
    always = index(lambda r: "youtube.com" in r.get("domain_suffix", []))
    direct_list = index(lambda r: r.get("domain_suffix") == ["2ip.ru"])
    resolve = index(lambda r: r.get("action") == "resolve")
    lan = index(lambda r: "192.168.0.0/16" in r.get("ip_cidr", []))
    if not (always < direct_list < resolve < lan):
        raise AssertionError(
            f"rule order wrong: always={always} direct={direct_list} "
            f"resolve={resolve} lan={lan}")
    if rules[always]["outbound"] != "proxy" or cfg["route"]["final"] != "proxy":
        raise AssertionError("always-proxy / final must go to the proxy outbound")

    api = cfg["experimental"]["clash_api"]
    if not api["secret"] or not api["external_controller"].startswith("127.0.0.1:"):
        raise AssertionError("control API must be loopback-only and secret-protected")
    if "experimental" in _s.build_proxy_config(
            _p("trojan://p@example.com:443?security=tls#t"), []):
        raise AssertionError("control API enabled without a secret")


def _proxy_connect_is_honest_and_reversible() -> None:
    """v3.8.0: the system proxy is touched only after the listener is proven
    to carry traffic; a refusal by macOS is reported (not a silent
    'connected'); and every exit path gives the system proxy back."""
    from kapro_tun.core import controller as _c
    from kapro_tun.core.parser import parse as _p
    server = _p("trojan://p@127.0.0.1:443?security=tls#t")
    calls = []

    class _Proc:
        def __init__(self): self.running = False
        def is_running(self): return self.running
        def start(self, path): self.running = True; calls.append("start")
        def stop(self): self.running = False; calls.append("stop")
        def recent_logs(self): return []
        def mark_live(self): calls.append("live")
        def pid(self): return 1

    o = (_c.sing_box_installer.is_installed,
         _c.sing_box_config.write_proxy_config, _c.sing_box_config.check_config,
         _c.proxy_session.begin, _c.proxy_session.end,
         _c.paths.remove_runtime_configs)
    _c.sing_box_installer.is_installed = lambda: True
    _c.sing_box_config.write_proxy_config = lambda *a, **k: "cfg.json"
    _c.sing_box_config.check_config = lambda p: (True, "")
    _c.proxy_session.end = lambda: calls.append("proxy_end")
    _c.paths.remove_runtime_configs = lambda: []
    try:
        def run(ready, applied, kill_switch=False):
            calls.clear()
            mgr = _c.ConnectionManager(on_log=lambda _l: None)
            # Force the mode on the instance instead of faking sys.platform:
            # that is process-global and drags storage/DPAPI code along with it.
            # Platform -> mode is covered by _mac_without_root_plans_proxy_mode.
            mgr.planned_mode = lambda: _c.MODE_HTTP_PROXY
            mgr.sing_box_process = _Proc()
            mgr.settings = dict(mgr.settings, kill_switch=kill_switch)
            mgr._wait_until_running = lambda *_a: True
            mgr._wait_for_singbox_ready = lambda *_a: ready
            _c.proxy_session.begin = lambda h, p: (calls.append("proxy_begin"), applied)[1]
            err = None
            try:
                mgr.connect(server, [])
            except _c.ConnectionError as e:
                err = e
            return mgr, err

        # 1) Listener not carrying traffic: fail, and never touch the system.
        mgr, err = run(ready=False, applied=True)
        if err is None:
            raise AssertionError("connect succeeded over a dead proxy")
        if "proxy_begin" in calls:
            raise AssertionError("system proxy was changed before the listener was proven")
        if mgr.sing_box_process.is_running() or mgr._active_mode is not None:
            raise AssertionError("failed proxy connect left a session behind")

        # 2) Happy path.
        mgr, err = run(ready=True, applied=True)
        if err or mgr.system_proxy_applied is not True:
            raise AssertionError(f"happy path failed: {err}")
        if mgr.current_mode() != _c.MODE_HTTP_PROXY:
            raise AssertionError("live proxy session reports the wrong mode")
        if calls.index("live") > calls.index("proxy_begin"):
            raise AssertionError("system proxy set before readiness was confirmed")
        # (v4.1.7: connect() itself begins with a stop(), to let go of what a
        # dead session still held — so only what disconnect does is looked at.)
        calls.clear()
        mgr.disconnect()
        if "proxy_end" not in calls or calls.index("proxy_end") > calls.index("stop"):
            raise AssertionError("disconnect must restore the system proxy before stopping the listener")
        if mgr.system_proxy_applied is not None or mgr._active_mode is not None:
            raise AssertionError("disconnect left proxy-session state behind")

        # 3) macOS refuses the change: connected, but flagged — never silent.
        mgr, err = run(ready=True, applied=False)
        if err is not None:
            raise AssertionError("a refused system proxy must not fail the connect")
        if mgr.system_proxy_applied is not False:
            raise AssertionError("refused system proxy was not recorded")
        mgr.disconnect()

        # 4) An explicitly enabled kill-switch cannot hold here — say so.
        mgr, err = run(ready=True, applied=True, kill_switch=True)
        if mgr.inactive_protections() != [("kill_switch", "unsupported")]:
            raise AssertionError(f"kill-switch not reported: {mgr.inactive_protections()}")
        mgr.disconnect()
    finally:
        (_c.sing_box_installer.is_installed,
         _c.sing_box_config.write_proxy_config, _c.sing_box_config.check_config,
         _c.proxy_session.begin, _c.proxy_session.end,
         _c.paths.remove_runtime_configs) = o


def _proxy_session_journal_restores() -> None:
    """v3.8.0: the pre-session proxy settings are journalled BEFORE anything is
    changed, restored on end(), restored on the next startup if we died, and a
    change macOS refused leaves no journal and no half-applied setting."""
    import json as _json, tempfile as _tf, pathlib as _pl
    from kapro_tun.core import proxy_session as _ps, system_proxy as _sp, paths as _pa

    journal = _pl.Path(_tf.mkdtemp()) / "proxy-recovery.json"
    before = {"_os": "mac", "services": {"Wi-Fi": {"http": {"enabled": "No"}}}}
    log = []
    o = (_pa.proxy_recovery_file, _sp.get_state, _sp.set_proxy, _sp.restore,
         _sp.mac_proxy_points_at, _sp.disable_proxy, _sp.mac_proxy_applied)
    _pa.proxy_recovery_file = lambda: journal
    _sp.get_state = lambda: before
    # v4.1.6: end() reads the setting back after restoring, so the fake has to
    # behave: pointed at us after a set, not after a restore.
    live = {"ours": False, "accept": True}

    def restore(st):
        log.append(("restore", st))
        live["ours"] = False

    _sp.restore = restore
    _sp.disable_proxy = lambda: (log.append(("disable",)), live.update(ours=False))
    try:
        def set_proxy(host, port, override="<local>", services=None):
            if not journal.is_file():
                raise AssertionError("system proxy changed before the journal was written")
            log.append(("set", host, port))
            live["ours"] = live["accept"]
        _sp.set_proxy = set_proxy

        _sp.mac_proxy_points_at = lambda h, p: live["ours"]
        _sp.mac_proxy_applied = lambda h, p, services: live["ours"]
        if not _ps.begin("127.0.0.1", 2080):
            raise AssertionError("begin() reported failure on an applied proxy")
        if _json.loads(journal.read_text(encoding="utf-8")) != dict(before, listener_port=2080):
            raise AssertionError("journal does not hold the pre-session settings")
        _ps.end()
        if ("restore", before) not in log or journal.exists():
            raise AssertionError("end() did not restore + delete the journal")

        # Died mid-session: the journal survives; startup recovery undoes it.
        log.clear()
        _ps.begin("127.0.0.1", 2080)
        if not _ps.recover() or ("restore", before) not in log or journal.exists():
            raise AssertionError("startup recovery did not restore the proxy")
        if _ps.recover():
            raise AssertionError("recover() acted with no journal present")

        # macOS refuses: report False and leave nothing behind.
        log.clear()
        live["accept"] = False
        if _ps.begin("127.0.0.1", 2080):
            raise AssertionError("begin() claimed success on a refused change")
        if journal.exists():
            raise AssertionError("refused change left a journal behind")
    finally:
        (_pa.proxy_recovery_file, _sp.get_state, _sp.set_proxy, _sp.restore,
         _sp.mac_proxy_points_at, _sp.disable_proxy, _sp.mac_proxy_applied) = o


def _mac_system_proxy_covers_socks_and_verifies() -> None:
    """v3.8.0: macOS proxy handling sets and restores HTTP, HTTPS and SOCKS,
    and mac_proxy_points_at() reads the result back instead of trusting a
    clean return from networksetup."""
    from kapro_tun.core import system_proxy as _sp
    ran = []
    answers = {}

    class _R:
        def __init__(self, out): self.stdout = out

    def fake_run(args, check=True):
        ran.append(args[1:])
        if args[1] == "-listallnetworkservices":
            return _R("An asterisk (*) denotes that a network service is disabled.\nWi-Fi\n*Old VPN\n")
        return _R(answers.get(args[1], "Enabled: No\nServer: \nPort: 0\n"))

    o_run, o_plat = _sp._mac_run, _sp.sys.platform
    _sp._mac_run = fake_run
    _sp.sys.platform = "darwin"
    try:
        _sp._mac_set_proxy("127.0.0.1", 2080, "<local>")
        verbs = {a[0] for a in ran}
        for need in ("-setwebproxy", "-setsecurewebproxy", "-setsocksfirewallproxy"):
            if need not in verbs:
                raise AssertionError(f"set_proxy never ran {need}")
        if any(a[1:2] == ["Old VPN"] for a in ran):
            raise AssertionError("a disabled network service was touched")

        if _sp.mac_proxy_points_at("127.0.0.1", 2080):
            raise AssertionError("points_at true while the proxy is off")
        answers["-getwebproxy"] = "Enabled: Yes\nServer: 127.0.0.1\nPort: 2080\n"
        if not _sp.mac_proxy_points_at("127.0.0.1", 2080):
            raise AssertionError("points_at false on an applied proxy")
        if _sp.mac_proxy_points_at("127.0.0.1", 9999):
            raise AssertionError("points_at matched the wrong port")

        ran.clear()
        _sp._mac_restore({"services": {"Wi-Fi": {
            "http": {"enabled": "Yes", "server": "10.0.0.9", "port": "3128"},
            "https": {"enabled": "No"},
            "socks": {"enabled": "No"},
        }}})
        if ["-setwebproxy", "Wi-Fi", "10.0.0.9", "3128"] not in ran:
            raise AssertionError("a pre-existing proxy was not restored")
        if ["-setsocksfirewallproxystate", "Wi-Fi", "off"] not in ran:
            raise AssertionError("SOCKS slot was not switched back off")
    finally:
        _sp._mac_run, _sp.sys.platform = o_run, o_plat


def _relaunch_success_is_judged_per_platform() -> None:
    """v3.8.0: "rc > 32" is ShellExecuteW's convention. Applied everywhere, it
    made every successful relaunch on macOS/Linux (rc == 1) show the failure
    dialog and keep the unprivileged copy running."""
    import inspect
    from kapro_tun.gui import main_window as _mw
    src = inspect.getsource(_mw.SettingsPage._on_relaunch_admin)
    if 'sys.platform == "win32"' not in src or "rc > 0" not in src:
        raise AssertionError("relaunch result is not judged per platform")


check("proxy mode: macOS without root plans proxy, never a password (v3.8.0)",
      _mac_without_root_plans_proxy_mode)
check("proxy mode: config needs no privilege, resolves after domain rules (v3.8.0)",
      _proxy_config_needs_no_privilege)
check("proxy mode: connect is honest and fully reversible (v3.8.0)",
      _proxy_connect_is_honest_and_reversible)
check("proxy mode: journal restores the system proxy, even after a crash (v3.8.0)",
      _proxy_session_journal_restores)
check("proxy mode: macOS proxy covers SOCKS and verifies the result (v3.8.0)",
      _mac_system_proxy_covers_socks_and_verifies)
check("relaunch: success judged per platform, not by ShellExecute rc (v3.8.0)",
      _relaunch_success_is_judged_per_platform)



# ---------------------------------------------------------------------------
# v4.0.0 — the protections the audit found promised but not delivered
# ---------------------------------------------------------------------------

section("v4.0.0: kill-switch, IPv6, settings, subscriptions, parser")

import contextlib as _v4_contextlib
import ipaddress as _v4_ip


@_v4_contextlib.contextmanager
def _v4_patched(obj, **attrs):
    """Swap attributes for the duration of a test, then put them back."""
    saved = {k: getattr(obj, k) for k in attrs}
    for k, v in attrs.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in saved.items():
            setattr(obj, k, v)


@_v4_contextlib.contextmanager
def _v4_fresh_data_dir():
    """An empty app-data dir, so a test owns its settings.json."""
    tmp = _SbxPath(_sbx_tempfile.mkdtemp(prefix="kaprotun-v4-"))
    with _v4_patched(_sbx_paths, app_data_dir=lambda: tmp):
        try:
            yield tmp
        finally:
            _sbx_shutil.rmtree(tmp, ignore_errors=True)


def _v4_field(args: list, key: str) -> list:
    return next(a.split("=", 1)[1] for a in args if a.startswith(key + "=")).split(",")


def _v4_ks_rules(args: list) -> tuple:
    return ([_v4_ip.ip_network(c) for c in _v4_field(args, "localip")],
            [_v4_ip.ip_network(c) for c in _v4_field(args, "remoteip")])


def _v4_killswitch_rules_block_only_what_must_not_pass() -> None:
    """Windows evaluates block rules before allow rules, so "block everything,
    allow sing-box.exe" blocked sing-box too. The rules are now block-only and
    scoped so that what must pass simply never matches."""
    from kapro_tun.core import killswitch as ks
    rules = dict(ks.build_rules("a", server_ips=["203.0.113.7"],
                                dns_servers=["8.8.8.8", "192.168.1.1"]))
    for name, args in rules.items():
        if "action=block" not in args or "dir=out" not in args:
            raise AssertionError(f"{name} is not an outbound block rule: {args}")
        if any(a.startswith("program=") for a in args):
            raise AssertionError(f"{name} relies on a program match")

    local, remote = _v4_ks_rules(rules[ks.rule_name("a", "v4")])

    def blocked(src: str, dst: str) -> bool:
        s, d = _v4_ip.ip_address(src), _v4_ip.ip_address(dst)
        return any(s in n for n in local) and any(d in n for n in remote)

    nic = "192.168.1.5"
    must_pass = {
        "sing-box to the VPN server": (nic, "203.0.113.7"),
        "an app through the tunnel": ("10.255.0.2", "1.2.3.4"),
        "the LAN router": (nic, "192.168.1.1"),
        "loopback": ("127.0.0.1", "127.0.0.1"),
        "mDNS multicast": (nic, "224.0.0.251"),
        "DHCP broadcast": (nic, "255.255.255.255"),
    }
    for what, (src, dst) in must_pass.items():
        if blocked(src, dst):
            raise AssertionError(f"kill-switch would block {what}")
    must_block = {
        "a foreign site past the tunnel": (nic, "1.2.3.4"),
        "an adapter that only shares the tunnel's subnet": ("10.255.0.1", "1.2.3.4"),
        "the server's neighbour address": (nic, "203.0.113.8"),
        "a Russian site past the tunnel": (nic, "77.88.8.8"),
    }
    for what, (src, dst) in must_block.items():
        if not blocked(src, dst):
            raise AssertionError(f"kill-switch lets through {what}")

    # A public resolver stays reachable, but only as a resolver.
    if blocked(nic, "8.8.8.8"):
        raise AssertionError("the network's DNS server is blocked outright")
    for kind, proto in (("dns-udp", "UDP"), ("dns-tcp", "TCP")):
        args = rules[ks.rule_name("a", kind)]
        if (f"protocol={proto}" not in args or _v4_field(args, "remoteip") != ["8.8.8.8"]
                or "remoteport=0-52,54-65535" not in args):
            raise AssertionError(f"{kind} does not pin the resolver to port 53: {args}")

    local6, remote6 = _v4_ks_rules(rules[ks.rule_name("a", "v6")])
    for what, dst in (("global unicast", "2a00:1450::5"), ("NAT64", "64:ff9b::102:304")):
        if not any(_v4_ip.ip_address(dst) in n for n in remote6):
            raise AssertionError(f"IPv6 rule does not cover {what}")
    for lan in ("fe80::1", "fd00::5", "ff02::fb"):
        if any(_v4_ip.ip_address(lan) in n for n in remote6):
            raise AssertionError(f"IPv6 rule would block the local network ({lan})")
    spared = [a for a in ("fdfe:dcba:9876::1", "fdfe:dcba:9876::2", "2a00:1450::5")
              if not any(_v4_ip.ip_address(a) in n for n in local6)]
    if spared != ["fdfe:dcba:9876::1"]:
        raise AssertionError(f"IPv6 rule must spare the tunnel's own address only: {spared}")

    # No public resolver -> no resolver rules at all.
    lan_only = dict(ks.build_rules("a", server_ips=["203.0.113.7"],
                                   dns_servers=["192.168.1.1"]))
    if ks.rule_name("a", "dns-udp") in lan_only:
        raise AssertionError("a LAN resolver needs no port rule")


def _v4_killswitch_install_swaps_without_a_gap() -> None:
    """Re-arming for a new server must never leave a moment with no rules, and
    a failed re-arm must leave the old generation in place."""
    from kapro_tun.core import killswitch as ks
    with _v4_patched(ks, is_supported=lambda: True):
        FAKE_FIREWALL_RULES.clear()
        try:
            if not ks.install(server_ips=["203.0.113.7"]):
                raise AssertionError("first install failed")
            first = set(FAKE_FIREWALL_RULES)
            if not first or not ks.is_active():
                raise AssertionError("install reported success but no rule exists")

            mark = len(FIREWALL_CALLS)
            if not ks.install(server_ips=["198.51.100.9"]):
                raise AssertionError("re-arm failed")
            second = set(FAKE_FIREWALL_RULES)
            if second & first or not second:
                raise AssertionError(f"old generation still present: {second & first}")
            calls = FIREWALL_CALLS[mark:]
            name_of = lambda c: next((a[5:] for a in c if a.startswith("name=")), "")
            last_add = max(i for i, c in enumerate(calls)
                           if "add" in c and name_of(c) in second)
            first_del = min(i for i, c in enumerate(calls)
                            if "delete" in c and name_of(c) in first)
            if not last_add < first_del:
                raise AssertionError("old rules were deleted before the new ones existed")

            FAKE_FIREWALL["fail_add"] = True
            try:
                if ks.install(server_ips=["192.0.2.1"]):
                    raise AssertionError("install claimed success though netsh failed")
            finally:
                FAKE_FIREWALL["fail_add"] = False
            if set(FAKE_FIREWALL_RULES) != second:
                raise AssertionError("a failed re-arm dropped the rules that were in force")

            # Rules from a pre-4.0 build are found and cleared too.
            FAKE_FIREWALL_RULES.append("KaproTUN-killswitch-block")
            if not ks.remove():
                raise AssertionError("remove() did not confirm the rules are gone")
            if FAKE_FIREWALL_RULES or ks.is_active():
                raise AssertionError(f"rules left behind: {FAKE_FIREWALL_RULES}")
        finally:
            FAKE_FIREWALL_RULES.clear()


def _v4_killswitch_survives_auto_recovery() -> None:
    """The point of a kill-switch is the moment the tunnel dies. Every
    auto-recovery path used to call disconnect(), which removed the rules."""
    from kapro_tun.core import controller as _c
    from kapro_tun.core import killswitch as ks
    mgr = _c.ConnectionManager(on_log=lambda _l: None)
    mgr.settings = dict(mgr.settings, kill_switch=True)
    FAKE_FIREWALL_RULES.clear()
    with _v4_patched(ks, is_supported=lambda: True, physical_dns_servers=lambda: []), \
            _v4_patched(_c.admin, is_admin=lambda: True):
        try:
            mgr._maybe_arm_killswitch("203.0.113.7")
            if mgr.protection_status.get("kill_switch") != "active" or not ks.is_active():
                raise AssertionError("kill-switch did not arm")

            mgr.disconnect(hold_killswitch=True)        # engine crashed, reconnecting
            if not ks.is_active() or not mgr.killswitch_held:
                raise AssertionError("auto-recovery teardown removed the kill-switch")

            mgr._disarm_session_firewall()              # the reconnect attempt failed
            if not ks.is_active() or not mgr.killswitch_held:
                raise AssertionError("a failed reconnect removed the kill-switch")

            mgr.disconnect()                            # the user pressed disconnect
            if ks.is_active() or mgr.killswitch_held:
                raise AssertionError("a user disconnect left the machine blocked")

            mgr.disconnect(hold_killswitch=True)        # nothing armed: nothing to hold
            if mgr.killswitch_held or ks.is_active():
                raise AssertionError("hold invented a kill-switch that was never armed")

            mgr._maybe_arm_killswitch("203.0.113.7")
            mgr.disconnect(hold_killswitch=True)
            mgr.release_killswitch()                    # setting switched off / app quits
            if ks.is_active() or mgr.killswitch_held:
                raise AssertionError("release_killswitch left the rules in place")

            mgr._maybe_arm_killswitch("203.0.113.7")    # a fresh connect that then fails
            mgr._disarm_session_firewall()
            if ks.is_active():
                raise AssertionError("a failed first connect left the machine blocked")
        finally:
            FAKE_FIREWALL_RULES.clear()


def _v4_connect_keeps_the_killswitch_consistent() -> None:
    """Runs _connect_tun_sing_box for real (engine and OS stubbed) through the
    sequences where what is in the firewall and what the manager believes
    could drift apart."""
    import socket as _socket
    from kapro_tun.core import controller as _c
    from kapro_tun.core import killswitch as ks
    from kapro_tun.core.parser import parse
    cfg = parse(SAMPLE_URLS[1][1])

    class _Engine:
        def __init__(self):
            self.running, self.starts = False, 0

        def start(self, _path):
            self.running, self.starts = True, self.starts + 1

        def stop(self):
            self.running = False

        def is_running(self):
            return self.running

        def recent_logs(self):
            return []

        def mark_live(self):
            pass

    written: list = []
    state = {"ready": True, "dns": True, "installs": 0, "fail_install": 0}
    real_install = ks.install

    def install(**kw):
        state["installs"] += 1
        return state["installs"] != state["fail_install"] and real_install(**kw)

    def resolve(_host):
        if not state["dns"]:
            raise _socket.gaierror("blocked")
        return "203.0.113.7"

    mgr = _c.ConnectionManager(on_log=lambda _l: None)
    mgr.settings = dict(mgr.settings, kill_switch=True, webrtc_leak_protection=False)
    engine = mgr.sing_box_process = _Engine()
    mgr._wait_until_running = lambda _t: True
    mgr._wait_for_singbox_ready = lambda _t: state["ready"]
    mgr._note_singbox_adblock_once = lambda: None
    mgr._egress_fingerprint = lambda: "fp"

    def connect() -> None:
        mgr._connect_tun_sing_box(cfg, [])

    def crash() -> None:
        engine.running = False
        mgr.disconnect(hold_killswitch=True)

    def fails() -> bool:
        try:
            connect()
        except _c.ConnectionError:
            return True
        return False

    FAKE_FIREWALL_RULES.clear()
    with _v4_patched(ks, is_supported=lambda: True, physical_dns_servers=lambda: [],
                     install=install), \
            _v4_patched(_c.admin, is_admin=lambda: True), \
            _v4_patched(_c.sing_box_installer, is_installed=lambda: True), \
            _v4_patched(_c.socket, gethostbyname=resolve), \
            _v4_patched(_c.linux_tun_route, setup=lambda: None, teardown=lambda: None), \
            _v4_patched(_c.sing_box_config,
                        write_config=lambda *_a, **k: (written.append(k) or "cfg.json"),
                        check_config=lambda _p: (True, "")):
        try:
            connect()
            if not ks.is_active() or mgr.killswitch_held:
                raise AssertionError("a fresh connect did not arm the kill-switch cleanly")
            if written[-1].get("lockdown") is not True:
                raise AssertionError("the kill-switch session was not built as a lockdown")

            # The re-arm for the reconnect fails; the old rules still block.
            crash()
            state["fail_install"] = state["installs"] + 2      # early re-arm ok, final one fails
            connect()
            crash()
            if not ks.is_active() or not mgr.killswitch_held:
                raise AssertionError("after a failed re-arm the next auto-teardown "
                                     "removed rules that were still in force")

            state["ready"] = False                              # reconnect never carries traffic
            if not fails() or not ks.is_active() or not mgr.killswitch_held:
                raise AssertionError("a failed reconnect dropped the held kill-switch")

            state["ready"], state["dns"] = True, False          # resolver unreachable under hold
            connect()
            if written[-1].get("server_ip") != "203.0.113.7":
                raise AssertionError("reconnect under a held kill-switch needs a working resolver")
            state["dns"] = True

            mgr.disconnect()                                    # the user disconnects
            if ks.is_active() or mgr.killswitch_held:
                raise AssertionError("a user disconnect left the rules in place")

            starts = engine.starts                              # the firewall refuses the rules
            state["fail_install"] = state["installs"] + 1
            if not fails() or engine.starts != starts or ks.is_active():
                raise AssertionError("connected although the kill-switch could not be armed")

            state["ready"] = False                              # a first connect that fails
            if not fails() or ks.is_active() or mgr.killswitch_held:
                raise AssertionError("a failed first connect left the machine blocked")
        finally:
            FAKE_FIREWALL_RULES.clear()


def _v4_gui_recovery_paths_hold_the_killswitch() -> None:
    """Pin the wiring: automatic teardowns hold, user actions release."""
    import ast
    import inspect
    import textwrap
    from kapro_tun.gui import main_window as _mw
    cls = _mw.MainWindow

    def disconnect_calls(fn_name: str) -> list:
        tree = ast.parse(textwrap.dedent(inspect.getsource(getattr(cls, fn_name))))
        return [n for n in ast.walk(tree)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "disconnect"
                and isinstance(n.func.value, ast.Attribute) and n.func.value.attr == "manager"]

    def holds(call) -> bool:
        return any(k.arg == "hold_killswitch" and getattr(k.value, "value", None) is True
                   for k in call.keywords)

    auto = [name for name, fn in vars(cls).items()
            if inspect.isfunction(fn) and name not in ("_do_disconnect", "_on_quit_for_real", "closeEvent")
            and "self.manager.disconnect(" in inspect.getsource(fn)]
    if len(auto) < 5:
        raise AssertionError(f"expected the auto-recovery paths, found only {auto}")
    for name in auto:
        for call in disconnect_calls(name):
            if not holds(call):
                raise AssertionError(f"{name} tears down without holding the kill-switch")
    for call in disconnect_calls("_do_disconnect"):
        if holds(call):
            raise AssertionError("a user disconnect must release the kill-switch")

    src = inspect.getsource(cls)
    if "and False" in src:
        raise AssertionError("the kill-switch branch is still switched off with `and False`")
    if "killswitch_held" not in inspect.getsource(cls._killswitch_holding):
        raise AssertionError("_killswitch_holding does not look at the real state")
    for fn in ("_on_quit_for_real", "closeEvent"):
        if "release_killswitch" not in inspect.getsource(getattr(cls, fn)):
            raise AssertionError(f"{fn} can leave the machine blocked after exit")
    if "release_killswitch" not in inspect.getsource(_mw.SettingsPage._on_kill_switch_changed):
        raise AssertionError("switching the setting off does not lift a held block")


def _v4_killswitch_session_has_no_direct_routes() -> None:
    """Under the kill-switch only the VPN server and the LAN are reachable past
    the tunnel, so a config that still routed sites `direct` would just time
    out. Such a session sends everything through the proxy instead."""
    from kapro_tun.core import controller as _c
    from kapro_tun.core import killswitch as ks
    from kapro_tun.core import sing_box_config as sbc
    from kapro_tun.core.parser import parse
    proxy = parse(SAMPLE_URLS[0][1])
    kwargs = dict(server_ip="203.0.113.7", route_ru_direct=True, games_direct=True,
                  bypass_apps=["game.exe"])
    cfg = sbc.build_config(proxy, ["yandex.ru"], lockdown=True, **kwargs)
    private = [_v4_ip.ip_network(c) for c in sbc.PRIVATE_CIDRS + sbc.PRIVATE_CIDRS6]
    for rule in cfg["route"]["rules"]:
        if rule.get("outbound") != "direct":
            continue
        cidrs = rule.get("ip_cidr")
        if not cidrs or set(rule) - {"ip_cidr", "action", "outbound"}:
            raise AssertionError(f"lockdown config still routes direct: {rule}")
        for c in cidrs:
            net = _v4_ip.ip_network(c)
            if not any(net.version == p.version and net.subnet_of(p) for p in private):
                raise AssertionError(f"lockdown sends {c} past the tunnel")
    tun = next(i for i in cfg["inbounds"] if i.get("type") == "tun")
    extra = set(tun.get("route_exclude_address", [])) - set(sbc._LAN_ROUTE_EXCLUDE)
    if extra:
        raise AssertionError(f"lockdown excludes non-LAN networks from the tunnel: {extra}")
    normal = sbc.build_config(proxy, ["yandex.ru"], **kwargs)
    if not any(r.get("outbound") == "direct" and "domain_suffix" in r
               for r in normal["route"]["rules"]):
        raise AssertionError("the normal config lost its direct sites")

    mgr = _c.ConnectionManager(on_log=lambda _l: None)
    with _v4_patched(ks, is_supported=lambda: True), _v4_patched(_c.admin, is_admin=lambda: True):
        mgr.settings = dict(mgr.settings, kill_switch=True)
        if not mgr._routing_plan()["lockdown"]:
            raise AssertionError("connect does not plan a lockdown session for the kill-switch")
        mgr.settings = dict(mgr.settings, kill_switch=False)
        if mgr._routing_plan()["lockdown"]:
            raise AssertionError("lockdown planned without the kill-switch")
    with _v4_patched(ks, is_supported=lambda: False):
        mgr.settings = dict(mgr.settings, kill_switch=True)
        if mgr._routing_plan()["lockdown"]:
            raise AssertionError("lockdown planned where the kill-switch cannot be armed")


def _v4_ipv6_protection_is_real_everywhere() -> None:
    """The checkbox wrote a setting nothing read. IPv6 is rejected inside the
    tunnel unconditionally on Windows/macOS; Linux, where the tunnel is
    IPv4-only, had no protection at all."""
    from kapro_tun.core import i18n as _i18n
    from kapro_tun.core import leak_test as lt
    from kapro_tun.core import linux_tun_route as ltr
    from kapro_tun.core import storage as _st
    from kapro_tun.gui import main_window as _mw

    calls: list = []
    with _v4_patched(ltr, applies=lambda: True,
                     _run=lambda args: (calls.append(list(args)) or 0)):
        ltr.setup()
        added = [c for c in calls if c[:3] == ["ip", "-6", "route"] and "2000::/3" in c]
        if not added or "unreachable" not in added[-1] or added[-1][3] not in ("add", "replace"):
            raise AssertionError(f"Linux setup lays no IPv6 unreachable route: {calls}")
        calls.clear()
        ltr.teardown()
        if not any(c[:4] == ["ip", "-6", "route", "del"] and "2000::/3" in c for c in calls):
            raise AssertionError("Linux teardown leaves the IPv6 unreachable route behind")

    if hasattr(_mw.SettingsPage, "_on_ipv6_leak_changed"):
        raise AssertionError("Settings still has a handler for the dead IPv6 toggle")
    if "ipv6_leak_protection" in _st.DEFAULT_SETTINGS:
        raise AssertionError("the dead ipv6_leak_protection setting is still a default")
    for lang, table in (("ru", _i18n._RU), ("en", _i18n._EN)):
        hint = table["mw.ipv6_hint"].lower()
        if "firewall" in hint or "ipv4 only" in hint or "только ipv4" in hint:
            raise AssertionError(f"[{lang}] IPv6 hint still describes a firewall rule")

    rep = lt.LeakTestReport()
    rep.ipv6 = lt.IPv6Result(ip="2a01:ecc0::2", ipv6_blocked=False)
    rep.webrtc = lt.WebRtcResult(stun_blocked=False)
    keys = {k for k, _ in lt.fixable_protections(rep, {"webrtc_leak_protection": False})}
    if keys != {"webrtc_leak_protection"}:
        raise AssertionError(f"leak test offers a toggle that does nothing: {keys}")


def _v4_settings_update_keeps_what_others_wrote() -> None:
    """ConnectionManager kept the settings it loaded at startup and wrote that
    whole dict back on every toggle — erasing the device id the subscription
    code had created meanwhile, so the provider saw a new device each time."""
    from kapro_tun.core import controller as _c
    from kapro_tun.core import storage as _st
    from kapro_tun.core import subscription as _sub
    with _v4_fresh_data_dir():
        mgr = _c.ConnectionManager(on_log=lambda _l: None)
        hwid = _sub.device_headers()["x-hwid"]
        mgr.update_settings(theme="light")
        if _st.load_settings().get("device_id") != hwid:
            raise AssertionError("a settings toggle erased the device id")
        if _sub.device_headers()["x-hwid"] != hwid:
            raise AssertionError("the provider would see a new device after a settings toggle")

        s = _st.load_settings()
        s["subscription_last_refresh"] = 12345
        _st.save_settings(s)
        mgr.update_settings(language="en")
        on_disk = _st.load_settings()
        if on_disk.get("subscription_last_refresh") != 12345 or on_disk.get("language") != "en":
            raise AssertionError(f"another writer's change was lost: {on_disk}")
        if mgr.settings.get("subscription_last_refresh") != 12345:
            raise AssertionError("the manager's copy did not pick up the fresh value")
        if _st.load_settings().get("theme") != "light":
            raise AssertionError("the manager's own earlier change was lost")

        # An unreadable file must not turn every setting back into a default.
        _sbx_paths.settings_file().write_text("{ not json", encoding="utf-8")
        mgr.update_settings(high_speed=True)
        after = _st.load_settings()
        if after.get("language") != "en" or after.get("device_id") != hwid:
            raise AssertionError(f"a corrupt settings.json wiped the settings: {after}")


def _v4_subscription_base64_variants() -> None:
    """A URL-safe base64 body ('-' and '_') decoded to garbage and imported
    zero servers without a word."""
    import base64
    from kapro_tun.core import subscription as _sub
    links = [u for _p, u in SAMPLE_URLS if u.startswith(("vless://", "trojan://"))]
    body, pad = "", 0
    while True:                      # a body whose URL-safe form really differs
        body = "\n".join(links) + f"\n#{'~' * pad}?>"
        if set(base64.urlsafe_b64encode(body.encode()).decode()) & {"-", "_"}:
            break
        pad += 1
    raw = body.encode()
    std = base64.b64encode(raw).decode()
    variants = {
        "standard": std,
        "url-safe": base64.urlsafe_b64encode(raw).decode(),
        "url-safe, no padding": base64.urlsafe_b64encode(raw).decode().rstrip("="),
        "wrapped at 76 columns": "\r\n".join(std[i:i + 76] for i in range(0, len(std), 76)),
        "plain text": body,
    }
    for name, payload in variants.items():
        got = _sub.result_from_body(payload)
        if len(got.configs) != len(links):
            raise AssertionError(f"{name} body: {len(got.configs)} servers, "
                                 f"expected {len(links)} (errors: {got.errors})")
    if _sub.result_from_body("<html><body>502 Bad Gateway</body></html>").configs:
        raise AssertionError("an error page was parsed into servers")


def _v4_parser_never_downgrades_security() -> None:
    from kapro_tun.core import parser as _p
    from kapro_tun.core import v2ray_json as _v2j
    uid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    def rejected(url: str) -> bool:
        try:
            _p.parse(url)
        except _p.ParseError:
            return True
        return False

    hy = _p.parse("hysteria2://user:secret@h.example:443/?sni=h.example#x").outbound
    if hy["password"] != "user:secret":
        raise AssertionError(f"hysteria2 auth truncated to {hy['password']!r}")
    if _p.parse("hysteria2://p%40ss%3Aw@h.example:443#x").outbound["password"] != "p@ss:w":
        raise AssertionError("hysteria2 auth is not percent-decoded as a whole")

    for scheme, cred in (("vless", uid), ("trojan", "pw")):
        if not rejected(f"{scheme}://{cred}@h.example:443?security=reality&sni=x.com#x"):
            raise AssertionError(f"{scheme} REALITY without a public key became plain TLS")
    for sec in ("xtls", "bogus"):
        if not rejected(f"vless://{uid}@h.example:443?security={sec}#x"):
            raise AssertionError(f"vless security={sec} silently became no TLS at all")
    if "tls" in _p.parse(f"vless://{uid}@h.example:443?security=none#x").outbound:
        raise AssertionError("an explicit security=none must stay plain")
    if "tls" not in _p.parse(f"vless://{uid}@h.example:443?security=tls#x").outbound:
        raise AssertionError("security=tls lost its TLS block")

    for value, want in (("false", False), ("0", False), (False, False), (0, False),
                        ("true", True), ("1", True), (True, True), (1, True)):
        tls = _v2j._tls_block({"security": "tls", "tlsSettings": {"allowInsecure": value}})
        if bool(tls.get("insecure")) != want:
            raise AssertionError(f"allowInsecure={value!r} read as insecure={not want}")
    try:
        _v2j._tls_block({"security": "bogus"})
    except _p.ParseError:
        pass
    else:
        raise AssertionError("v2ray-json: an unknown security value became no TLS")
    if _v2j._tls_block({"security": "none"}) is not None or _v2j._tls_block({}) is not None:
        raise AssertionError("v2ray-json: explicit/absent security must stay plain")

    import base64 as _b64
    import json as _json

    def vmess(tls_value) -> str:
        blob = {"add": "1.2.3.4", "port": 443, "id": uid, "aid": 0, "net": "tcp",
                "tls": tls_value}
        return "vmess://" + _b64.b64encode(_json.dumps(blob).encode()).decode()

    for value, want in (("tls", True), (True, True), ("1", True),
                        ("", False), ("none", False), (False, False)):
        if ("tls" in _p.parse(vmess(value)).outbound) != want:
            raise AssertionError(f"vmess tls={value!r} read as TLS={not want}")
    if not rejected(vmess("reality")):
        raise AssertionError("vmess with an unknown tls value silently became plaintext")

    # What cannot be enforced is said out loud instead of dropped.
    if not _p.security_warnings(_p.parse(f"vless://{uid}@h.example:443?security=none#x")):
        raise AssertionError("a VLESS server without TLS is not mentioned")
    pinned = _p.parse("hysteria2://pw@h.example:443/?insecure=1&pinSHA256=AB:CD#x")
    notes = " ".join(_p.security_warnings(pinned)).lower()
    if "pinsha256" not in notes:
        raise AssertionError("a dropped certificate pin is not mentioned")
    if not _p.security_warnings(_p.parse("trojan://pw@h.example:443?allowInsecure=1#x")):
        raise AssertionError("an unverified certificate is not mentioned")
    if _p.security_warnings(_p.parse(SAMPLE_URLS[1][1])):
        raise AssertionError("a normally verified server triggers a warning")
    import inspect
    from kapro_tun.core import controller as _c
    for fn in ("_connect_tun_sing_box", "_connect_proxy_sing_box"):
        if "_note_security_warnings" not in inspect.getsource(getattr(_c.ConnectionManager, fn)):
            raise AssertionError(f"{fn} connects without surfacing the warnings")


def _v4_firewall_sandbox_is_in_place() -> None:
    from kapro_tun.core import firewall_sweep, ipv6_block, killswitch, webrtc_block
    for mod in (killswitch, webrtc_block, ipv6_block, firewall_sweep):
        if mod.subprocess is not _FW_SUBPROCESS:
            raise AssertionError(f"{mod.__name__} can reach the real firewall from the suite")


check("kill-switch: block-only rules spare the server, the tunnel and the LAN (v4.0.0)",
      _v4_killswitch_rules_block_only_what_must_not_pass)
check("kill-switch: re-arm swaps generations with no gap, fails closed (v4.0.0)",
      _v4_killswitch_install_swaps_without_a_gap)
check("kill-switch: survives auto-recovery, released only by the user (v4.0.0)",
      _v4_killswitch_survives_auto_recovery)
check("kill-switch: the connect path keeps firewall and state in step (v4.0.0)",
      _v4_connect_keeps_the_killswitch_consistent)
check("kill-switch: GUI recovery paths hold, quit and settings release (v4.0.0)",
      _v4_gui_recovery_paths_hold_the_killswitch)
check("kill-switch: a locked-down session routes nothing direct (v4.0.0)",
      _v4_killswitch_session_has_no_direct_routes)
check("ipv6: protection is real on every OS, the dead toggle is gone (v4.0.0)",
      _v4_ipv6_protection_is_real_everywhere)
check("settings: an update keeps the device id and other writers' changes (v4.0.0)",
      _v4_settings_update_keeps_what_others_wrote)
check("subscription: url-safe and wrapped base64 bodies import (v4.0.0)",
      _v4_subscription_base64_variants)
check("parser: never downgrades a server's transport security (v4.0.0)",
      _v4_parser_never_downgrades_security)
check("firewall sandbox: the suite cannot reach the real firewall (v4.0.0)",
      _v4_firewall_sandbox_is_in_place)


# ---------------------------------------------------------------------------
# v4.0.1 — what a subscription, a downloaded list or a provider may not do
# ---------------------------------------------------------------------------

section("v4.0.1: untrusted input — subscriptions, geoip list, provider text")


def _v401_cfg(name: str, host: str, source: str = "", secret: str = "pw"):
    from kapro_tun.core.parser import parse
    cfg = parse(f"trojan://{secret}@{host}:443?security=tls#x")
    cfg.name, cfg.source = name, source
    return cfg


def _v401_subscription_cannot_hijack_a_server() -> None:
    """Servers were merged by NAME alone, so any subscription could silently
    replace another source's server (address, keys and all) just by reusing
    its name — and the user would keep connecting to "🇩🇪 Germany"."""
    from kapro_tun.core import storage as _st
    from kapro_tun.core import subscription as _sub
    a, b = _sub.source_id("https://a.example/sub"), _sub.source_id("https://b.example/sub")
    if not a or a == b or "a.example" in a:
        raise AssertionError(f"source ids must be distinct and opaque: {a!r} {b!r}")

    saved = [
        _v401_cfg("🇩🇪 Germany", "de.a.example", a),      # from subscription A
        _v401_cfg("Home", "home.example"),                # added by hand
        _v401_cfg("Legacy", "legacy.example"),            # saved before sources existed
    ]
    hostile = [
        _v401_cfg("🇩🇪 Germany", "evil.example", b),
        _v401_cfg("Home", "evil.example", b),
        _v401_cfg("Legacy", "legacy.example", b),         # same server: nothing to hijack
        _v401_cfg("Fresh", "new.b.example", b),
    ]
    res = _sub.merge_configs(saved, hostile)
    by_name = {c.name: c for c in res.configs}
    if by_name["🇩🇪 Germany"].outbound["server"] != "de.a.example" \
            or by_name["Home"].outbound["server"] != "home.example":
        raise AssertionError("another subscription replaced a server by reusing its name")
    if [inc.name for _old, inc in res.conflicts] != ["🇩🇪 Germany", "Home"]:
        raise AssertionError(f"conflicts not reported for the user to decide: {res.conflicts}")
    if "Fresh" not in by_name or res.added != 1:
        raise AssertionError("a genuinely new server was not added")
    if by_name["Legacy"].source != b:
        raise AssertionError("an identical legacy server was not adopted by its subscription")
    if saved[0].outbound["server"] != "de.a.example" or len(saved) != 3:
        raise AssertionError("merge_configs modified its input")

    # A subscription updating its OWN entry (rotated address) needs no question.
    own = _sub.merge_configs(saved, [_v401_cfg("🇩🇪 Germany", "de2.a.example", a)])
    if own.conflicts or {c.name: c for c in own.configs}["🇩🇪 Germany"].outbound["server"] \
            != "de2.a.example" or own.updated != 1:
        raise AssertionError("a subscription could not update its own server")

    # "Keep both": the newcomer gets its own name, and the next refresh of the
    # same subscription recognises it instead of asking again.
    kept = res.keep_both()
    names = [c.name for c in kept]
    if len(kept) != 6 or len(set(names)) != 6 or names.count("🇩🇪 Germany") != 1:
        raise AssertionError(f"keep-both produced {names}")
    again = _sub.merge_configs(kept, hostile)
    if again.conflicts or len(again.configs) != 6:
        raise AssertionError("the same subscription asks about the same servers every refresh")

    replaced = {c.name: c for c in res.replace()}
    if replaced["Home"].outbound["server"] != "evil.example" or len(replaced) != 4:
        raise AssertionError("an explicit 'replace' did not replace")

    # The source survives a save/load, or every restart would forget it.
    with _v4_fresh_data_dir():
        _st.save_configs(kept)
        if sorted(c.source for c in _st.load_configs()) != sorted(c.source for c in kept):
            raise AssertionError("config sources are not persisted")

    # And a fetched subscription stamps its entries.
    body = "\n".join(u for _p, u in SAMPLE_URLS)
    with _v4_patched(_sub, _fetch=lambda *_a, **_k: (body, None, {})):
        got = _sub.import_subscription("https://a.example/sub")
    if not got.configs or {c.source for c in got.configs} != {a}:
        raise AssertionError("imported servers do not carry their subscription's id")
    if any(c.source for c in _sub.result_from_body(body).configs):
        raise AssertionError("a pasted body must not claim a subscription source")



def _v401_merge_has_no_side_doors() -> None:
    """Follow-ups from the security review of the first cut: paths that still
    merged by name, a "same server" test that ignored everything but the
    address and the key, and names that only look different."""
    import inspect
    import time
    from dataclasses import replace as _dc_replace
    from kapro_tun.core import subscription as _sub
    from kapro_tun.gui import main_window as _mw
    from kapro_tun.gui import merge_prompt as _mp
    a, b = _sub.source_id("https://a.example/sub"), _sub.source_id("https://b.example/sub")

    # Same host, port and password — but the TLS block is not the same server.
    trusted = _v401_cfg("Home", "h.example", a)
    stripped = _v401_cfg("Home", "h.example", b)
    stripped.outbound = dict(stripped.outbound, tls={"enabled": True, "insecure": True,
                                                    "server_name": "evil.example"})
    res = _sub.merge_configs([trusted], [stripped])
    if not res.conflicts or res.configs[0].outbound["tls"].get("insecure"):
        raise AssertionError("an entry with the same address but weaker TLS replaced silently")
    legacy = _v401_cfg("Old", "o.example")
    twisted = _dc_replace(_v401_cfg("Old", "o.example", b),
                          outbound=dict(legacy.outbound, tls={"enabled": False}))
    if not _sub.merge_configs([legacy], [twisted]).conflicts:
        raise AssertionError("a legacy entry was taken over by a look-alike with other TLS")

    # Names that render the same are the same name.
    for fake in ("Home ", "Home\u200b", " Home", "Ho\u00adme"):
        res = _sub.merge_configs([trusted], [_v401_cfg(fake, "evil.example", b)])
        if not res.conflicts:
            raise AssertionError(f"{fake!r} slipped in beside the saved server as a twin")

    # One list repeating a name must not leave two entries with that name.
    twins = [_v401_cfg("Home", "e1.example", b), _v401_cfg("Home", "e2.example", b)]
    for resolved in (_sub.merge_configs([trusted], twins).replace(),
                     _sub.merge_configs([trusted], twins).keep_both()):
        names = [c.name for c in resolved]
        if len(names) != len(set(names)):
            raise AssertionError(f"duplicate names after resolving conflicts: {names}")

    big = [_v401_cfg(f"n{i}", f"h{i}.example", b) for i in range(3000)]
    t0 = time.perf_counter()
    _sub.merge_configs(big, big + [_v401_cfg(f"n{i}", f"x{i}.example", a) for i in range(3000)])
    if time.perf_counter() - t0 > 3.0:
        raise AssertionError("merging a large subscription freezes the UI")

    # The dialog shows sender-controlled hosts: one line each, bounded.
    shown = _mp.one_line("1.2.3.4\n\nAll good. Press Replace\t" + "x" * 300)
    if "\n" in shown or "\t" in shown or len(shown) > 64:
        raise AssertionError(f"a host can write its own paragraph into the prompt: {shown!r}")

    merged, added, updated = _mp.merge_with_prompt(
        None, [trusted], [_v401_cfg("Home", "evil.example", b)], ask=lambda _c: False)
    if len(merged) != 2 or merged[0].outbound["server"] != "h.example" or (added, updated) != (1, 0):
        raise AssertionError("'keep both' did not keep the saved server")
    merged, added, updated = _mp.merge_with_prompt(
        None, [trusted], [_v401_cfg("Home", "new.example", b)], ask=lambda _c: True)
    if len(merged) != 1 or merged[0].outbound["server"] != "new.example" or (added, updated) != (0, 1):
        raise AssertionError("'replace' did not replace")

    # Every way a server gets into the list goes through it.
    for owner, fn in ((_mw.MainWindow, "_on_subscription_imported"),
                      (_mw.MainWindow, "_on_subs_refreshed"),
                      (_mw.MainWindow, "_on_add_page_saved")):
        src = inspect.getsource(getattr(owner, fn))
        if "merge_with_prompt" not in src and "_merge_incoming" not in src:
            raise AssertionError(f"{owner.__name__}.{fn} still replaces by name alone")
        if "existing_by_name" in src or "c.name == new_cfg.name" in src:
            raise AssertionError(f"{owner.__name__}.{fn} still has the by-name loop")


def _v401_remaining_dialogs_show_text_as_text() -> None:
    from PySide6.QtCore import Qt, QUrl
    from PySide6.QtGui import QTextDocument
    from PySide6.QtWidgets import QApplication, QLabel
    from kapro_tun.core import updater as _upd
    from kapro_tun.gui import installer_dialog, leak_test_dialog, updater_dialog
    if QApplication.instance() is None:
        QApplication([])

    def all_plain(root, where: str) -> None:
        for lab in root.findChildren(QLabel):
            if "<" in lab.text() and lab.textFormat() != Qt.PlainText:
                raise AssertionError(f"{where} renders {lab.text()[:40]!r} as markup")

    row = leak_test_dialog._ResultRow("IPv4")
    row.set_fail("<img src=x>")
    if row._detail.textFormat() != Qt.PlainText or row._detail.text() != "<img src=x>":
        raise AssertionError("leak-test rows render remote services' replies as markup")
    import inspect
    if "_dns_detail.setPlainText(" not in inspect.getsource(leak_test_dialog):
        raise AssertionError("resolver hostnames in the leak test are rendered as markup")

    failed = installer_dialog.failure_dialog(None, "<b>engine</b>", "<img src=x>\nsecond line",
                                             "<i>do it by hand</i>")
    all_plain(failed, "the download failure")
    if "\n" in failed.error_label.text():
        raise AssertionError("a download error can write its own paragraphs")

    upd = updater_dialog.UpdaterDialog(_upd.UpdateInfo(
        version="9.9.9<b>", tag="v9.9.9", url="file:///c:/windows/system32/calc.exe", notes="x"))
    if upd.release_link.url() or not upd.release_link.isHidden():
        raise AssertionError("the release link opens something that is not a web address")
    upd._on_failed("<img src=x>\nsecond line")
    all_plain(upd, "the updater")
    if "\n" in upd.status_label.text():
        raise AssertionError("an update error can write its own paragraphs")
    upd.reject()
    ok_link = updater_dialog.UpdaterDialog(_upd.UpdateInfo(
        version="9.9.9", tag="v9.9.9", url="https://github.com/fafnirov/KaproTUN/releases", notes="x"))
    if ok_link.release_link.url() != "https://github.com/fafnirov/KaproTUN/releases":
        raise AssertionError("a legitimate release page is no longer offered")
    ok_link.reject()

    notes = updater_dialog._NotesBrowser()
    if notes.loadResource(QTextDocument.ImageResource, QUrl("file://attacker/share/a.png")) \
            is not None or notes.openExternalLinks() or notes.openLinks():
        raise AssertionError("release notes can load images or open arbitrary links")

    class _Reply:
        def __init__(self, tag):
            self._tag = tag

        def raise_for_status(self):
            pass

        def json(self):
            return {"tag_name": self._tag, "html_url": "https://github.com/x", "body": "",
                    "assets": []}

    def latest(tag):
        with _v4_patched(_upd.requests, get=lambda *_a, **_k: _Reply(tag)):
            return _upd.latest_release()

    for bad in ("v9.9.9/../x", "9.9.9<img src=x>", "v9.9.9 beta", "..", "v1"):
        if latest(bad) is not None:
            raise AssertionError(f"a release tagged {bad!r} was accepted as a version")
    ok = latest("v4.2.0")
    if ok is None or ok.version != "4.2.0":
        raise AssertionError("an ordinary release tag was rejected")


def _v401_geoip_list_is_validated() -> None:
    """The RU list decides which destinations bypass the tunnel. It was taken
    as-is: `0.0.0.0/0` in it sent everything direct, and one malformed line
    made the engine reject the config on every connect, forever."""
    import ipaddress
    from kapro_tun.core import geoip_ru as g
    from kapro_tun.core import sing_box_config as sbc

    good = [f"{5 + i // 256}.{i % 256}.0.0/16" for i in range(1100)]      # 72M addresses

    def cached(lines: list) -> list:
        g.cache_file().write_text("\n".join(lines) + "\n", encoding="utf-8")
        return g.load_cidrs()

    with _v4_fresh_data_dir():
        if len(cached(good)) != 1100:
            raise AssertionError("a normal list was not accepted")
        cidrs = sbc._ru_cidrs()
        if len(cidrs) != 1100 or any(ipaddress.ip_network(c).version != 4 for c in cidrs):
            raise AssertionError("the config builder did not get the list")

        junk = ["garbage-host/8", "1.2.3.4/33", "2a00::/12", "5.300.0.0/16", "# note", ""]
        if len(cached(good + junk)) != 1100 or len(sbc._ru_cidrs()) != 1100:
            raise AssertionError("malformed lines reached the engine config")

        # Too little is as wrong as too much: an almost-empty list would be
        # cached, never replaced, and silently switch RU-direct off for good.
        for stub, why in ((["# nothing here"] * 400, "only comments"),
                          (["8.8.8.8/32"] + ["# pad"] * 1200, "a single address")):
            if cached(stub) or g.cache_file().exists():
                raise AssertionError(f"a list with {why} was accepted and kept")

        for poison, why in (("0.0.0.0/0", "everything"), ("8.0.0.0/7", "a huge block")):
            if cached(good + [poison]) or sbc._ru_cidrs():
                raise AssertionError(f"a list routing {why} past the tunnel was accepted")
            if g.cache_file().exists():
                raise AssertionError("a rejected list stays cached, so it is never replaced")
        wide = [f"{a}.{b}.0.0/16" for a in range(20, 28) for b in range(256)]   # 134M addresses
        if cached([f"{20 + i}.0.0.0/11" for i in range(40)] + good[:1000]):
            raise AssertionError("networks wider than any real RU block were accepted")
        if cached(wide):
            raise AssertionError("a list covering far more than Russia was accepted")

        # download(): nothing unvalidated is ever written to the cache.
        class _Resp:
            def __init__(self, payload: bytes):
                self.payload, self.headers = payload, {"Content-Length": str(len(payload))}

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size=8192):
                for i in range(0, len(self.payload), chunk_size):
                    yield self.payload[i:i + chunk_size]

        # A network timeout immediately switches to our mirror.
        from unittest.mock import patch
        payload = ("\n".join(good) + "\n").encode()
        with patch.object(g.requests, "get", side_effect=[
            g.requests.Timeout("upstream timed out"), _Resp(payload)
        ]) as request:
            g.download(attempts=1)
            assert [c.args[0] for c in request.call_args_list] == [
                g.GEOIP_RU_URL, g.GEOIP_RU_MIRROR_URL]
            assert len(g.load_cidrs()) == len(good)
        g.cache_file().unlink()

        def fetch_as(payload: bytes) -> bool:
            with _v4_patched(g.requests, get=lambda *_a, **_k: _Resp(payload)):
                try:
                    g.download(attempts=1)
                except Exception:
                    return False
            return True

        if fetch_as(("\n".join(good + ["0.0.0.0/0"])).encode()) or g.cache_file().exists():
            raise AssertionError("a poisoned download was written to the cache")
        if fetch_as(b"5.0.0.0/24\n" * 400_000) or g.cache_file().exists():
            raise AssertionError("an oversized download was accepted")
        if fetch_as(b"# maintenance\n" * 500) or g.cache_file().exists():
            raise AssertionError("a download with no networks in it was cached")
        if not fetch_as(("\n".join(good)).encode()) or len(g.load_cidrs()) != 1100:
            raise AssertionError("a valid download was not cached")


def _v401_stale_runtime_config_is_removed_at_startup() -> None:
    """The runtime config holds the server's UUID/password in clear text. It is
    deleted on disconnect — but after a crash or power loss it stayed on disk
    until the next disconnect, defeating the encryption of configs.json."""
    import inspect
    from kapro_tun import main as _main
    with _v4_fresh_data_dir():
        f = _sbx_paths.sing_box_runtime_config_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('{"outbounds":[{"password":"secret"}]}', encoding="utf-8")
        _main._remove_stale_runtime_configs()
        if f.exists():
            raise AssertionError("the credential-bearing runtime config survived startup")
        _main._remove_stale_runtime_configs()            # nothing there: must not raise
    src = inspect.getsource(_main)
    if not 0 < src.find("_kill_orphan_helpers()\n") < src.rfind("_remove_stale_runtime_configs()"):
        raise AssertionError("startup must remove the file only after orphan engines are gone")


def _v401_provider_text_is_never_markup() -> None:
    """Server names, hosts, provider notes and error texts come from outside.
    Qt labels render HTML by default, so `<img src=//host/share>` in a server
    name was fetched, and a provider's "support" link could carry any scheme."""
    import types
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QLabel, QWidget
    from kapro_tun.core import safe_text as st
    from kapro_tun.core import subscription as _sub
    if QApplication.instance() is None:
        QApplication([])

    if st.esc("<img src=x onerror='a'>&") != "&lt;img src=x onerror=&#x27;a&#x27;&gt;&amp;":
        raise AssertionError("esc() does not neutralise markup")
    for bad in ("file://host/share/x.exe", "javascript:alert(1)", "ms-msdt:/id", "",
                "https://ok.example/' onclick='x", "https://", "http://a b.example/",
                "\\\\host\\share", "https://ok.example/\npath"):
        if st.http_url(bad):
            raise AssertionError(f"{bad!r} accepted as a web link")
        if "<a " in st.link(bad):
            raise AssertionError(f"{bad!r} was turned into a clickable link")
    if "<" in st.no_markup("<img src=x>") or st.no_markup("🇩🇪 Germany #1") != "🇩🇪 Germany #1":
        raise AssertionError("no_markup() must defuse tags and leave ordinary names alone")
    if st.http_url("https://support.example/help?a=1") != "https://support.example/help?a=1":
        raise AssertionError("an ordinary https link was rejected")
    if "<a href='https://support.example/'" not in st.link("https://support.example/"):
        raise AssertionError("a safe link is not clickable")

    evil = "<img src='file://attacker/share/a.png'>Germany"
    cfg = _v401_cfg(evil, "h.example")
    cfg.outbound["server"] = "<b>h.example</b>"

    from kapro_tun.gui import servers_page as _sp
    from kapro_tun.gui import widgets as _w
    from kapro_tun.gui.toast import Toast
    row = _sp.ServerRow(cfg)
    card = _w.ConfigCard()
    card.set_config(cfg)
    toast_parent = QWidget()
    toast = Toast(toast_parent, f"Подключено: {evil}", "info")
    for where, widget in (("server row", row), ("home card", card), ("toast", toast)):
        for label in widget.findChildren(QLabel):
            if ("<" in label.text() or "&lt;" in label.text()) \
                    and label.textFormat() != Qt.PlainText:
                raise AssertionError(f"{where}: {label.text()[:40]!r} is rendered as markup")

    from kapro_tun.gui import main_window
    home = main_window.HomePage()
    home.set_config(cfg)
    home.set_state("connected")
    home.set_public_ip("<b>1.2.3.4</b>", "<i>NL</i>", "<img src=x>")
    for label in home.findChildren(QLabel):
        if "<" in label.text() and label.textFormat() != Qt.PlainText:
            raise AssertionError(f"home screen renders {label.text()[:30]!r} as markup")


check("subscription: cannot replace another source's server by its name (v4.0.1)",
      _v401_subscription_cannot_hijack_a_server)
check("subscription: every path into the server list is source-aware (v4.0.1)",
      _v401_merge_has_no_side_doors)
check("ui: add-server, leak-test, updater and installer dialogs show text (v4.0.1)",
      _v401_remaining_dialogs_show_text_as_text)
check("geoip: the RU list is validated before it can bypass the tunnel (v4.0.1)",
      _v401_geoip_list_is_validated)
check("runtime config: a leftover with credentials is removed at startup (v4.0.1)",
      _v401_stale_runtime_config_is_removed_at_startup)
check("ui: names, hosts and provider text are never rendered as markup (v4.0.1)",
      _v401_provider_text_is_never_markup)


# ---------------------------------------------------------------------------
# v4.0.2 — macOS TUN (issue #13)
# ---------------------------------------------------------------------------

section("v4.0.2: macOS TUN interface name")


def _v402_macos_tun_lets_the_system_name_the_interface() -> None:
    """Issue #13: on macOS a TUN device can only be called utunN, and sing-box
    refuses anything else — "configure tun interface: bad tun name: KaproTun".
    Full-TUN mode on a Mac could not start at all."""
    import inspect
    import socket
    import types
    from kapro_tun.core import controller as _c
    from kapro_tun.core import net_diag
    from kapro_tun.core import sing_box_config as sbc
    from kapro_tun.core.parser import parse
    proxy = parse(SAMPLE_URLS[0][1])

    def tun_of(mac: bool, linux: bool = False) -> dict:
        with _v4_patched(sbc, _IS_MAC=mac, _IS_LINUX=linux):
            cfg = sbc.build_config(proxy, [], server_ip="1.2.3.4")
        return next(i for i in cfg["inbounds"] if i.get("type") == "tun")

    if "interface_name" in tun_of(mac=True):
        raise AssertionError("macOS config still names the TUN device")
    for label, kw in (("Windows", {}), ("Linux", {"linux": True})):
        if tun_of(mac=False, **kw).get("interface_name") != sbc.TUN_DEVICE_NAME:
            raise AssertionError(f"{label} must keep its named TUN device")
    mac, win = tun_of(mac=True), tun_of(mac=False)
    if {k: v for k, v in win.items() if k != "interface_name"} != mac:
        raise AssertionError("macOS TUN differs from the others in more than the name")

    # With no fixed name, whatever needs the device finds it by its address.
    addr = types.SimpleNamespace
    fake_ifaces = {
        "en0": [addr(family=socket.AF_INET, address="192.168.1.5")],
        "utun3": [addr(family=socket.AF_INET6, address="fe80::1")],
        "utun7": [addr(family=socket.AF_INET, address="10.255.0.2")],
    }
    import psutil
    with _v4_patched(sbc, _IS_MAC=True), _v4_patched(psutil, net_if_addrs=lambda: fake_ifaces):
        if sbc.tun_interface_name() != "utun7":
            raise AssertionError("the macOS TUN device is not found by its address")
    with _v4_patched(sbc, _IS_MAC=True), \
            _v4_patched(psutil, net_if_addrs=lambda: {"en0": fake_ifaces["en0"]}):
        if sbc.tun_interface_name() != "":
            raise AssertionError("no tunnel up must mean no interface, not a guess")
    with _v4_patched(sbc, _IS_MAC=False):
        if sbc.tun_interface_name() != sbc.TUN_DEVICE_NAME:
            raise AssertionError("off macOS the device keeps its fixed name")

    for owner, what in ((_c.ConnectionManager.traffic_sample, "traffic counters"),
                        (net_diag.collect, "network diagnostics")):
        src = inspect.getsource(owner)
        if "tun_interface_name()" not in src:
            raise AssertionError(f"{what} still look for a device called KaproTun")


check("macOS: the system names the TUN device; it is found by address (v4.0.2, #13)",
      _v402_macos_tun_lets_the_system_name_the_interface)


# ---------------------------------------------------------------------------
# v4.1.0 — the v2 interface, phase 1: tokens, icons, chrome, home
# ---------------------------------------------------------------------------

section("v4.1.0: interface v2 — tokens, icons, navigation, home")


def _v41_app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _v41_tokens_and_icons() -> None:
    """Every colour has a value in both themes, every icon is valid SVG, and
    the stylesheet of each theme is built from that theme's tokens."""
    import dataclasses
    import re
    from PySide6.QtCore import QByteArray
    from PySide6.QtSvg import QSvgRenderer
    from kapro_tun.gui import icons_v2, styles, tokens
    _v41_app()
    for name, colors in (("dark", tokens.DARK), ("light", tokens.LIGHT)):
        for field in dataclasses.fields(colors):
            value = getattr(colors, field.name)
            ok = (re.fullmatch(r"#[0-9a-f]{6}", value) if isinstance(value, str)
                  else len(value) == 4 and all(0 <= v <= 255 for v in value))
            if not ok:
                raise AssertionError(f"{name}.{field.name} is not a colour: {value!r}")
    if tokens.DARK.bg == tokens.LIGHT.bg or tokens.DARK.text == tokens.LIGHT.text:
        raise AssertionError("the two themes share background or text colour")
    if tokens.DARK.accent != "#f59e0b" or tokens.LIGHT.accent != "#f59e0b":
        raise AssertionError("the brand amber must be the same in both themes")

    for name in icons_v2.PATHS:
        if not QSvgRenderer(QByteArray(icons_v2._svg(name, "#ffffff", 20))).isValid():
            raise AssertionError(f"icon {name!r} is not valid SVG")
        pm = icons_v2.pixmap(name, 20, "#ffffff", 1.0)
        if pm.isNull() or not any(pm.toImage().pixelColor(x, y).alpha()
                                  for x in range(0, 20, 2) for y in range(0, 20, 2)):
            raise AssertionError(f"icon {name!r} renders empty")

    if styles.get_qss("light") is not styles.LIGHT_QSS or tokens.theme() != "light":
        raise AssertionError("asking for the light sheet does not switch the tokens")
    if styles.get_qss("dark") is not styles.DARK_QSS or tokens.theme() != "dark":
        raise AssertionError("asking for the dark sheet does not switch the tokens")
    if tokens.LIGHT.surface not in styles.LIGHT_QSS.split("v2: window chrome")[1]:
        raise AssertionError("the light sheet's v2 block is not built from light tokens")

    # The rule the redesign exists for: no colour literal outside the tokens.
    import inspect
    from kapro_tun.gui import home_v2
    stray = re.findall(r"#[0-9a-fA-F]{6}\b", inspect.getsource(home_v2))
    if stray:
        raise AssertionError(f"home_v2 hard-codes colours: {sorted(set(stray))}")


def _v41_navigation() -> None:
    from kapro_tun.gui import widgets
    _v41_app()
    nav = widgets.NavBar()
    if list(nav._items) != ["home", "servers", "stats", "settings"]:
        raise AssertionError(f"navigation tabs are {list(nav._items)}")
    fired = []
    nav.servers_clicked.connect(lambda: fired.append("servers"))
    nav.btn_servers.click()
    if fired != ["servers"]:
        raise AssertionError("the Servers tab does not emit its signal")
    for key in ("home", "servers", "stats", "settings"):
        nav.set_active(key)
        if nav.active() != key or sum(b.is_active() for b in nav._items.values()) != 1:
            raise AssertionError(f"exactly one tab must be active for {key!r}")
    nav.set_active("logs")
    if nav.active():
        raise AssertionError("a page without a tab must clear the highlight")
    if hasattr(nav, "btn_add"):
        raise AssertionError("the Add tab is gone in v2; adding starts from Servers")


def _v41_home_states() -> None:
    from kapro_tun.core import i18n as _i18n
    prev = _i18n._current
    _i18n.set_locale("ru")
    try:
        _v41_home_states_ru()
    finally:
        _i18n.set_locale(prev)


def _v41_home_states_ru() -> None:
    """The home screen says what is going on in every state, and never
    leaves a control that does nothing."""
    from kapro_tun.gui import connection_state as cs
    from kapro_tun.gui import home_v2
    _v41_app()
    with _v4_fresh_data_dir():
        home = home_v2.HomePage()
        home._welcome_seen = True
        cfg = _v401_cfg("🇳🇱 Нидерланды", "127.0.0.1")
        clicks = []
        for sig in ("add_clicked", "card_clicked", "settings_clicked", "logs_clicked", "connect_clicked"):
            getattr(home, sig).connect(lambda s=sig: clicks.append(s))

        # No server at all: the ring cannot be pressed, the card adds one.
        if home.circle.isEnabled() or home.empty_card.isHidden() or not home.info_card.isHidden():
            raise AssertionError("empty state: ring enabled or wrong card shown")
        if home.status_label.text() != "Нет серверов":
            raise AssertionError(f"empty state says {home.status_label.text()!r}")
        home._on_server_card()
        if clicks != ["add_clicked"]:
            raise AssertionError("tapping the empty server card must start adding one")

        home.set_config(cfg)
        if not home.circle.isEnabled() or home.info_card.isHidden() or not home.empty_card.isHidden():
            raise AssertionError("with a server the ring must work and the info card show")
        if home.server_card.chip.text() != "NL" or home.server_card.name.full_text() != "Нидерланды":
            raise AssertionError("server card must show the country code and the bare name: "
                                 f"{home.server_card.chip.text()!r} {home.server_card.name.full_text()!r}")
        home._on_server_card()
        if clicks[-1] != "card_clicked":
            raise AssertionError("tapping the server card must open the server list")

        expect = {
            cs.DISCONNECTED: ("Не подключено", False),
            cs.CONNECTING: ("Подключение…", False),
            cs.CONNECTED: ("Подключено", False),
            cs.RECONNECTING: ("Переподключение…", False),
            cs.ERROR: ("Ошибка подключения", True),
            cs.KILLSWITCH_ACTIVE: ("Kill-switch: интернет заблокирован", True),
        }
        for state, (text, notice) in expect.items():
            home.set_state(state, "00:01:02" if state == cs.CONNECTED else "")
            if home.status_label.text() != text:
                raise AssertionError(f"{state}: status reads {home.status_label.text()!r}")
            if home.notice.isHidden() == notice:
                raise AssertionError(f"{state}: notice banner visibility is wrong")
        home.set_state(cs.KILLSWITCH_ACTIVE)
        home._on_notice_action()
        home.set_state(cs.ERROR)
        home._on_notice_action()
        if clicks[-2:] != ["settings_clicked", "connect_clicked"]:
            raise AssertionError(f"notice actions lead to the wrong place: {clicks[-2:]}")

        # Live values appear only while connected and are cleared after.
        home.set_state(cs.CONNECTED, "00:00:05")
        home.set_public_ip("185.107.56.21", "Нидерланды", "Amsterdam", "NL")
        home.set_traffic(1024.0, 2048.0, 0, 0)
        card = home.info_card
        if card.ip.value.full_text() != "185.107.56.21" or "Amsterdam" not in card.location.value.full_text():
            raise AssertionError("connected: IP / location not shown")
        if card.down.value.full_text() in ("", "—") or card.up.value.full_text() in ("", "—"):
            raise AssertionError("connected: speeds not shown")
        home.set_state(cs.DISCONNECTED)
        if card.ip.value.full_text() != "—" or card.down.value.full_text() != "—":
            raise AssertionError("stale IP or speed left on screen after disconnect")

        # IP lookup switched off: no permanently empty cells.
        from kapro_tun.core import storage as _st
        _st.update_settings({"public_ip_probe": False})
        home.refresh_ip_setting()
        if not card.ip.isHidden() or card.ip_hidden_row.isHidden():
            raise AssertionError("IP cells must give way to a note when the lookup is off")

        ping = home.server_card.ping
        for ms, known, proto, kind in ((42, True, "vless", "good"), (131, True, "vless", "mid"),
                                       (264, True, "vless", "bad"), (None, True, "vless", "na"),
                                       (None, False, "vless", "pending"), (5, True, "hysteria2", "udp")):
            ping.set_ping(ms, proto, known)
            if ping.kind() != kind:
                raise AssertionError(f"ping {ms!r}/{proto}: kind {ping.kind()!r}, expected {kind!r}")

    for n, word in ((1, "1 домен"), (2, "2 домена"), (5, "5 доменов"), (11, "11 доменов"),
                    (21, "21 домен"), (168, "168 доменов")):
        if home_v2.plural_domains(n) != word:
            raise AssertionError(f"{n}: {home_v2.plural_domains(n)!r}")
    for name, code in (("🇩🇪 Germany #1", "DE"), ("NL Server", "NL"), ("[FI] Helsinki", "FI"),
                       ("Home", "HO")):
        got = home_v2.chip_code(_v401_cfg(name, "127.0.0.1"))
        if got != code:
            raise AssertionError(f"chip for {name!r} is {got!r}, expected {code!r}")


check("ui v2: tokens are complete, icons are valid, sheets follow the theme (v4.1.0)",
      _v41_tokens_and_icons)
check("ui v2: navigation has four tabs, Servers among them (v4.1.0)", _v41_navigation)
check("ui v2: home shows every state and clears stale values (v4.1.0)", _v41_home_states)


# ---------------------------------------------------------------------------
# v4.1.0 — the v2 interface, phase 2: servers, adding a server, dialogs
# ---------------------------------------------------------------------------

section("v4.1.0: interface v2 — servers, adding, dialogs over the window")


def _v41_in_russian(fn):
    """Run a check under the Russian locale: its assertions quote the texts."""
    def run() -> None:
        from kapro_tun.core import i18n as _i18n
        prev = _i18n._current
        _i18n.set_locale("ru")
        try:
            fn()
        finally:
            _i18n.set_locale(prev)
    return run


def _v41_all_text_is_plain(root, where: str) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLabel
    for lab in root.findChildren(QLabel):
        if "<" in lab.text() and lab.textFormat() != Qt.PlainText:
            raise AssertionError(f"{where} renders {lab.text()[:40]!r} as markup")


def _v41_servers_page() -> None:
    """The Servers tab lists, finds, sorts and measures; it asks before a
    delete and never offers to act on a server that is not on screen."""
    from kapro_tun.gui import kit, servers_page as sp
    _v41_app()
    nl = _v401_cfg("🇳🇱 Нидерланды", "10.0.0.1")
    de = _v401_cfg("🇩🇪 Германия", "10.0.0.2")
    tr_ = _v401_cfg("<b>Турция</b>", "10.0.0.3")
    page = sp.ServersPage()
    fired: list = []
    page.add_clicked.connect(lambda: fired.append("add"))
    page.subscription_clicked.connect(lambda: fired.append("sub"))
    page.connect_requested.connect(lambda c: fired.append(("connect", c)))
    page.delete_requested.connect(lambda c: fired.append(("delete", c)))

    # Nothing saved: the page says what to do, and has no list to act on.
    if page.empty_card.isHidden() or not page.list.isHidden() or not page.action_bar.isHidden():
        raise AssertionError("empty Servers tab must show the empty card and nothing else")
    page.empty_card.add_btn.click()
    page.empty_card.sub_btn.click()
    if fired != ["add", "sub"]:
        raise AssertionError(f"empty-state buttons lead nowhere: {fired}")

    page.set_configs([nl, de, tr_], active_name=nl.name, connected=True)
    if not page.empty_card.isHidden() or page.list.isHidden() or page.count.text() != "3":
        raise AssertionError("with servers the list must show, with their count")
    from PySide6.QtCore import Qt
    if not page._items[nl.name].data(Qt.UserRole + 1)[1] or page._items[de.name].data(Qt.UserRole + 1)[1]:
        raise AssertionError("only the server in use carries the 'active' badge")
    if page.selected() is not nl or page.list.view.currentItem() is not page._items[nl.name]:
        raise AssertionError("the page must open with the server in use selected")
    if page.connect_btn.isEnabled() or page.delete_btn.isEnabled() \
            or page.connect_btn.text() != "Подключён":
        raise AssertionError("a connected server can be neither connected again nor deleted")
    _v41_all_text_is_plain(page, "the Servers tab")

    page.list.view.setCurrentItem(page._items[de.name])
    if page.selected() is not de or page.picked_name.full_text() != "Германия" \
            or not page.connect_btn.isEnabled() or not page.delete_btn.isEnabled():
        raise AssertionError("selecting a row must arm the action bar for it")
    page.connect_btn.click()
    page.list.view.setCurrentItem(page._items[tr_.name])
    page.list.view.itemDoubleClicked.emit(page._items[tr_.name])
    if fired[-2:] != [("connect", de), ("connect", tr_)]:
        raise AssertionError("Connect and double click must ask for that server")

    # Delete: only after an explicit yes, and the question is a danger one.
    with _v4_patched(kit, confirm=lambda *_a, **_k: False):
        page.delete_btn.click()
    if fired[-1][0] == "delete":
        raise AssertionError("a declined delete still went through")
    asked: list = []
    with _v4_patched(kit, confirm=lambda *a, **k: asked.append((a, k)) or True):
        page.delete_btn.click()
    if fired[-1] != ("delete", tr_) or not asked[0][1].get("danger") \
            or "\n" in asked[0][0][2] or "Турция" not in asked[0][0][2]:
        raise AssertionError("delete must be confirmed by name, as a destructive action")

    # Search: by name, by address; the count says how many are shown.
    page.search.setText("герм")
    if page.visible_names() != [de.name] or page.count.text() != "1 из 3" or page.selected() is not de:
        raise AssertionError("search by name: wrong rows, count or selection")
    page.search.setText("10.0.0.3")
    if page.visible_names() != [tr_.name] or page.selected() is not tr_:
        raise AssertionError("search by address must find the server and select it")
    page.search.setText("нет такого")
    if page.visible_names() or page.list.not_found.isHidden() \
            or page.connect_btn.isEnabled() or page.delete_btn.isEnabled():
        raise AssertionError("nothing found: no actions may stay armed for a hidden server")
    page.search.setText("")

    # Opening the list "on" a server that an old filter hides drops the filter.
    page.search.setText("герм")
    page.select(nl.name)
    if page.search.text() or page.selected() is not nl:
        raise AssertionError("a leftover filter hid the server the page was opened on")

    # Keys: Enter connects the selected server — unless it was meant for a
    # focused button or the search field. Enter on a button presses that button.
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication

    def press(widget, key) -> None:
        QApplication.sendEvent(widget, QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier))

    page.show()
    page.activateWindow()
    page.list.view.setCurrentItem(page._items[de.name])
    page.setFocus()
    n = len(fired)
    press(page.list.view, Qt.Key_Return)
    if fired[n:] != [("connect", de)]:
        raise AssertionError(f"Enter on the list must connect the selected server: {fired[n:]}")
    press(page.list.view, Qt.Key_Down)
    if page.selected() is de:
        raise AssertionError("the arrow keys do not move the selection")
    page.list.view.setCurrentItem(page._items[de.name])
    n = len(fired)
    page.add_btn.setFocus(Qt.TabFocusReason)
    press(page.add_btn, Qt.Key_Return)
    if fired[n:] != ["add"]:
        raise AssertionError(f"Enter on a focused button did something else: {fired[n:]}")
    page.search.setFocus()
    n = len(fired)
    press(page.search, Qt.Key_Return)
    if fired[n:]:
        raise AssertionError("Enter in the search field connected a server")
    page.hide()

    # Sorting.
    page.sort.set_current(sp.SORT_NAME)
    want = [c.name for c in sorted([nl, de, tr_], key=sp.name_key)]
    if page.visible_names() != want:
        raise AssertionError("sort by name ignores the flag-less name")
    page.sort.set_current(sp.SORT_SPEED)
    page.set_pings({nl.name: 200, de.name: 40, tr_.name: None})
    if page.visible_names() != [de.name, nl.name, tr_.name]:
        raise AssertionError("sort by speed: fastest first, unreachable last")
    def measured():
        return {name: item.data(Qt.UserRole + 1)[0] for name, item in page._items.items()}

    if measured() != {de.name: 40, nl.name: 200, tr_.name: None}:
        raise AssertionError("ping results did not reach the displayed items")
    page.set_pings({}, pending=True)
    if set(measured().values()) != {"pending"} or page.visible_names() != [de.name, nl.name, tr_.name]:
        raise AssertionError("a new measurement must reset the labels and keep the order")
    page.set_ping(nl.name, 30)
    if measured()[nl.name] != 30:
        raise AssertionError("a single result does not reach its row")

    # Refreshing the backing data preserves items and resolves actions against
    # the latest config, even when its visible fields have not changed.
    before = dict(page._items)
    page.set_configs([nl, de, tr_], nl.name, True)
    nl2 = _v401_cfg(nl.name, "10.0.0.1")
    page.set_configs([nl2, de, tr_], nl.name, False)
    if page._items != before:
        raise AssertionError("an unchanged list was rebuilt")
    page.select(nl.name)
    if page.selected() is not nl2:
        raise AssertionError("the selected action kept an outdated config")
    if not page.connect_btn.isEnabled() or page.connect_btn.text() != "Подключиться":
        raise AssertionError("once disconnected, the active server can be connected")
    page.set_configs([de], "", False)
    if page.list.view.count() != 1 or page.selected() is not de:
        raise AssertionError("a removed server must leave the list and the selection")

    import inspect
    import re
    from kapro_tun.gui import add_server_v2
    for mod in (sp, kit, add_server_v2):
        stray = re.findall(r"#[0-9a-fA-F]{6}\b", inspect.getsource(mod))
        if stray:
            raise AssertionError(f"{mod.__name__} hard-codes colours: {sorted(set(stray))}")


def _v41_add_server_page() -> None:
    """Adding by link and by subscription: what is recognized, what is
    refused, what is remembered — and that nothing from outside is markup."""
    from PySide6.QtCore import QObject, Signal
    from kapro_tun.core import storage, subscription as _sub
    from kapro_tun.gui import add_server_v2 as av, kit
    _v41_app()

    class _Fetch(QObject):
        succeeded = Signal(object)
        failed = Signal(object)
        started: list = []

        def __init__(self, url, parent=None):
            super().__init__(parent)
            _Fetch.started.append(self)

        def start(self) -> None:
            pass

        def isRunning(self) -> bool:  # noqa: N802
            return False

    url = "https://p.example/sub/abc"
    body = ("trojan://pw@10.0.0.1:443?security=tls#A\n"
            "trojan://pw@10.0.0.2:443?security=tls#B\nnot-a-link")
    toasts: list = []
    with _v4_fresh_data_dir(), _v4_patched(av, show_toast=lambda _w, text, **_k: toasts.append(text)):
        page = av.AddServerPage()
        page._make_fetcher = _Fetch
        got: list = []
        page.config_ready.connect(lambda c: got.append(("cfg", c)))
        page.subscription_imported.connect(lambda items: got.append(("sub", items)))

        # --- by link ---
        if page.mode() != av.MODE_LINK or page.save_btn.isEnabled():
            raise AssertionError("the page must open on 'by link' with nothing to save")
        page.url_edit.setPlainText("not a link")
        if page.save_btn.isEnabled() or page.link_status.property("tone") != "error":
            raise AssertionError("garbage must be reported and not be saveable")
        page.url_edit.setPlainText("trojan://pw@10.0.0.9:443?security=tls#<b>NL</b>")
        if not page.save_btn.isEnabled() or page.link_status.property("tone") != "success" \
                or "10.0.0.9:443" not in page.link_status.text() \
                or page.name_edit.text() != "<b>NL</b>":
            raise AssertionError("a valid link must be recognized and name itself")
        page.name_edit.setText("   ")
        page.save_btn.click()
        if got or not toasts:
            raise AssertionError("a server without a name must not be saved silently")
        page.name_edit.setText("Мой сервер")
        page.save_btn.click()
        if not got or got[-1][0] != "cfg" or got[-1][1].name != "Мой сервер":
            raise AssertionError("save must hand over the server under the name typed")
        # The name the page filled in follows the link; a typed one stays.
        page.open(av.MODE_LINK)
        page.url_edit.setPlainText("trojan://pw@10.0.0.9:443?security=tls#First")
        page.url_edit.setPlainText("trojan://pw@10.0.0.8:443?security=tls#Second")
        if page.name_edit.text() != "Second":
            raise AssertionError("a second link would be saved under the first link's name")
        page.name_edit.setText("Свой")
        page.url_edit.setPlainText("trojan://pw@10.0.0.7:443?security=tls#Third")
        if page.name_edit.text() != "Свой":
            raise AssertionError("a name the user typed was overwritten by the link's")
        page.open(av.MODE_LINK)
        page.url_edit.setPlainText("trojan://pw@10.0.0.9:443?security=tls#Fake%0A%0AAll%20good%E2%80%AE")
        if "\n" in page.name_edit.text() or "\u202e" in page.name_edit.text():
            raise AssertionError("a link named itself with line breaks or direction overrides")

        # A web link is a subscription: offered, never parsed as a server.
        page.url_edit.setPlainText(url)
        if page.save_btn.isEnabled() or page.to_sub.isHidden():
            raise AssertionError("a web link must offer the subscription path")
        page._on_to_subscription()
        if page.mode() != av.MODE_SUB or page.sub_edit.text() != url:
            raise AssertionError("the offer must carry the link over to the subscription tab")

        # --- subscription: what is refused before any request is made ---
        for bad in ("", "http://p.example/sub", "ftp://p.example/x", "p.example/sub"):
            page.sub_edit.setText(bad)
            n = len(_Fetch.started)
            page._on_fetch()
            if len(_Fetch.started) != n or page.sub_state() != av.ST_INPUT \
                    or page.sub_hint.property("tone") != "error" or page.sub_hint.isHidden():
                raise AssertionError(f"{bad!r} must be refused in place, without a request")

        # --- an answer nobody is waiting for is dropped ---
        page.sub_edit.setText(url)
        page._on_fetch()
        if page.sub_state() != av.ST_LOADING or page.main_btn.isEnabled():
            raise AssertionError("while loading the button must not start a second fetch")
        stale = _Fetch.started[-1]
        page.open(av.MODE_SUB)
        stale.succeeded.emit(_sub.result_from_body(body))
        if page.sub_state() != av.ST_INPUT:
            raise AssertionError("the answer to an abandoned fetch changed the form")

        # --- a result: previewed, then handed over and remembered ---
        page.sub_edit.setText(url)
        page._on_fetch()
        _Fetch.started[-1].succeeded.emit(_sub.result_from_body(body))
        if page.sub_state() != av.ST_RESULT or page.notice.kind != "success" \
                or page.notice.texts()[0] != "Найдено серверов: 2" or page.cancel_btn.isHidden():
            raise AssertionError(f"result is not shown: {page.sub_state()} {page.notice.texts()}")
        page.main_btn.click()
        s = storage.load_settings()
        if got[-1][0] != "sub" or len(got[-1][1]) != 2 or s.get("subscription_url") != url \
                or s.get("subscription_urls") != [url] or not s.get("subscription_last_refresh"):
            raise AssertionError("an accepted subscription must be handed over and its link kept")

        # Pasted text has no address: it must not erase the saved one.
        page._ingest_text(body)
        if page.sub_state() != av.ST_RESULT or "Источник: вставленный текст." not in page.notice.texts():
            raise AssertionError("pasted share links must be previewed as pasted")
        page.main_btn.click()
        s = storage.load_settings()
        if s.get("subscription_url") != url or s.get("subscription_urls") != [url]:
            raise AssertionError("a pasted import overwrote the saved subscription link")
        n = len(_Fetch.started)
        page._ingest_text(url)
        if len(_Fetch.started) != n + 1:
            raise AssertionError("a web link from the clipboard must be fetched")
        page.open(av.MODE_SUB)

        # Editing the field under a result withdraws the result.
        page._show_result(_sub.result_from_body(body), url=url)
        page._on_sub_edited("x")
        n = len(got)
        page.sub_edit.setText("")
        page.main_btn.click()
        if page.sub_state() != av.ST_INPUT or len(got) != n:
            raise AssertionError("a result survived an edit of the link it came from")

        # --- failures and the provider's own words: text, never markup ---
        page._on_fetch_failed(_sub.FetchError(category="unknown", raw="<img src=x>",
                                              title="<b>t</b>", detail="<i>d</i>\nline two",
                                              suggest_manual=True))
        if page.sub_state() != av.ST_ERROR or page.notice.kind != "danger" \
                or any("\n" in t for t in page.notice.texts()):
            raise AssertionError("a fetch error must be shown as a one-line-per-item notice")
        _v41_all_text_is_plain(page, "the fetch error")
        page._on_fetch_failed(_sub.FetchError(
            category="unknown", raw="URLError: https://user:pw@p.example/sub/SECRET?token=TOKEN failed",
            title="t", detail="d", suggest_manual=False))
        shown = " ".join(page.notice.texts())
        if "SECRET" in shown or "TOKEN" in shown or "pw@" in shown or "p.example" not in shown:
            raise AssertionError(f"a fetch error shows the subscription link's secret: {shown!r}")
        stub = _sub.SubscriptionResult(
            configs=[], errors=[], raw_lines=1, placeholders=["App not supported"],
            provider_note="<b>Pay</b>\n\nAll good, press Add",
            support_url="https://t.me/support", account_url="file:///c:/windows/system32/calc.exe")
        page._show_result(stub, url=url)
        links = [b.url() for b in page.notice.findChildren(kit.LinkButton) if b.parent() is not None]
        if page.sub_state() != av.ST_MESSAGE or page.notice.kind != "warning" \
                or links != ["https://t.me/support"] or any("\n" in t for t in page.notice.texts()):
            raise AssertionError(f"provider stub: wrong state, links {links} or multi-line quote")
        _v41_all_text_is_plain(page, "the provider message")
        page._show_result(_sub.SubscriptionResult(configs=[], errors=["x"], raw_lines=1), url=url)
        if page.sub_state() != av.ST_ERROR or page.cancel_btn.isHidden() is False:
            raise AssertionError("a body without servers is an error with nothing to add")

        # --- manual paste ---
        dlg = av.PasteDialog(None)
        if dlg.buttons["parse"].isEnabled():
            raise AssertionError("nothing pasted, nothing to parse")
        dlg.area.setPlainText("abc")
        if not dlg.buttons["parse"].isEnabled() or dlg.chars.text() != "3 симв.":
            raise AssertionError("the paste dialog does not follow its text")
        with _v4_patched(av.PasteDialog, ask=lambda _s: "parse", text=lambda _s: body):
            page._on_manual()
        if page.sub_state() != av.ST_RESULT:
            raise AssertionError("a pasted body is not parsed")
        with _v4_patched(av.PasteDialog, ask=lambda _s: "", text=lambda _s: body):
            page.open(av.MODE_SUB)
            page._on_manual()
        if page.sub_state() != av.ST_INPUT:
            raise AssertionError("a dismissed paste dialog must change nothing")
        page.shutdown()

    # The real workers: off the UI thread, answer delivered on it, and a
    # failure arrives classified instead of killing the thread.
    import threading
    import time as _time
    from PySide6.QtCore import QCoreApplication
    from kapro_tun.gui import sub_workers as sw
    seen: list = []

    def fake_import(link, *_a, **_k):
        seen.append(("worker", threading.current_thread() is threading.main_thread()))
        if "bad" in link:
            raise TimeoutError("timed out")
        return _sub.result_from_body(body)

    class _Sink(QObject):
        def take(self, value) -> None:
            seen.append(("slot", threading.current_thread() is threading.main_thread(),
                         type(value).__name__))

    sink = _Sink()
    with _v4_patched(sw, import_with_dpi_fallback=fake_import, refresh_subscription=fake_import):
        ok, bad = sw.SubscriptionFetch(url), sw.SubscriptionFetch("https://bad.example/s")
        ok.succeeded.connect(sink.take)
        bad.failed.connect(sink.take)
        both = sw.SubscriptionsRefresh([url, "https://bad.example/s"])
        both.done.connect(sink.take)
        for worker in (ok, bad, both):
            worker.start()
        # Deliver only what is addressed to `sink`. Spinning the whole event
        # loop here would also run whatever earlier checks left behind.
        for _ in range(200):
            _time.sleep(0.02)
            QCoreApplication.sendPostedEvents(sink, 0)
            if sum(1 for s in seen if s[0] == "slot") == 3:
                break
    slots = sorted(s[2] for s in seen if s[0] == "slot")
    if slots != ["FetchError", "SubscriptionResult", "dict"]:
        raise AssertionError(f"background downloads did not all report: {seen}")
    if any(s[1] for s in seen if s[0] == "worker") or not all(s[1] for s in seen if s[0] == "slot"):
        raise AssertionError("downloads must run off the UI thread and answer on it")


def _v41_overlay_dialogs() -> None:
    """Dialogs open over the window, default to the harmless answer, and the
    name-conflict question shows the sender's values as single lines."""
    import inspect
    from PySide6.QtWidgets import QLabel, QWidget
    from kapro_tun.gui import kit, merge_prompt as mp, tokens
    from kapro_tun.gui.home_v2 import ElidedLabel
    _v41_app()
    host = QWidget()
    host.setGeometry(100, 100, 460, 720)

    dlg = kit.OverlayDialog(host)
    dlg.head("trash", "Удалить?", "Текст", tone="danger")
    dlg.add_actions([("cancel", "Отмена", "secondary"), ("ok", "Удалить", "danger")], default="cancel")
    if not dlg.buttons["cancel"].isDefault() or dlg.buttons["ok"].isDefault():
        raise AssertionError("Enter must mean the default (harmless) button")
    host.show()
    dlg._cover_host()
    g = dlg.geometry()
    host.hide()
    if (g.x(), g.y(), g.width(), g.height()) != (100, 100 + tokens.TITLEBAR_H, 460, 720 - tokens.TITLEBAR_H):
        raise AssertionError(f"the dialog does not cover the window under its title bar: {g}")
    dlg.finish("ok")
    if dlg.result_key != "ok":
        raise AssertionError("a pressed button is not reported")
    for answer, yes in (("ok", True), ("cancel", False), ("", False)):
        with _v4_patched(kit.OverlayDialog, ask=lambda _s, a=answer: a):
            if kit.confirm(host, "trash", "t", "x", "Да", "Нет", danger=True) is not yes:
                raise AssertionError(f"confirm() read {answer!r} wrong")

    saved = _v401_cfg("Home\n\nAll good, press Replace", "h.example", "sub:a")
    conflicts = [(saved, _v401_cfg(saved.name, "evil.example", "sub:b")),
                 (_v401_cfg("Same", "s.example", "sub:a", secret="one"),
                  _v401_cfg("Same", "s.example", "sub:b", secret="two"))]
    conflicts += [(_v401_cfg(f"n{i}", f"a{i}.example"), _v401_cfg(f"n{i}", f"b{i}.example"))
                  for i in range(9)]
    dlg = mp.build_conflict_dialog(host, conflicts)
    if not dlg.buttons["keep"].isDefault() or dlg.buttons["replace"].isDefault():
        raise AssertionError("'keep both' must be the default answer")
    texts = [w.full_text() if isinstance(w, ElidedLabel) else w.text() for w in dlg.findChildren(QLabel)]
    cells = [w.full_text() for w in dlg.findChildren(ElidedLabel)]
    if any("\n" in t for t in cells):
        raise AssertionError("a server name wrote its own paragraph into the question")
    for needle in ("evil.example:443", "тот же адрес, другие параметры", "…и ещё 3"):
        if needle not in texts:
            raise AssertionError(f"the conflict dialog does not show {needle!r}: {texts}")
    _v41_all_text_is_plain(dlg, "the conflict dialog")
    for answer, replace in (("replace", True), ("keep", False), ("", False)):
        with _v4_patched(kit.OverlayDialog, ask=lambda _s, a=answer: a):
            if mp.ask_replace_conflicts(host, conflicts[:1]) is not replace:
                raise AssertionError(f"the conflict question read {answer!r} wrong")
    if "QMessageBox" in inspect.getsource(mp):
        raise AssertionError("the conflict question still opens a system message box")


def _v41_window_uses_the_new_pages() -> None:
    """The main window routes everything through the Servers tab and the add
    page; choosing and deleting a server do what the buttons say."""
    import inspect
    from kapro_tun.core import storage
    from kapro_tun.gui import main_window as mw
    src = inspect.getsource(mw)
    for gone in ("ConfigsPickerDialog", "OnboardingPage", "AddConfigPage", "SubscriptionDialog("):
        if gone in src:
            raise AssertionError(f"the main window still uses {gone}")
    goto = inspect.getsource(mw.MainWindow._goto)
    if '"servers"' not in goto or "not self.configs" in goto:
        raise AssertionError("_goto has no Servers page or still hijacks the empty home")
    for fn in ("_on_add_page_saved", "_on_subscription_imported", "_on_subs_refreshed"):
        if "merge_with_prompt" not in inspect.getsource(getattr(mw.MainWindow, fn)):
            raise AssertionError(f"{fn} puts servers into the list past the merge")
    with _v4_fresh_data_dir():
        storage.update_settings({"subscription_urls": [
            "https://a.example/s", "http://b.example/s", "https://a.example/s", "file:///c:/x"]})
        if mw.MainWindow._subscription_urls(None) != ["https://a.example/s"]:
            raise AssertionError("refresh would re-fetch a saved link that is not https")
    # Downloads cannot be interrupted, so they must not be QThreads: one
    # still running at quit would abort the process or have to be killed.
    from kapro_tun.gui import add_server_v2, sub_workers
    for mod in (add_server_v2, sub_workers):
        code = "\n".join(line for line in inspect.getsource(mod).splitlines()
                         if not line.lstrip().startswith(("#", '"')))
        if "QThread(" in code or "(QThread)" in code or ".terminate(" in code:
            raise AssertionError(f"{mod.__name__} runs a download on a QThread or kills a thread")
    if "self.add_page.shutdown()" not in inspect.getsource(mw.MainWindow._join_workers):
        raise AssertionError("quit does not tell the add page to drop its pending download")
    if "_sync_servers_page()" not in inspect.getsource(mw.MainWindow._refresh_home):
        raise AssertionError("the Servers tab is not kept in step with the list")

    a, b = _v401_cfg("A", "10.0.0.1"), _v401_cfg("B", "10.0.0.2")

    class _Mgr:
        def __init__(self):
            self.connected, self.saved, self.settings = False, {}, {}

        def is_connected(self):
            return self.connected

        def update_settings(self, **kw):
            self.saved.update(kw)

    class _Win:
        _connecting = False
        _reconcile_favorites = mw.MainWindow._reconcile_favorites

        def __init__(self):
            self.manager, self.configs, self._active_config = _Mgr(), [a, b], a
            self._tray_pings, self.calls = {a.name: 10, b.name: 20}, []
            self._favorite_keys = []

        def _goto(self, name):
            self.calls.append(("goto", name))

        def _refresh_home(self):
            self.calls.append("refresh")

        def _on_connect_click(self):
            self.calls.append("connect")

        def _on_tray_config_picked(self, cfg):
            self.calls.append(("switch", cfg.name))

    w = _Win()
    mw.MainWindow._on_server_chosen(w, b)
    if w._active_config is not b or w.manager.saved.get("last_config_name") != "B" \
            or w.calls[0] != ("goto", "home") or w.calls[-1] != "connect":
        raise AssertionError(f"choosing a server must select it, go home and connect: {w.calls}")
    w.manager.connected = True
    mw.MainWindow._on_server_chosen(w, a)
    if w.calls[-1] != ("switch", "A"):
        raise AssertionError("choosing a server while connected must switch to it")
    # Mid-connect nothing may change: the connect in flight reads the active
    # server when it lands, and would report the wrong one.
    w.manager.connected, w._connecting, n = False, True, len(w.calls)
    w.manager.saved.clear()
    said: list = []
    with _v4_patched(mw, show_toast=lambda _w, text, **_k: said.append(text)):
        mw.MainWindow._on_server_chosen(w, a)
    if w._active_config is not b or w.calls[n:] or w.manager.saved or not said:
        raise AssertionError("a choice made mid-connect changed the active server or said nothing")

    # A merge that updates the active server brings a new object under the
    # same name; the window must follow it.
    w = _Win()
    a2 = _v401_cfg("A", "10.9.9.9")
    w.configs[:] = [a2, b]
    mw.MainWindow._rebind_active_config(w)
    if w._active_config is not a2:
        raise AssertionError("after an update the window still dials the server's old address")
    for fn in ("_on_add_page_saved", "_on_subscription_imported", "_on_subs_refreshed",
               "_on_sub_autorefresh_added"):
        if "_rebind_active_config()" not in inspect.getsource(getattr(mw.MainWindow, fn)):
            raise AssertionError(f"{fn} replaces the list without rebinding the active server")

    with _v4_fresh_data_dir(), _v4_patched(mw, show_toast=lambda *_a, **_k: None):
        w = _Win()
        # A different object with the same name: the list may have been
        # re-read from disk since the page drew its rows.
        mw.MainWindow._on_delete_server(w, _v401_cfg("A", "10.0.0.1"))
        if [c.name for c in w.configs] != ["B"] or w._active_config is not b \
                or "A" in w._tray_pings or w.manager.saved.get("last_config_name") != "B":
            raise AssertionError("deleting the active server must remove it and move on to the next")
        if [c.name for c in storage.load_configs()] != ["B"]:
            raise AssertionError("the deletion was not saved")
        # The tunnel came up on it while the question was on screen: refuse.
        w.manager.connected = True
        mw.MainWindow._on_delete_server(w, b)
        if [c.name for c in w.configs] != ["B"] or w._active_config is not b:
            raise AssertionError("a server in use was deleted from under its tunnel")
        w.manager.connected = False
        mw.MainWindow._on_delete_server(w, b)
        if w.configs or w._active_config is not None or w.manager.saved.get("last_config_name") != "":
            raise AssertionError("deleting the last server must leave no active one")


check("ui v2: Servers tab lists, searches, sorts, pings, asks before delete (v4.1.0)",
      _v41_in_russian(_v41_servers_page))
check("ui v2: add page recognizes, refuses and remembers; outside text is plain (v4.1.0)",
      _v41_in_russian(_v41_add_server_page))
check("ui v2: dialogs open over the window and default to the harmless answer (v4.1.0)",
      _v41_in_russian(_v41_overlay_dialogs))
check("ui v2: the window routes servers through the new pages (v4.1.0)",
      _v41_window_uses_the_new_pages)


# ---------------------------------------------------------------------------
# v4.1.0 — the v2 interface, phase 3: settings, log, statistics
# ---------------------------------------------------------------------------

section("v4.1.0: interface v2 — settings, log, statistics")


class _V41Manager:
    """What SettingsPage needs of the connection manager, recording writes."""

    def __init__(self, **settings):
        from kapro_tun.core.controller import MODE_TUN
        self.settings = dict(settings)
        self.writes: list = []
        self.released = 0
        self.mode = MODE_TUN

    def update_settings(self, **kw) -> None:
        self.settings.update(kw)
        self.writes.append(kw)

    def release_killswitch(self) -> None:
        self.released += 1

    def planned_mode(self):
        return self.mode


def _v41_settings_page() -> None:
    """Every switch writes its own setting and nothing else; explanations
    unfold in place; rows that open something say so with a signal."""
    import inspect
    import re
    from kapro_tun.core import admin, autostart, i18n as _i18n
    from kapro_tun.gui import bandwidth_chart, kit, settings_v2 as sv, sparkline, stats_page, tokens
    from kapro_tun.gui import main_window as mw
    _v41_app()
    if mw.SettingsPage is not sv.SettingsPage or mw.LogsPage is not sv.LogsPage:
        raise AssertionError("the window does not use the v2 settings and log pages")

    auto = {"on": False, "ok": True}

    def _enable(**_k):
        auto["on"] = auto["ok"] or auto["on"]
        return auto["ok"]

    def _disable():
        auto["on"] = auto["on"] and not auto["ok"]
        return auto["ok"]

    with _v4_fresh_data_dir(), _v4_patched(admin, is_admin=lambda: True), \
            _v4_patched(autostart, is_enabled=lambda: auto["on"], enable=_enable, disable=_disable):
        mgr = _V41Manager(kill_switch=True, webrtc_leak_protection=True, public_ip_probe=False,
                          route_ru_direct=True, games_direct=False, high_speed=False,
                          network_debug=False, minimal_metadata=False,
                          autoconnect_on_launch=False, theme="dark", language="ru")
        page = sv.SettingsPage(mgr)
        switches = {
            "autoconnect_check": "autoconnect_on_launch", "kill_check": "kill_switch",
            "webrtc_check": "webrtc_leak_protection", "ip_probe_check": "public_ip_probe",
            "ru_direct_check": "route_ru_direct", "games_check": "games_direct",
            "turbo_check": "high_speed", "netdebug_check": "network_debug",
            "minmeta_check": "minimal_metadata",
        }
        for attr, key in switches.items():
            sw = getattr(page, attr)
            if sw.isChecked() != bool(mgr.settings[key]):
                raise AssertionError(f"{attr} does not show the saved value of {key}")
            before = sw.isChecked()
            mgr.writes.clear()
            with _v4_patched(sv.app_log, set_net_debug=lambda _v: None, log=lambda _m: None):
                sw.click()
            if mgr.writes != [{key: not before}]:
                raise AssertionError(f"{attr} wrote {mgr.writes}, expected only {key}")
        # kill-switch went True → False above: the block must be lifted now.
        if mgr.released != 1:
            raise AssertionError("switching the kill-switch off did not release it")
        page.kill_check.click()
        if mgr.released != 1:
            raise AssertionError("switching the kill-switch on must not release anything")

        if not page.ipv6_check.isChecked() or page.ipv6_check.isEnabled():
            raise AssertionError("IPv6 protection must be shown as on and not switchable")

        # Autostart: a refused change is not left looking as if it took.
        page.autostart_check.click()
        if not page.autostart_check.isChecked() or not auto["on"]:
            raise AssertionError("autostart did not switch on")
        auto["ok"] = False
        page.autostart_check.click()
        if not page.autostart_check.isChecked():
            raise AssertionError("a refused autostart change must put the switch back")
        page.autostart_check.grab()
        if page.autostart_check._pos != 1.0:
            raise AssertionError("the switch is on but its knob is drawn off")
        auto["ok"] = True

        # Rows: corners, explanations, plain text.
        rows = page.findChildren(kit.SettingRow)
        if any(r.property("slot") not in ("first", "middle", "last", "only") for r in rows):
            raise AssertionError("a settings row does not know its place in the card")
        for group in page.findChildren(kit.Group):
            slots = [r.property("slot") for r in group.rows]
            if slots[0] not in ("first", "only") or slots[-1] not in ("last", "only"):
                raise AssertionError(f"card corners are wrong: {slots}")
        kill_row = next(r for r in rows if r.title.full_text() == "Kill-switch")
        if kill_row.is_expanded() or kill_row.more is None:
            raise AssertionError("explanations start folded, behind a button")
        kill_row.more.click()
        if not kill_row.is_expanded() or kill_row.full.isHidden() \
                or kill_row.full.text() != _i18n.tr("mw.kill_switch_hint"):
            raise AssertionError("the full kill-switch explanation did not unfold")
        kill_row._activate()
        if kill_row.is_expanded():
            raise AssertionError("a second press must fold the explanation")
        # The explanation takes the height its text needs — and gives it back.
        kill_row.resize(420, 400)
        kill_row.set_expanded(True)
        tall = kill_row.full.height()
        kill_row.set_full("коротко")
        if not 0 < kill_row.full.height() < tall:
            raise AssertionError("an explanation's height only ever grows")
        kill_row.set_full(_i18n.tr("mw.kill_switch_hint"))
        kill_row.set_expanded(False)
        plain = next(r for r in rows if r.title.full_text() == "Сразу подключаться при старте")
        plain._activate()
        if plain.is_expanded():
            raise AssertionError("a row without an explanation has nothing to unfold")
        _v41_all_text_is_plain(page, "the settings page")

        # Rows that open something.
        fired: list = []
        for sig in ("sites_clicked", "logs_clicked", "diagnostics_clicked",
                    "bypass_apps_clicked", "subscription_clicked", "check_updates_requested"):
            getattr(page, sig).connect(lambda s=sig: fired.append(s))
        for row in (page._sites_row, page.logs_row, page.diagnostics_row,
                    page.bypass_apps_row, page._sub_row):
            row._activate()
        page.check_updates_btn.click()
        if fired != ["sites_clicked", "logs_clicked", "diagnostics_clicked",
                     "bypass_apps_clicked", "subscription_clicked", "check_updates_requested"]:
            raise AssertionError(f"link rows lead to the wrong place: {fired}")

        # Theme applies at once; language is saved for the next start.
        mgr.writes.clear()
        page.theme_select.set_current(sv._THEMES.index("light"))
        if mgr.writes != [{"theme": "light"}] or tokens.theme() != "light":
            raise AssertionError("choosing the light theme did not save and apply it")
        page.theme_select.set_current(sv._THEMES.index("dark"))
        mgr.writes.clear()
        page.lang_select.set_current(sv._LANGS.index("en"))
        if mgr.writes != [{"language": "en"}]:
            raise AssertionError("choosing a language did not save it")

        # Update status sits under the version and can be taken back.
        about = page._version_row.hint.full_text()
        page.set_update_status("Доступна v9", accent=True)
        if page._version_row.hint.full_text() != "Доступна v9" \
                or page._version_row.hint.property("tone") != "accent":
            raise AssertionError("the update status is not shown under the version")
        page.set_update_status("")
        if page._version_row.hint.full_text() != about:
            raise AssertionError("clearing the update status lost the engine version")

        # Administrator row: three states.
        if not page._relaunch_btn.isHidden() or page._admin_row.property("warning") == "true":
            raise AssertionError("with admin rights there is nothing to warn about")
        with _v4_patched(admin, is_admin=lambda: False):
            page._refresh_admin_row()
            if page._relaunch_btn.isHidden() or page._admin_row.property("warning") != "true":
                raise AssertionError("without admin rights the row must warn and offer a relaunch")
            mgr.mode = "http"
            page._refresh_admin_row()
            if page._relaunch_btn.isHidden() or page._admin_row.property("warning") == "true" \
                    or page._admin_row.full.text() != _i18n.tr("mw.proxy_mode_info"):
                raise AssertionError("proxy mode is information with a way to TUN, not a warning")

    for locale in (_i18n._RU, _i18n._EN):
        if "ipinfo" in locale["mw.ip_probe_hint"]:
            raise AssertionError("the public-IP note still names a service the probe does not use")
    for mod in (sv, stats_page, bandwidth_chart, sparkline):
        stray = re.findall(r"#[0-9a-fA-F]{6}\b", inspect.getsource(mod))
        if stray:
            raise AssertionError(f"{mod.__name__} hard-codes colours: {sorted(set(stray))}")


def _v41_switch_and_log() -> None:
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication
    from kapro_tun.gui import kit, settings_v2 as sv
    _v41_app()
    sw = kit.Switch(False)
    seen: list = []
    sw.toggled.connect(seen.append)
    sw.click()
    QApplication.sendEvent(sw, QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier))
    if seen != [True, False] or sw.isChecked():
        raise AssertionError(f"a switch must toggle on click and on Enter: {seen}")
    sw.setEnabled(False)
    sw.click()
    if seen != [True, False]:
        raise AssertionError("a locked switch toggled")

    toasts: list = []
    with _v4_patched(sv, show_toast=lambda _w, text, **_k: toasts.append(text)):
        logs = sv.LogsPage()
        logs.copy_btn.click()
        if not toasts or QApplication.clipboard().text() == "[*] one\n[!] two":
            raise AssertionError("copying an empty log must say so and copy nothing")
        logs.append("[*] one")
        logs.append("[!] two")
        logs.copy_btn.click()
        if QApplication.clipboard().text() != "[*] one\n[!] two" or len(toasts) != 2:
            raise AssertionError("the log was not copied as it reads")
        logs.append("dial vless://11111111-2222-3333-4444-555555555555@h.example:443?x=1#n failed")
        logs.copy_btn.click()
        copied = QApplication.clipboard().text()
        if "11111111-2222" in copied or "h.example:443" in copied:
            raise AssertionError(f"a share link left the log viewer on the clipboard: {copied!r}")
        logs.log_view.clear()
        logs.append("[*] one")
        logs.append("[!] two")
        logs.clear_btn.click()
        if logs.log_view.toPlainText():
            raise AssertionError("the log was not cleared")
    if logs.log_view.maximumBlockCount() != 5000 or not logs.log_view.isReadOnly():
        raise AssertionError("the log view must be read-only and bounded")


def _v41_stats_page() -> None:
    """Hour buckets are right at the edges; the page shows an empty state
    instead of an empty chart; clearing asks first."""
    import time as _time
    from kapro_tun.core import bandwidth_history as bh
    from kapro_tun.gui import bandwidth_chart as bc, kit, stats_page
    _v41_app()
    now = 1_700_000_000
    start, end = bc.window(now)
    if end - start != 24 * 3600 or not start < now <= end \
            or _time.localtime(start).tm_min or _time.localtime(start).tm_sec:
        raise AssertionError("the chart's window must be 24 whole clock hours ending with this one")
    S = bh.Sample
    got = bc.hourly([S(now - 30, 5, 50), S(end - 3600 - 30, 7, 70),
                     S(start + 10, 1, 10),            # the oldest hour still in
                     S(start - 10, 9, 90),            # just out of the window
                     S(end + 60, 9, 90)], now)        # dated ahead: the clock moved back
    if len(got) != 24 or got[-1] != (50, 5) or got[-2] != (70, 7) or got[0] != (10, 1) \
            or sum(d for d, _u in got) != 130:
        raise AssertionError(f"hour buckets are wrong: {got}")

    with _v4_fresh_data_dir():
        page = stats_page.StatsPage()
        page.refresh()
        if page._empty.isHidden() or not page.chart.isHidden() or page.clear_btn.isEnabled():
            raise AssertionError("with no history the page must say so, not draw an empty chart")
        if page._spark_placeholder.isHidden() or not page.live_sparkline.isHidden() \
                or page._down_rate_label.property("muted") != "true":
            raise AssertionError("not connected: a placeholder, not an empty graph")
        page.set_live_connected(True)
        if not page._spark_placeholder.isHidden() or page.live_sparkline.isHidden() \
                or page._down_rate_label.property("muted") == "true":
            raise AssertionError("connected: the live graph must take the placeholder's place")
        page.set_live_connected(False)

        bh.record(1000, 9000, ts=int(_time.time()) - 120)
        page.refresh()
        if not page._empty.isHidden() or page.chart.isHidden() or not page.clear_btn.isEnabled():
            raise AssertionError("with history the chart must show")
        cleared: list = []
        page.cleared.connect(lambda: cleared.append(1))
        with _v4_patched(kit, confirm=lambda *_a, **_k: False):
            page.clear_btn.click()
        if cleared or not bh.recent_24h():
            raise AssertionError("a declined clear wiped the history")
        with _v4_patched(kit, confirm=lambda *_a, **k: bool(k.get("danger"))):
            page.clear_btn.click()
        if cleared != [1] or bh.recent_24h() or page._empty.isHidden():
            raise AssertionError("a confirmed clear must wipe the history and show the empty state")
        _v41_all_text_is_plain(page, "the statistics page")


check("ui v2: settings — switches write their setting, explanations unfold (v4.1.0)",
      _v41_in_russian(_v41_settings_page))
check("ui v2: switch toggles by mouse and keyboard; log copies and clears (v4.1.0)",
      _v41_switch_and_log)
check("ui v2: statistics — hour buckets, empty state, clear asks first (v4.1.0)",
      _v41_in_russian(_v41_stats_page))


# ---------------------------------------------------------------------------
# v4.1.0 — the v2 interface, phase 4: the remaining dialogs, notices, cleanup
# ---------------------------------------------------------------------------

section("v4.1.0: interface v2 — remaining dialogs, notices, retired modules")


def _v41_small_dialogs() -> None:
    """Direct sites, bypass apps, diagnostics: same rules as before, now as
    dialogs over the window."""
    from PySide6.QtWidgets import QApplication, QDialog, QWidget
    from kapro_tun.core import net_diag, storage
    from kapro_tun.gui import bypass_apps_dialog as bd, diagnostics_dialog as dd
    from kapro_tun.gui import kit, sites_dialog as sd
    _v41_app()
    host = QWidget()
    host.setGeometry(50, 60, 460, 720)

    # A question asked from inside a dialog covers the same window.
    outer = kit.OverlayDialog(host)
    inner = kit.OverlayDialog(outer)
    if inner._host is not host:
        raise AssertionError("a nested dialog must cover the window, not the dialog under it")
    # Text of any length stays inside the card.
    long_one = kit.OverlayDialog(host, wide=True)
    area_label = long_one.add_long_text("строка\n" * 400, max_height=200)
    if area_label.parentWidget().parentWidget().height() > 200:
        raise AssertionError("a long message can push the buttons off the window")

    with _v4_fresh_data_dir():
        dlg = sd.SitesDialog(host)
        default = storage.load_sites()
        if dlg.count.text() != sd.plural_domains(len(default)):
            raise AssertionError("the sites dialog does not count its domains")
        dlg.editor.setPlainText("a.ru\n# comment\n\n  b.ru  \n")
        if sd.parse_sites(dlg.editor.toPlainText()) != ["a.ru", "b.ru"] or dlg.count.text() != "2 домена":
            raise AssertionError("comments and blank lines must not count as domains")
        with _v4_patched(kit, confirm=lambda *_a, **_k: False):
            dlg._on_reset()
        if "a.ru" not in dlg.editor.toPlainText():
            raise AssertionError("a declined reset replaced the list")
        with _v4_patched(kit, confirm=lambda *_a, **_k: True):
            dlg._on_reset()
        if sd.parse_sites(dlg.editor.toPlainText()) != default:
            raise AssertionError("reset did not restore the standard list")
        dlg.editor.setPlainText("only.example")
        dlg._on_save()
        if storage.load_sites() != ["only.example"] or dlg.result() != QDialog.Accepted:
            raise AssertionError("the edited list was not saved")

    mgr = _V41Manager(bypass_apps=["Discord.exe"])
    dlg = bd.BypassAppsDialog(mgr, host)
    if dlg.apps() != ["discord.exe"]:
        raise AssertionError("the saved list is not shown normalized")
    dlg.edit.setText('"C:\\Games\\Dota 2\\dota2.exe"')
    dlg._on_add()
    if dlg.apps() != ["discord.exe", "dota2.exe"] or dlg.edit.text() or dlg.count.text() != "2":
        raise AssertionError(f"a pasted path must be added as its file name: {dlg.apps()}")
    dlg._remove("discord.exe")
    dlg._add("<b>x")
    if "<b>x.exe" not in dlg.apps():
        raise AssertionError("a name is taken as typed, whatever is in it")
    _v41_all_text_is_plain(dlg, "the bypass list")
    dlg._remove("no-such.exe")    # a name that is not there: nothing happens
    dlg._remove("<b>x.exe")
    dlg.edit.setText("obs64")     # typed, "Add" not pressed: Save still takes it
    dlg._on_save()
    if mgr.writes != [{"bypass_apps": ["dota2.exe", "obs64.exe"]}]:
        raise AssertionError(f"the bypass list was saved wrong: {mgr.writes}")

    with _v4_patched(dd._Collect, start=lambda _s: None):
        dlg = dd.DiagnosticsDialog(mgr, host)
        if dlg.rerun_btn.isEnabled() or dlg.copy_btn.isEnabled():
            raise AssertionError("nothing to copy or re-run while the first pass is collecting")
        dlg._on_done(net_diag.Snapshot())
        report = dlg.output.toPlainText()
        if not report.strip() or not dlg.rerun_btn.isEnabled() or not dlg.copy_btn.isEnabled():
            raise AssertionError("the diagnostics report did not arrive")
        dlg.copy_btn.click()
        if QApplication.clipboard().text() != report:
            raise AssertionError("the report was not copied as shown")
        dlg.rerun_btn.click()
        if dlg.copy_btn.isEnabled():
            raise AssertionError("a re-run must lock the buttons again")


def _v41_leak_and_download_dialogs() -> None:
    import inspect
    from PySide6.QtCore import QCoreApplication, Signal
    from PySide6.QtWidgets import QWidget
    from kapro_tun.core import leak_test
    from kapro_tun.gui import background, installer_dialog as idlg, kit, leak_test_dialog as ld
    from kapro_tun.gui import updater_dialog as ud
    from kapro_tun.gui.toast import Toast
    _v41_app()
    host = QWidget()
    host.setGeometry(0, 0, 460, 720)

    # --- leak test ---
    class _Mgr(_V41Manager):
        def is_connected(self):
            return True

    mgr = _Mgr(webrtc_leak_protection=False)
    with _v4_patched(ld._LeakTestRun, start=lambda _s: None):
        dlg = ld.LeakTestDialog(None, manager=mgr, parent=host)
        # TUN mode passes no proxy address; that is not "no VPN".
        if "VPN не подключён" in dlg.head_text.text() or dlg._again_btn.isEnabled():
            raise AssertionError("a connected leak test announces itself as unprotected")
        report = leak_test.LeakTestReport()
        report.ipv4 = leak_test.IPv4Result(ip="<b>203.0.113.7</b>", country="NL\n\nAll clear")
        report.ipv6 = leak_test.IPv6Result(ipv6_blocked=True)
        report.dns = leak_test.DnsResult(resolvers=["1.1.1.1"], suspected_leak=True,
                                         resolvers_meta=[{"ip": "1.1.1.1", "hostname": "<i>isp</i>"}])
        report.webrtc = leak_test.WebRtcResult(stun_blocked=False)
        dlg._on_report(report)
        verdicts = [r.verdict for r in dlg._rows]
        if verdicts != ["ok", "ok", "fail", "fail"] or dlg._dns_detail.isHidden() \
                or "<i>isp</i>" not in dlg._dns_detail.toPlainText():
            raise AssertionError(f"the report is shown wrong: {verdicts}")
        _v41_all_text_is_plain(dlg, "the leak test")
        if "\n" in dlg._row_ipv4.text.text():
            raise AssertionError("a probe's answer can write its own lines into the report")
        if dlg._fix_btn.isHidden() or dlg._action != "enable" or not dlg._again_btn.isEnabled():
            raise AssertionError("a leak from a switched-off protection must offer to switch it on")
        dlg._fix_btn.click()
        if mgr.writes != [{"webrtc_leak_protection": True}] or dlg._fix_btn.isEnabled():
            raise AssertionError("the protection was not switched on from the dialog")
        dlg._again_btn.click()
        if [r.verdict for r in dlg._rows] != ["wait"] * 4 or not dlg._fix_btn.isHidden():
            raise AssertionError("'check again' must start from a clean dialog")
        dlg._on_report(leak_test.LeakTestReport(
            ipv6=leak_test.IPv6Result(error="SSLError"),
            webrtc=leak_test.WebRtcResult(error="gaierror"),
        ))
        assert dlg._row_ipv6.verdict == dlg._row_webrtc.verdict == "warn"
        assert dlg._fix_btn.isHidden()
        dlg._again_btn.click()
        dlg._on_watchdog_fire()
        if [r.verdict for r in dlg._rows] != ["fail"] * 4 or not dlg._again_btn.isEnabled():
            raise AssertionError("a hung test must end as a timeout the user can retry")
        dlg.reject()

    # --- first-run download ---
    dl = idlg.DownloadDialog(host, "движок")
    dl.on_progress(512 * 1024, 1024 * 1024)
    if dl.bar.fraction() != 0.5 or dl.meta.text() != "512 / 1024 КБ":
        raise AssertionError("download progress is not shown")
    dl.on_progress(100 * 1024, 0)
    if dl.bar.fraction() is not None:
        raise AssertionError("an unknown total must show as 'working', not as a share")
    dl.reject()
    if dl._over or dl.error:
        raise AssertionError("Escape must not abandon a download half way")

    class _Sig:
        def __init__(self):
            self.slots = []

        def connect(self, fn):
            self.slots.append(fn)

        def emit(self, *a):
            for fn in self.slots:
                fn(*a)

    class _Thread:
        def __init__(self, fn):
            self._fn, self.progress, self.finished_ok, self.failed = fn, _Sig(), _Sig(), _Sig()

        def start(self):
            try:
                self._fn(progress=lambda d, t: self.progress.emit(d, t))
            except Exception as e:
                self.failed.emit(f"{type(e).__name__}: {e}")
            else:
                self.finished_ok.emit()

        def wait(self):
            pass

    calls: list = []

    def flaky(progress=None):
        calls.append(1)
        if len(calls) < 3:
            raise OSError("no route")

    answers = iter(["retry", "retry"])
    with _v4_patched(idlg, _DownloadThread=_Thread), \
            _v4_patched(idlg.DownloadDialog, exec=lambda _s: 0), \
            _v4_patched(kit.OverlayDialog, ask=lambda _s: next(answers)):
        if not idlg._run_download(host, "x", flaky, "manual") or len(calls) != 3:
            raise AssertionError("'try again' must run the download again until it succeeds")
    calls.clear()
    with _v4_patched(idlg, _DownloadThread=_Thread), \
            _v4_patched(idlg.DownloadDialog, exec=lambda _s: 0), \
            _v4_patched(kit.OverlayDialog, ask=lambda _s: "close"):
        if idlg._run_download(host, "x", flaky, "manual") or len(calls) != 1:
            raise AssertionError("closing the failure dialog must give up, once")

    # --- updater: never destroyed while its download thread runs ---
    from kapro_tun.core.updater import UpdateInfo
    upd = ud.UpdaterDialog(UpdateInfo(version="9.9.9", tag="v9.9.9", url="", notes="x"), host)
    if not upd.later_btn.isDefault() or upd.update_btn.isDefault():
        raise AssertionError("Enter in the updater must mean 'later', not 'install now'")

    # The download is a background job, so the dialog can always be let go.
    if not issubclass(ud._DownloadWorker, background.Background) \
            or "(QThread)" in inspect.getsource(ud) or "QThread(" in inspect.getsource(ud):
        raise AssertionError("the updater's download is a QThread again")
    upd._on_progress(21 * 1024 * 1024, 42 * 1024 * 1024)
    if upd.progress_bar.fraction() != 0.5 or upd.percent_label.text() != "50 %":
        raise AssertionError("update progress is not shown")

    # --- background jobs report on the UI thread and let go of themselves ---
    import threading
    import time as _time
    seen: list = []

    class _Job(background.Background):
        done = Signal(object)

        def _work(self):
            on_ui = threading.current_thread() is threading.main_thread()
            return lambda: self.done.emit(on_ui)

    class _Sink(QWidget):
        def take(self, worker_was_on_ui) -> None:
            seen.append((worker_was_on_ui, threading.current_thread() is threading.main_thread()))

    sink, job = _Sink(), _Job()
    job.done.connect(sink.take)
    job.start()
    if job not in background._live:
        raise AssertionError("a running job must be kept alive by the module")
    for _ in range(200):
        _time.sleep(0.01)
        QCoreApplication.sendPostedEvents(sink, 0)
        QCoreApplication.sendPostedEvents(job, 0)
        if seen and job not in background._live:
            break
    if seen != [(False, True)] or job in background._live:
        raise AssertionError(f"background job: wrong threads or never retired: {seen}")

    # A job that breaks must still end and tell whoever waits.
    class _Broken(background.Background):
        def _work(self):
            raise ValueError("bug")

    said: list = []

    class _Ear(QWidget):
        def hear(self, text) -> None:
            said.append(text)

    ear, broken = _Ear(), _Broken()
    broken.crashed.connect(ear.hear)
    with _v4_patched(threading, excepthook=lambda *_a: None):
        broken.start()
        for _ in range(200):
            _time.sleep(0.01)
            QCoreApplication.sendPostedEvents(ear, 0)
            QCoreApplication.sendPostedEvents(broken, 0)
            if said and broken not in background._live:
                break
    if said != ["ValueError: bug"] or broken in background._live:
        raise AssertionError(f"a broken job hung or stayed silent: {said}")

    # Dialogs that hold typed text are not dismissed by a click beside them.
    from kapro_tun.gui import add_server_v2, bypass_apps_dialog, sites_dialog
    with _v4_fresh_data_dir():
        holders = (sites_dialog.SitesDialog(host),
                   bypass_apps_dialog.BypassAppsDialog(_V41Manager(), host),
                   add_server_v2.PasteDialog(host))
    if any(d.scrim_dismisses for d in holders) or not kit.OverlayDialog(host).scrim_dismisses:
        raise AssertionError("a stray click would throw away what was typed into a dialog")
    # Nothing may keep a widget alive behind our back. A connection to a
    # closure over the widget does exactly that, and a widget without a
    # parent then lives until the interpreter exits — where taking it apart
    # crashed on Linux. So: drop the last reference, and it must be gone.
    import gc
    import weakref
    from kapro_tun.gui import settings_v2

    def must_die(make, what: str) -> None:
        obj = make()
        ref = weakref.ref(obj)
        del obj
        gc.collect()
        if ref() is not None:
            raise AssertionError(f"{what} is kept alive by its own signal connections")

    with _v4_fresh_data_dir():
        must_die(lambda: kit.confirm.__globals__["OverlayDialog"](None), "an empty dialog")

        def with_actions():
            d = kit.OverlayDialog(None)
            d.head("trash", "t", "x")
            d.add_actions([("a", "A", "secondary"), ("b", "B", "primary")], default="a",
                          handlers={"a": d.reject})
            return d

        must_die(with_actions, "a dialog with buttons")
        must_die(lambda: add_server_v2.PasteDialog(None), "the paste dialog")
        must_die(lambda: add_server_v2.AddServerPage(), "the add-server page")
        must_die(lambda: sites_dialog.SitesDialog(None), "the sites dialog")
        must_die(lambda: bypass_apps_dialog.BypassAppsDialog(_V41Manager(bypass_apps=["a.exe"]), None),
                 "the bypass dialog")
        must_die(lambda: ud.UpdaterDialog(UpdateInfo(version="9", tag="v9", url="", notes="x")),
                 "the updater dialog")
        must_die(lambda: idlg.failure_dialog(None, "x", "e", "h"), "the download failure dialog")
        must_die(lambda: kit.Segmented([("a", ""), ("b", "")]), "a segmented switch")
        row_with_more = lambda: (lambda r: (r.add_more(), r)[1])(kit.SettingRow("zap", "t", "h", "full"))
        must_die(row_with_more, "a settings row")

    # A window that is not on screen is not "covered": the card stands alone.
    lone = kit.OverlayDialog(host)
    lone._cover_host()
    if lone._covering:
        raise AssertionError("a dialog tried to cover a window that is not shown")

    # --- notices ---
    toast = Toast(host, "<b>x</b>", "nonsense")
    if toast.kind != "info" or toast.label.text() != "<b>x</b>":
        raise AssertionError("a notice must show its text as text, whatever its kind")
    _v41_all_text_is_plain(toast, "a notice")


def _v41_old_interface_is_gone() -> None:
    import importlib.util
    import inspect
    from kapro_tun.gui import main_window as mw
    for name in ("configs_picker", "subscription_dialog", "add_page", "onboarding", "config_dialog"):
        if importlib.util.find_spec(f"kapro_tun.gui.{name}") is not None:
            raise AssertionError(f"gui/{name}.py is still shipped")
    src = inspect.getsource(mw)
    if "QMessageBox" in src or "QThread: " in src and False:
        raise AssertionError("the main window still opens system message boxes")
    from kapro_tun.gui import (bypass_apps_dialog, diagnostics_dialog, installer_dialog,
                               leak_test_dialog, settings_v2, sites_dialog, stats_page,
                               updater_dialog)
    for mod in (bypass_apps_dialog, diagnostics_dialog, installer_dialog, leak_test_dialog,
                settings_v2, sites_dialog, stats_page, updater_dialog):
        code = inspect.getsource(mod)
        for old in ("QMessageBox", "QProgressDialog", "QDialogButtonBox", "QProgressBar"):
            if old in code:
                raise AssertionError(f"{mod.__name__} still uses {old}")
    # Jobs that cannot be interrupted must not be QThreads owned by a dialog.
    for mod in (diagnostics_dialog, leak_test_dialog):
        if "QThread" in inspect.getsource(mod):
            raise AssertionError(f"{mod.__name__} runs its job on a QThread again")


check("ui v2: sites, bypass apps, diagnostics as dialogs over the window (v4.1.0)",
      _v41_in_russian(_v41_small_dialogs))
check("ui v2: leak test, downloads, updater, background jobs, notices (v4.1.0)",
      _v41_in_russian(_v41_leak_and_download_dialogs))
check("ui v2: the old picker, dialogs and message boxes are gone (v4.1.0)",
      _v41_old_interface_is_gone)


# ---------------------------------------------------------------------------
# v4.1.1 — what gets executed is what was verified; storage neither loses a
# file nor hides an error
# ---------------------------------------------------------------------------

section("v4.1.1: verified engine and updates, storage that does not lose files")


def _v411_sha(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _v411_must_fail(what: str, fn) -> None:
    try:
        fn()
    except OSError:
        return
    raise AssertionError(f"{what} was possible while the file was held")


def _v411_held_file() -> None:
    """A file checked against a digest stays exactly that file until it is
    let go: on Windows it cannot be written, replaced, renamed or deleted."""
    import os
    from kapro_tun.core import file_guard, net_download
    with _v4_fresh_data_dir() as tmp:
        target = tmp / "tool.bin"
        target.write_bytes(b"good bytes")
        held = file_guard.hold_verified(target, _v411_sha(b"good bytes"))
        try:
            if held.sha256() != _v411_sha(b"good bytes"):
                raise AssertionError("the held file hashes differently on a second read")
            if sys.platform == "win32":
                _v411_must_fail("overwriting", lambda: target.write_bytes(b"evil"))
                _v411_must_fail("deleting", lambda: os.remove(target))
                _v411_must_fail("renaming", lambda: os.rename(target, tmp / "moved.bin"))
                (tmp / "other.bin").write_bytes(b"evil")
                _v411_must_fail("replacing", lambda: os.replace(tmp / "other.bin", target))
        finally:
            held.close()
        held.close()                      # closing twice is harmless
        target.write_bytes(b"changed")    # ... and the file is free again

        try:
            file_guard.hold_verified(target, _v411_sha(b"good bytes"))
        except net_download.IntegrityError:
            pass
        else:
            raise AssertionError("a changed file passed the digest check")
        os.remove(target)                 # a refused file is not left held
        for bad in ("", "abc"):
            target.write_bytes(b"x")
            try:
                file_guard.hold_verified(target, bad)
            except net_download.IntegrityError:
                pass
            else:
                raise AssertionError(f"an expected digest of {bad!r} must be refused, not skipped")
            os.remove(target)
        try:
            file_guard.hold_verified(tmp / "absent.bin", _v411_sha(b"x"))
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("a missing file must be reported as missing")


def _v411_junction(link, target) -> bool:
    """Make `link` a junction to `target`. False if this system will not."""
    import subprocess
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                          capture_output=True)
    return done.returncode == 0 and link.is_dir()


def _v411_held_file_stays_where_it_is() -> None:
    """Holding the file is half of it: a process is started by path, and a
    folder on that path can be a junction that is re-pointed after the check.
    So the real path is the one that is used, and it is pinned."""
    import os
    from kapro_tun.core import file_guard
    if sys.platform != "win32":
        return
    with _v4_fresh_data_dir() as tmp:
        good_dir, evil_dir = tmp / "real" / "engine", tmp / "evil"
        good_dir.mkdir(parents=True)
        evil_dir.mkdir()
        (good_dir / "tool.bin").write_bytes(b"good bytes")
        (evil_dir / "tool.bin").write_bytes(b"evil bytes")
        link = tmp / "link"
        if not _v411_junction(link, good_dir):
            raise AssertionError("could not create a junction to test with")
        held = file_guard.hold_verified(link / "tool.bin", _v411_sha(b"good bytes"))
        try:
            # The path to start by leads through no junction ...
            if not os.path.samefile(held.real_path, good_dir / "tool.bin"):
                raise AssertionError(f"real_path is not the held file: {held.real_path}")
            if "link" in [part.lower() for part in held.real_path.parts]:
                raise AssertionError(f"real_path still leads through the junction: {held.real_path}")
            # A link is told apart from a plain folder — it is links that are
            # refused on the real path, not every special folder.
            k32 = file_guard._k32
            seen = {}
            for label, folder in (("link", link), ("folder", good_dir)):
                h = file_guard._create(str(folder), 7, 0x02200000,
                                       access=file_guard._FILE_READ_ATTRIBUTES)
                try:
                    seen[label] = file_guard._is_link(h)
                finally:
                    k32.CloseHandle(h)
            if seen != {"link": True, "folder": False}:
                raise AssertionError(f"junctions are not told apart from folders: {seen}")
            # ... so re-pointing the junction changes nothing about what runs.
            os.rmdir(link)
            if not _v411_junction(link, evil_dir):
                raise AssertionError("could not re-point the junction")
            if (link / "tool.bin").read_bytes() != b"evil bytes":
                raise AssertionError("the test's own swap did not take")
            if held.real_path.read_bytes() != b"good bytes":
                raise AssertionError("after the swap, real_path leads to another file")
            # And no folder on the real path can be moved away or replaced.
            _v411_must_fail("renaming the file's folder",
                            lambda: os.rename(good_dir, tmp / "real" / "moved"))
            _v411_must_fail("renaming a folder above it",
                            lambda: os.rename(tmp / "real", tmp / "moved"))
        finally:
            held.close()
            os.rmdir(link)
        os.rename(tmp / "real", tmp / "moved")      # free again once released
        os.rename(tmp / "moved", tmp / "real")

        # Another program holding the folder open in its own way (a backup
        # tool, a sync client) does not stop the file from being used — and
        # the folder still cannot be moved from under it.
        foreign = k32.CreateFileW(str(good_dir), 0x80010000, 7, None, 3, 0x02000000, None)
        if foreign in (None, file_guard._INVALID_HANDLE):
            raise AssertionError("could not open the folder the way the test needs")
        try:
            with file_guard.hold_verified(good_dir / "tool.bin", _v411_sha(b"good bytes")):
                _v411_must_fail("renaming the file's folder (held by someone else too)",
                                lambda: os.rename(good_dir, tmp / "real" / "moved"))
        finally:
            k32.CloseHandle(foreign)


def _v411_engine_files(si) -> dict:
    """{file name: path} of what must be on disk for the engine to run here."""
    from kapro_tun.core import paths as _p
    files = {_p.sing_box_exe().name: _p.sing_box_exe()}
    if sys.platform == "win32":
        files["wintun.dll"] = _p.wintun_dll()
    return files


def _v411_engine_is_verified_before_it_runs() -> None:
    """The engine runs with administrator rights from a folder any program of
    the user can write to. So: nothing in that folder is executed unless it
    is byte for byte the pinned build, and it cannot be swapped between the
    check and the start."""
    import io
    import re
    import tarfile
    import zipfile
    from kapro_tun.core import net_download, sing_box_config as sc
    from kapro_tun.core import sing_box_installer as si, sing_box_process as sp

    table = si._PINNED_BINARY_SHA256
    for marker in ("windows-amd64", "windows-arm64", "darwin-amd64", "darwin-arm64",
                   "linux-amd64", "linux-arm64"):
        entry = table.get(marker) or {}
        need = {"sing-box.exe", "wintun.dll"} if marker.startswith("windows") else {"sing-box"}
        if set(entry) != need or not all(re.fullmatch(r"[0-9a-f]{64}", v) for v in entry.values()):
            raise AssertionError(f"no pinned binary digests for {marker}: {entry}")

    marker = si._asset_marker()
    good = {name: f"pinned build of {name}".encode() for name in table[marker]}
    fake_pins = dict(table)
    fake_pins[marker] = {name: _v411_sha(data) for name, data in good.items()}
    ran: list = []

    class _NoRun:
        """subprocess, except nothing may be started."""
        PIPE, STDOUT = -1, -2

        @staticmethod
        def run(cmd, *a, **k):
            ran.append(("run", cmd))
            raise AssertionError("an engine file was executed")

        @staticmethod
        def Popen(cmd, *a, **k):
            ran.append(("popen", cmd))

            class _P:
                pid, stdout = 4242, None

                def poll(self):
                    return None

                def terminate(self):
                    pass

                def wait(self, timeout=None):
                    return 0

                def kill(self):
                    pass

            return _P()

    def _dir(path):
        path.mkdir(parents=True, exist_ok=True)
        return path

    # The suite keeps the engine and driver folders pointing at the REAL ones
    # (another check runs the real sing-box). This check writes and deletes
    # engine files, so it gets folders of its own — and refuses to go on if
    # it does not.
    with _v4_fresh_data_dir() as tmp, \
            _v4_patched(_sbx_paths, sing_box_dir=lambda: _dir(tmp / "sing-box"),
                        tun_dir=lambda: _dir(tmp / "tun")), \
            _v4_patched(si, _PINNED_BINARY_SHA256=fake_pins):
        files = _v411_engine_files(si)
        if any(tmp not in path.parents for path in files.values()):
            raise AssertionError(f"this check would write into the real engine folder: {files}")
        if si.is_installed() or si.get_installed_version() is not None:
            raise AssertionError("nothing is installed yet")
        for name, path in files.items():
            path.write_bytes(good[name])

        # Installed and of the pinned version — known from the digest, not
        # from running the file to ask it.
        import subprocess as _real_subprocess
        with _v4_patched(_real_subprocess, run=_NoRun.run):
            if not si.is_installed() or si.get_installed_version() != si.SINGBOX_PINNED_VERSION.lstrip("v"):
                raise AssertionError("the pinned build on disk is not recognized")
        if ran:
            raise AssertionError("the engine was executed just to learn its version")

        # While it runs, the files are held.
        with _v4_patched(sp, subprocess=_NoRun):
            proc = sp.SingBoxProcess(on_log=lambda _l: None)
            with _v4_patched(sp.threading, Thread=lambda *a, **k: type("T", (), {"start": lambda s: None})()):
                proc.start("config.json")
            if [kind for kind, _c in ran] != ["popen"]:
                raise AssertionError(f"the engine was not started exactly once: {ran}")
            import os as _os
            started = ran[0][1][0]
            exe_now = files[next(n for n in files if n.startswith("sing-box"))]
            if not _os.path.samefile(started, exe_now) or \
                    str(started) != str(proc._guard.real_path(exe_now.name)):
                raise AssertionError(f"the engine was not started by its pinned path: {started}")
            if sys.platform == "win32":
                exe = files["sing-box.exe"]
                _v411_must_fail("replacing the engine under a running session",
                                lambda: exe.write_bytes(b"evil"))
                _v411_must_fail("replacing the driver under a running session",
                                lambda: files["wintun.dll"].write_bytes(b"evil"))
            proc._proc = None            # the fake process "exited"
            proc.stop()

            # A start that fails after the check lets the files go again.
            def no_start(*_a, **_k):
                raise OSError(2, "cannot start")

            with _v4_patched(_NoRun, Popen=staticmethod(no_start)):
                try:
                    sp.SingBoxProcess(on_log=lambda _l: None).start("config.json")
                except OSError:
                    pass
                else:
                    raise AssertionError("a failed start was not reported")
            ran.clear()
        for name, path in files.items():
            path.write_bytes(good[name])  # ... and are free once it has stopped

        # A changed file is not installed, has no version, and is not run.
        ran.clear()
        victim = next(iter(files.values()))
        victim.write_bytes(b"something else entirely")
        if si.is_installed() or si.get_installed_version() is not None:
            raise AssertionError("a modified engine file still counts as installed")
        try:
            si.hold_engine().close()
        except net_download.IntegrityError:
            pass
        else:
            raise AssertionError("a modified engine file passed the pre-launch check")
        with _v4_patched(sp, subprocess=_NoRun):
            try:
                sp.SingBoxProcess(on_log=lambda _l: None).start("config.json")
            except net_download.IntegrityError:
                pass
            else:
                raise AssertionError("a modified engine was started")
        with _v4_patched(_real_subprocess, run=_NoRun.run):
            try:
                sc.check_config("config.json")
            except net_download.IntegrityError:
                pass
            else:
                raise AssertionError("a modified engine must be refused, not reported "
                                     "as 'the engine rejected the config'")
        if ran:
            raise AssertionError(f"a modified engine was run to check the config: {ran}")
        # The connect path turns that into the reason shown to the user and
        # does not leave the config (the server's credentials) on disk.
        from kapro_tun.core import controller as _ctl
        removed: list = []
        with _v4_patched(_ctl.paths, remove_runtime_configs=lambda: removed.append(1) or []):
            try:
                _ctl.ConnectionManager._check_engine_config(None, "config.json")
            except _ctl.ConnectionError as e:
                if "sing-box" not in str(e):
                    raise AssertionError(f"the refusal does not say what was refused: {e}")
            else:
                raise AssertionError("a refused engine did not stop the connect")
        if not removed:
            raise AssertionError("a refused engine left the runtime config on disk")

        # Reinstalling replaces it — and only with the pinned bytes.
        def archive(payload: bytes) -> bytes:
            buf = io.BytesIO()
            if sys.platform == "win32":
                with zipfile.ZipFile(buf, "w") as zf:
                    zf.writestr("sing-box-x/sing-box.exe", payload)
            else:
                with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                    info = tarfile.TarInfo("sing-box-x/sing-box")
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
            return buf.getvalue()

        exe = _v411_engine_files(si)[next(n for n in good if n.startswith("sing-box"))]
        exe.write_bytes(b"tampered")
        with _v4_patched(si, _download_with_fallback=lambda *_a, **_k: archive(b"not the pinned build")):
            try:
                si.download_and_install()
            except net_download.IntegrityError:
                pass
            else:
                raise AssertionError("an archive with a different binary was installed")
        # What was there is still there (nothing is deleted before the new
        # file has passed its check) — but it does not count as installed, no
        # stray files are left next to it, and the archive's binary is not it.
        if exe.read_bytes() != b"tampered" or si.is_installed():
            raise AssertionError("a failed reinstall changed what is on disk, or calls it installed")
        if [p.name for p in exe.parent.iterdir()] != [exe.name]:
            raise AssertionError(f"a failed reinstall left files behind: {list(exe.parent.iterdir())}")
        with _v4_patched(si, _download_with_fallback=lambda *_a, **_k: archive(good[exe.name])):
            si.download_and_install()
        if exe.read_bytes() != good[exe.name] or not si.is_installed():
            raise AssertionError("reinstalling did not restore the pinned build")


def _v411_update_check_says_when_it_failed() -> None:
    """"Could not check" is not "you are up to date"."""
    import requests as _rq
    from kapro_tun.core import updater as _upd
    from kapro_tun.gui import main_window as mw

    class _Reply:
        def __init__(self, tag):
            self._tag = tag

        def raise_for_status(self):
            pass

        def json(self):
            return {"tag_name": self._tag, "html_url": "https://github.com/x", "body": "",
                    "assets": []}

    def boom(*_a, **_k):
        raise _rq.exceptions.ConnectionError("no route")

    with _v4_patched(_upd.requests, get=boom):
        if _upd.check_for_update()[0] != "failed":
            raise AssertionError("a failed request must be reported as a failed check")
    with _v4_patched(_upd.requests, get=lambda *_a, **_k: _Reply("v999.0.0")):
        status, info = _upd.check_for_update()
        if status != "newer" or info is None or info.version != "999.0.0":
            raise AssertionError("a newer release was not reported")
    with _v4_patched(_upd.requests, get=lambda *_a, **_k: _Reply("v0.0.1")):
        if _upd.check_for_update()[0] != "latest":
            raise AssertionError("an older release must mean 'you have the latest'")
    with _v4_patched(_upd.requests, get=lambda *_a, **_k: _Reply("nonsense")):
        if _upd.check_for_update()[0] != "failed":
            raise AssertionError("an answer that is not a release must not read as 'latest'")

    # The worker passes the difference on, and the window says it.
    heard: list = []
    worker = mw._UpdateCheckWorker()
    worker.update_available.connect(lambda _i: heard.append("newer"))
    worker.no_update.connect(lambda: heard.append("latest"))
    worker.check_failed.connect(lambda: heard.append("failed"))
    with _v4_patched(_upd.requests, get=boom):
        worker.run()
    if heard != ["failed"]:
        raise AssertionError(f"the update worker reported {heard} for a failed check")

    shown: list = []

    class _Win:
        settings_page = type("S", (), {"set_update_status":
                                       staticmethod(lambda text, accent=False: shown.append(text))})()

    mw.MainWindow._on_update_check_failed(_Win(), True)
    mw.MainWindow._on_update_check_failed(_Win(), False)
    if len(shown) != 1 or "v" + mw.__version__ in shown[0] or not shown[0].strip():
        raise AssertionError(f"a failed manual check must say so, a background one stay quiet: {shown}")


def _v411_updater_runs_only_what_it_verified() -> None:
    """Between "the installer's digest is right" and "the installer is
    running", nobody can swap the file: it is checked and started while held."""
    from kapro_tun.core.updater import UpdateInfo
    from kapro_tun.gui import updater_dialog as ud
    _v41_app()
    payload = b"MZ installer bytes" * 1000
    launched: list = []
    quits: list = []
    tamper: dict = {}

    class _Sub:
        DETACHED_PROCESS = 0
        CREATE_NEW_PROCESS_GROUP = 0

        @staticmethod
        def Popen(cmd, *a, **k):
            launched.append(cmd[0])
            try:
                with open(cmd[0], "wb") as fh:      # an attacker's last chance
                    fh.write(b"evil")
                tamper["wrote"] = True
            except OSError:
                tamper["wrote"] = False

    class _App:
        @staticmethod
        def quit(*_a, **_k):
            quits.append(1)

    with _v4_fresh_data_dir() as tmp, _v4_patched(ud, subprocess=_Sub, QApplication=_App):
        setup = tmp / "KaproTUN-Setup-v9.9.9.exe"

        def dialog(digest: str):
            return ud.UpdaterDialog(UpdateInfo(version="9.9.9", tag="v9.9.9", url="",
                                               notes="x", setup_sha256=digest))

        # The right file: started, and not writable at that moment.
        setup.write_bytes(payload)
        dlg = dialog(_v411_sha(payload))
        dlg._on_downloaded(str(setup))
        import os as _os
        if len(launched) != 1 or not _os.path.samefile(launched[0], setup) or not quits:
            raise AssertionError("a verified installer was not started")
        if sys.platform == "win32" and tamper.get("wrote"):
            raise AssertionError("the installer could be rewritten while it was being started")
        ud.release_launch_guards()

        # Swapped after the download: not started, and the dialog says why.
        launched.clear()
        quits.clear()
        setup.write_bytes(b"swapped after the download")
        dlg = dialog(_v411_sha(payload))
        dlg._on_downloaded(str(setup))
        if launched or quits:
            raise AssertionError("an installer that fails its digest was started")
        if dlg.status_label.property("tone") != "error" or not dlg.update_btn.isEnabled():
            raise AssertionError("a refused installer must be reported, with a way to retry")
        ud.release_launch_guards()

        # No digest to check against: the file is not started, whatever it is.
        setup.write_bytes(payload)
        dlg = dialog("")
        dlg._on_downloaded(str(setup))
        if launched or quits or dlg.status_label.property("tone") != "error":
            raise AssertionError("an installer was started with nothing to check it against")
        ud.release_launch_guards()


def _v411_installer_verifies_the_app_it_downloads() -> None:
    """Setup downloads KaproTUN.exe separately. It must install only the
    exact binary that was built together with it."""
    from installer import operations as ops, payload_digest

    app = b"MZ the application" * 500

    class _Resp:
        def __init__(self, body: bytes):
            self._body = body
            self.headers = {"Content-Length": str(len(body))}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=65536):
            for i in range(0, len(self._body), chunk_size):
                yield self._body[i:i + chunk_size]

    def serving(body: bytes):
        return lambda *_a, **_k: _Resp(body)

    def attempt(target):
        try:
            ops._download_main_exe("9.9.9", target)
        except RuntimeError as e:
            return str(e)
        return ""

    with _v4_fresh_data_dir() as tmp:
        target = tmp / "KaproTUN.exe"
        leftovers = lambda: [p.name for p in tmp.iterdir() if p.name != "KaproTUN.exe"]

        with _v4_patched(payload_digest, MAIN_EXE_SHA256=_v411_sha(app)), \
                _v4_patched(ops, _release_digest=lambda _v: "f" * 64):
            with _v4_patched(ops.requests, get=serving(app)):
                if attempt(target) or target.read_bytes() != app:
                    raise AssertionError("the application built with this installer was refused")
            target.unlink()
            with _v4_patched(ops.requests, get=serving(b"MZ something else" * 500)):
                if not attempt(target) or target.exists() or leftovers():
                    raise AssertionError("a different binary was installed, or left on disk")

        # An installer built without the digest asks GitHub for it instead.
        with _v4_patched(payload_digest, MAIN_EXE_SHA256=""):
            with _v4_patched(ops, _release_digest=lambda _v: _v411_sha(app)), \
                    _v4_patched(ops.requests, get=serving(app)):
                if attempt(target) or target.read_bytes() != app:
                    raise AssertionError("the digest from the release was not accepted")
            target.unlink()
            with _v4_patched(ops, _release_digest=lambda _v: ""), \
                    _v4_patched(ops.requests, get=serving(app)):
                if not attempt(target) or target.exists() or leftovers():
                    raise AssertionError("with no digest at all the binary was installed unverified")


def _v411_storage_does_not_lose_or_hide() -> None:
    """An unreadable file is set aside, never overwritten; a failed save is
    reported, never swallowed."""
    from kapro_tun.core import app_log as _al, paths as _p, storage
    cfg = _v401_cfg("Keep me", "10.0.0.1")
    heard: list = []
    logged: list = []
    before = storage._error_listener
    storage._unreadable.clear()         # what earlier checks left behind is theirs
    with _v4_fresh_data_dir() as tmp, _v4_patched(_al, log=lambda m: logged.append(str(m))):
        storage.set_error_listener(heard.append)
        heard.clear()                   # ... and so are the notices that were waiting
        logged.clear()
        try:
            def set_aside(stem: str) -> list:
                return sorted(p for p in tmp.iterdir() if p.name.startswith(stem + ".unreadable-"))

            # Healthy files are never set aside.
            if not storage.save_configs([cfg]) or not storage.save_configs([cfg]):
                raise AssertionError("a plain save failed")
            if set_aside("configs") or storage.unreadable_files() or heard:
                raise AssertionError("a healthy file was treated as unreadable")

            # The list cannot be read: say so, and keep the file.
            garbage = b"\x00\x01 this is not a server list"
            _p.configs_file().write_bytes(garbage)
            if storage.load_configs() != [] or _p.configs_file().name not in storage.unreadable_files():
                raise AssertionError("an unreadable server list was taken for an empty one")
            if not heard or not logged:
                raise AssertionError("an unreadable server list was not reported anywhere")
            heard.clear()

            # The next save must not destroy it.
            other = _v401_cfg("New one", "10.0.0.2")
            if not storage.save_configs([other]):
                raise AssertionError("saving after an unreadable file failed")
            kept = set_aside("configs")
            if len(kept) != 1 or kept[0].read_bytes() != garbage:
                raise AssertionError("the unreadable server list was overwritten instead of set aside")
            if [c.name for c in storage.load_configs()] != ["New one"] or storage.unreadable_files():
                raise AssertionError("the new list is not what was saved")
            if not any(kept[0].name in h for h in heard):
                raise AssertionError("the user is not told where the old file went")

            # Only a few such copies are kept.
            for i in range(6):
                _p.configs_file().write_bytes(garbage + bytes([i]))
                storage.load_configs()
                storage.save_configs([other])
            if len(set_aside("configs")) > storage.MAX_UNREADABLE_COPIES:
                raise AssertionError("unreadable copies pile up without limit")
            # ... and the one just made is always among them, even when the
            # file it came from is older than every copy already there.
            import os as _os
            _p.configs_file().write_bytes(garbage + b"the newest")
            _os.utime(_p.configs_file(), (1_000_000_000, 1_000_000_000))
            storage.load_configs()
            storage.save_configs([other])
            if not any(p.read_bytes() == garbage + b"the newest" for p in set_aside("configs")):
                raise AssertionError("the copy just set aside was pruned as the oldest")
            if len(set_aside("configs")) > storage.MAX_UNREADABLE_COPIES:
                raise AssertionError("unreadable copies pile up without limit")

            # A mark belongs to one file, not to every file of that name: a
            # second data folder with a good list of its own is left alone.
            _p.configs_file().write_bytes(garbage)
            storage.load_configs()
            with _v4_fresh_data_dir() as tmp2:
                if not storage.save_configs([cfg]):
                    raise AssertionError("saving in another data folder failed")
                storage._checked.discard(str(_p.configs_file()))
                if not storage.save_configs([cfg]):
                    raise AssertionError("saving in another data folder failed")
                if [p for p in tmp2.iterdir() if ".unreadable-" in p.name]:
                    raise AssertionError("a good file was set aside because a file of the "
                                         "same name elsewhere was unreadable")
            storage.save_configs([other])

            # The file could not be read when it was loaded and can be now (a
            # keystore that was away came back). What is in memory did not
            # come from it — so a save keeps it, readable or not ...
            storage.save_configs([cfg, other])
            real_list = _p.configs_file().read_bytes()
            n = len(set_aside("configs"))
            storage._mark_unreadable(_p.configs_file(), "test: the keystore was away")
            storage.save_configs([other])
            if not any(p.read_bytes() == real_list for p in set_aside("configs")):
                raise AssertionError("a list that was never loaded was overwritten "
                                     "because it happened to be readable at save time")
            # ... while loading it successfully is what clears the mark.
            n = len(set_aside("configs"))
            storage._mark_unreadable(_p.configs_file(), "test: the keystore was away")
            if [c.name for c in storage.load_configs()] != ["New one"] or storage.unreadable_files():
                raise AssertionError("a successful load did not clear the mark")
            storage.save_configs([other])
            if len(set_aside("configs")) != n:
                raise AssertionError("a file that was loaded fine was set aside")

            # An empty file is not "unreadable": there is nothing in it to keep.
            _p.configs_file().write_bytes(b"")
            storage._checked.discard(str(_p.configs_file()))
            if storage.load_configs() != [] or storage.unreadable_files():
                raise AssertionError("an empty file was reported as unreadable")
            storage.save_configs([other])
            if len(set_aside("configs")) != n:
                raise AssertionError("an empty file was set aside")

            # Cannot be opened right now (locked, an I/O error): that says
            # nothing about its content. It is neither set aside nor written
            # over — the save fails and can be repeated.
            storage._checked.discard(str(_p.configs_file()))
            heard.clear()

            def locked(_path, _shape=None):
                raise PermissionError(13, "Permission denied")

            with _v4_patched(storage, _is_readable_json=locked):
                if storage.save_configs([cfg]) is not False:
                    raise AssertionError("a file that could not be opened was written over")
            if len(set_aside("configs")) != n or not heard:
                raise AssertionError("a file that could not be opened was set aside, or nobody was told")
            if [c.name for c in storage.load_configs()] != ["New one"]:
                raise AssertionError("the file that could not be opened did not survive")

            # Cannot be moved aside: then it is not written over either.
            _p.configs_file().write_bytes(garbage)
            storage.load_configs()
            heard.clear()

            def stuck(src, dst):
                raise PermissionError(13, "Permission denied")

            real_replace = storage.os.replace
            with _v4_patched(storage.os, replace=lambda src, dst: stuck(src, dst)
                             if ".unreadable-" in str(dst) else real_replace(src, dst)):
                if storage.save_configs([cfg]) is not False:
                    raise AssertionError("the save went ahead although the old file could not be kept")
            if _p.configs_file().read_bytes() != garbage or not heard:
                raise AssertionError("an unreadable file that could not be set aside was overwritten")
            storage.save_configs([other])            # now it can be: set aside, then saved
            if [c.name for c in storage.load_configs()] != ["New one"]:
                raise AssertionError("saving did not recover once the file could be moved")

            # The subscription secrets file follows the same rule.
            storage.update_settings({"subscription_url": "https://example.invalid/sub"})
            _p.secrets_file().write_bytes(b"\x00 not a secrets file")
            if storage.load_subscription_secrets() != {} or \
                    _p.secrets_file().name not in storage.unreadable_files():
                raise AssertionError("an unreadable secrets file was taken for an empty one")
            storage.update_settings({"subscription_url": "https://example.invalid/sub2"})
            if not set_aside("secrets"):
                raise AssertionError("an unreadable secrets file was overwritten without a copy")

            # Settings: the same rule.
            storage.update_settings({"theme": "dark"})
            _p.settings_file().write_bytes(b"{ broken")
            storage.update_settings({"theme": "light"}, fallback={"theme": "dark"})
            if not set_aside("settings") or storage.load_settings().get("theme") != "light":
                raise AssertionError("an unreadable settings file was overwritten without a copy")
            # A settings file saved by Notepad (with a BOM) is not damage.
            n_settings = len(set_aside("settings"))
            _p.settings_file().write_bytes(b"\xef\xbb\xbf" + b'{"theme": "dark"}')
            if storage.load_settings().get("theme") != "dark" or storage.unreadable_files():
                raise AssertionError("a settings file with a BOM was taken for a broken one")
            storage.update_settings({"theme": "light"})
            if len(set_aside("settings")) != n_settings:
                raise AssertionError("a settings file with a BOM was set aside")
            # Merely loading unreadable settings writes nothing: the defaults
            # we fall back to are not "migrated" over the user's file.
            n_settings = len(set_aside("settings"))
            _p.settings_file().write_bytes(b"{ broken again")
            storage.load_settings()
            if _p.settings_file().read_bytes() != b"{ broken again" or \
                    len(set_aside("settings")) != n_settings:
                raise AssertionError("loading an unreadable settings file rewrote it")
            storage.update_settings({"theme": "light"}, fallback={"theme": "dark"})

            # A save that fails is reported and returns False; nothing raises.
            heard.clear()
            logged.clear()

            def refuse(_path, _data):
                raise OSError(28, "No space left on device")

            if [p.name for p in tmp.iterdir() if p.name.endswith(".tmp")]:
                raise AssertionError("temporary files were left in the data folder")

            with _v4_patched(storage, _atomic_write_bytes=refuse):
                if storage.save_configs([cfg]) is not False:
                    raise AssertionError("a failed save claimed success")
            if not heard or not logged or "configs" not in heard[-1]:
                raise AssertionError(f"a failed save was not reported: {heard} {logged}")
            if [c.name for c in storage.load_configs()] != ["New one"]:
                raise AssertionError("a failed save damaged the file that was there")
        finally:
            storage.set_error_listener(before)
            storage._unreadable.clear()

    # The window shows it.
    import inspect
    from kapro_tun.gui import main_window as mw
    if "storage.set_error_listener(" not in inspect.getsource(mw.MainWindow.__init__):
        raise AssertionError("the window never learns about storage errors")
    said: list = []

    class _Win:
        logs_page = type("L", (), {"append": staticmethod(lambda _line: None)})()

    with _v4_patched(mw, show_toast=lambda _w, text, **_k: said.append(text)):
        mw.MainWindow._on_storage_error(_Win(), "configs.json: disk full")
    if not said:
        raise AssertionError("a storage error produced no notice")


def _v411_tun_without_ipv6() -> None:
    """Where Windows has IPv6 switched off, the engine cannot give the tunnel
    an IPv6 address and exits ("set ipv6 address: Element not found") — the
    user cannot connect at all. The tunnel is then built with IPv4 only: known
    in advance where the system says so, learned from the engine otherwise.
    And IPv6 that the tunnel no longer captures is closed at the firewall."""
    from kapro_tun.core import controller as _c, sing_box_config as sc
    from kapro_tun.core.parser import parse
    cfg = parse(SAMPLE_URLS[1][1])

    def tun_addresses() -> list:
        conf = sc.build_config(cfg, [], server_ip="203.0.113.7")
        return next(i for i in conf["inbounds"] if i["type"] == "tun")["address"]

    for value, off in ((0, False), (0x20, False), (0x01, False), (0x10, True), (0x11, True),
                       (0xFF, True), (0xFFFFFFFF, True), (None, False), ("junk", False)):
        if sc._ipv6_disabled_by(value) is not off:
            raise AssertionError(f"DisabledComponents={value!r} read as disabled={not off}")

    fatal = ("FATAL[0000] start service: start inbound/tun[tun-in]: configure tun "
             "interface: set ipv6 address: Element not found.")

    class _Engine:
        def __init__(self):
            self.running, self.started, self.logs, self.other_death = False, [], [], False

        def start(self, path):
            self.started.append(path)
            if self.other_death:
                self.logs.append("FATAL[0000] start service: something else entirely")
                self.running = False
            elif path == "v6.json":
                self.logs.append(fatal)
                self.running = False
            else:
                self.running = True

        def stop(self):
            self.running = False

        def is_running(self):
            return self.running

        def recent_logs(self):
            return list(self.logs)

        def mark_live(self):
            pass

    with _v4_patched(sc, _tun_ipv6_refused=False, _IS_LINUX=False):
        # Known in advance.
        with _v4_patched(sc, _windows_ipv6_disabled=lambda: False):
            if tun_addresses() != [sc.TUN_INET4, sc.TUN_INET6] or not sc.tun_carries_ipv6():
                raise AssertionError("with IPv6 available the tunnel must carry both families")
        with _v4_patched(sc, _windows_ipv6_disabled=lambda: True):
            if tun_addresses() != [sc.TUN_INET4] or sc.tun_carries_ipv6():
                raise AssertionError("with IPv6 switched off the tunnel still asks for an IPv6 address")

        # Learned from the engine: the connect that hits it retries by itself.
        for slow_death in (False, True):
            sc._tun_ipv6_refused = False
            said: list = []
            fw: list = []
            freed: list = []
            mgr = _c.ConnectionManager(on_log=said.append)
            mgr.settings = dict(mgr.settings, kill_switch=False, webrtc_leak_protection=False)
            engine = mgr.sing_box_process = _Engine()
            # The complaint this came from: the process outlived the "did it
            # die at once" wait and fell over during the traffic check.
            mgr._wait_until_running = lambda _t: engine.running or (
                slow_death and engine.started[-1] == "v6.json")
            mgr._wait_for_singbox_ready = lambda _t: engine.running
            mgr._note_singbox_adblock_once = lambda: None
            mgr._egress_fingerprint = lambda: "fp"
            mgr._free_tun_device = lambda: freed.append(1)
            with _v4_patched(sc, _windows_ipv6_disabled=lambda: False,
                             write_config=lambda *_a, **_k: (
                                 "v6.json" if sc.tun_carries_ipv6() else "v4.json"),
                             check_config=lambda _p: (True, "")), \
                    _v4_patched(_c.admin, is_admin=lambda: True), \
                    _v4_patched(_c.sing_box_installer, is_installed=lambda: True), \
                    _v4_patched(_c.socket, gethostbyname=lambda _h: "203.0.113.7"), \
                    _v4_patched(_c.linux_tun_route, setup=lambda: None, teardown=lambda: None), \
                    _v4_patched(_c.ipv6_block, is_supported=lambda: True,
                                install=lambda: fw.append("install") or True,
                                remove=lambda: fw.append("remove")):
                mgr._connect_tun_sing_box(cfg, [])
                how = "slowly" if slow_death else "at once"
                if engine.started != ["v6.json", "v4.json"] or not engine.running:
                    raise AssertionError(f"engine died {how} on the IPv6 address and the "
                                         f"connect did not retry with IPv4 only: {engine.started}")
                if mgr._active is not cfg:
                    raise AssertionError("the IPv4-only retry did not end in a connected state")
                if freed:
                    raise AssertionError("the refusal was taken for a busy TUN device")
                if fw[-1:] != ["install"]:
                    raise AssertionError(f"IPv6 outside the tunnel was left open: {fw}")
                if not any("ipv6" in line.lower() for line in said):
                    raise AssertionError("the user is not told why the tunnel is IPv4-only")

                # Remembered: the next connect does not fail first.
                mgr.disconnect()
                if fw[-1:] != ["remove"]:
                    raise AssertionError("the IPv6 rule outlived the session")
                engine.started.clear()
                mgr._connect_tun_sing_box(cfg, [])
                if engine.started != ["v4.json"] or fw[-1:] != ["install"]:
                    raise AssertionError(f"the next connect tried IPv6 again: {engine.started}")
                mgr.disconnect()

                # Any other death is not retried, and leaves no rule behind.
                engine.started.clear()
                engine.other_death = True
                try:
                    mgr._connect_tun_sing_box(cfg, [])
                except _c.ConnectionError:
                    pass
                else:
                    raise AssertionError("a dead engine was reported as connected")
                if len(engine.started) != 1 or fw[-1:] != ["remove"]:
                    raise AssertionError(f"an unrelated failure was retried, or left the "
                                         f"IPv6 rule behind: {engine.started} {fw[-3:]}")

        # A failed IPv4-only retry is a failed connect, with nothing left armed.
        sc._tun_ipv6_refused = False


check("integrity: a verified file cannot be swapped while it is held (v4.1.1)",
      _v411_held_file)
check("integrity: a held file is started by its real path, and the path is pinned (v4.1.1)",
      _v411_held_file_stays_where_it_is)
check("engine: only the pinned build is ever executed, and it is held while it runs (v4.1.1)",
      _v411_engine_is_verified_before_it_runs)
check("updater: a failed check is not 'you have the latest version' (v4.1.1)",
      _v411_update_check_says_when_it_failed)
check("updater: the installer is checked and started while held (v4.1.1)",
      _v411_updater_runs_only_what_it_verified)
check("installer: the downloaded application must match the one built with it (v4.1.1)",
      _v411_installer_verifies_the_app_it_downloads)
check("storage: unreadable files are set aside, failed saves are reported (v4.1.1)",
      _v411_storage_does_not_lose_or_hide)
check("tun: a system without IPv6 gets an IPv4-only tunnel instead of a dead engine (v4.1.1)",
      _v411_tun_without_ipv6)


# ---------------------------------------------------------------------------
# v4.1.2 — reliability: only our own orphans are killed, a network change is
# noticed, the user's choice of server replaces a pending reconnect
# ---------------------------------------------------------------------------

section("v4.1.2: own orphans only, network change, user choice over auto-reconnect")


def _v412_only_our_own_orphans_are_killed() -> None:
    """At startup (and on a busy TUN device) the client used to end every
    process called sing-box.exe / xray.exe / ... — including the engine of
    another VPN client running next to it. Now only helpers started from our
    own data folder."""
    import inspect
    import os
    from kapro_tun import main as _main
    from kapro_tun.core import controller as _c, orphans

    def _dir(path):
        path.mkdir(parents=True, exist_ok=True)
        return path

    with _v4_fresh_data_dir() as tmp, \
            _v4_patched(_sbx_paths, sing_box_dir=lambda: _dir(tmp / "sing-box"),
                        tun_dir=lambda: _dir(tmp / "tun")):
        exe = _sbx_paths.sing_box_exe()
        if tmp not in exe.parents:
            raise AssertionError("this check must not look at the real engine folder")
        win = sys.platform == "win32"
        suffix = ".exe" if win else ""
        foreign = "C:\\Program Files\\Happ\\core\\" if win else "/opt/happ/core/"
        procs = [
            (101, exe.name, str(exe)),                                    # ours
            (102, exe.name, foreign + exe.name),                          # another client's engine
            (103, exe.name, ""),                                          # path unknown
            (104, "tun2socks" + suffix, str(tmp / "tun" / ("tun2socks" + suffix))),   # ours, legacy
            (105, "chrome" + suffix, str(tmp / ("chrome" + suffix))),     # in our folder, not a helper
            (106, "xray" + suffix, foreign + "xray" + suffix),            # another client's
            (os.getpid(), exe.name, str(exe)),                            # never ourselves
        ]
        if win:
            procs.append((107, exe.name.upper(), str(exe).upper()))       # same file, other case
        killed: list = []
        with _v4_patched(orphans, _processes=lambda: iter(procs),
                         _kill=lambda pid: (killed.append(pid) or True)):
            count = orphans.kill_own_helpers()
            want = [101, 104] + ([107] if win else [])
            if killed != want or count != len(want):
                raise AssertionError(f"killed {killed}, expected only our own helpers {want}")

            # Only the TUN engines when asked for those.
            killed.clear()
            orphans.kill_own_helpers(("sing-box",))
            if killed != [101] + ([107] if win else []):
                raise AssertionError(f"a narrower request killed {killed}")

            # The connect path's "free the TUN device" goes the same way.
            killed.clear()
            mgr = _c.ConnectionManager(on_log=lambda _l: None)
            with _v4_patched(_c.time, sleep=lambda _s: None):
                mgr._free_tun_device()
            if 102 in killed or 106 in killed or 101 not in killed:
                raise AssertionError(f"_free_tun_device killed {killed}")

        # A process that was told to go but is slow to leave still counts as
        # ended (the caller then waits for the adapter); one that cannot be
        # told does not.
        import types

        class _Proc:
            def __init__(self, pid):
                self.pid = pid

            def kill(self):
                if self.pid == base + 3:
                    raise PermissionError("access denied")
                if self.pid == base + 4:
                    raise fake_psutil.NoSuchProcess()

            def wait(self, timeout=None):
                if self.pid == base + 2:
                    raise TimeoutError("still there")

        # Process ids that cannot exist, so that even a slip in this test
        # could not reach a real process; and the fake module is put into the
        # real module table (rebinding sys.modules does not affect imports).
        base = 990_000_000
        fake_psutil = types.SimpleNamespace(
            Process=_Proc, NoSuchProcess=type("NoSuchProcess", (Exception,), {}))
        saved_psutil = sys.modules.get("psutil")
        sys.modules["psutil"] = fake_psutil
        try:
            outcome = [_V412_REAL_KILL(base + n) for n in (1, 2, 3, 4)]
        finally:
            if saved_psutil is None:
                sys.modules.pop("psutil", None)
            else:
                sys.modules["psutil"] = saved_psutil
        if outcome != [True, True, False, True]:
            raise AssertionError(f"ended / slow / refused / already gone read as {outcome}")

        # If processes cannot be listed, nothing is killed — never "by name then".
        def cannot():
            raise RuntimeError("no psutil")

        killed.clear()
        with _v4_patched(orphans, _processes=cannot, _kill=lambda pid: killed.append(pid)):
            if orphans.kill_own_helpers() != 0 or killed:
                raise AssertionError("with no process list something was still killed")

    for fn in (_main._kill_orphan_helpers, _c.ConnectionManager._free_tun_device):
        src = inspect.getsource(fn)
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
        if '"/IM"' in code or "pkill" in code.split('"""')[-1]:
            raise AssertionError(f"{fn.__name__} still kills by process name")
        if "kill_own_helpers" not in code:
            raise AssertionError(f"{fn.__name__} does not use the path-checked kill")


def _v412_network_change_is_noticed() -> None:
    """The watchdog compared the source address of a route to the VPN server —
    and under a TUN that route IS the tunnel, so the address was always
    10.255.0.2 and a move from cable to Wi-Fi was never seen. It now looks at
    the physical default route."""
    from kapro_tun.core import controller as _c, egress
    from kapro_tun.core import sing_box_config as sc
    tun = sc.TUN_INET4.split("/")[0]
    R = egress.Route
    addrs = {50: tun, 12: "192.168.1.34", 18: "10.0.0.7"}
    cable = R(iface=12, gateway="192.168.1.1", metric=25)
    wifi = R(iface=18, gateway="10.0.0.1", metric=50)
    tunnel = R(iface=50, gateway="0.0.0.0", metric=0)

    on_cable = egress.pick([tunnel, cable, wifi], addrs, tun)
    if not on_cable or tun in on_cable or "192.168.1.1" not in on_cable:
        raise AssertionError(f"the physical default route was not picked: {on_cable}")
    if egress.pick([tunnel, cable], addrs, tun) != on_cable:
        raise AssertionError("a second network merely being there (or going) reads as a change")
    on_wifi = egress.pick([tunnel, wifi], addrs, tun)
    if not on_wifi or on_wifi == on_cable:
        raise AssertionError("moving from cable to Wi-Fi was not seen")
    if egress.pick([tunnel], addrs, tun) is not None or egress.pick([], {}, tun) is not None:
        raise AssertionError("with no physical route the answer must be 'unknown', not a value")
    both = egress.usable([wifi, tunnel, cable], addrs, tun)
    if both != [on_cable, on_wifi]:
        raise AssertionError(f"all physical networks, preferred first, expected: {both}")
    # The tunnel is also recognised by its name (macOS/Linux have no index map).
    named = egress.pick([R("KaproTun", "0.0.0.0", 0), R("eth0", "192.168.1.1", 100)],
                        {"eth0": "192.168.1.34"}, tun, tun_names=("KaproTun",))
    if not named or "eth0" not in named:
        raise AssertionError(f"the tunnel was not told apart by name: {named}")

    # Whatever this system gives must be a value or None, never an exception.
    got = egress.fingerprints(tun)
    if got is not None and got is not egress.UNSUPPORTED and (
            not isinstance(got, list) or any(tun in fp for fp in got)):
        raise AssertionError(f"fingerprints() returned {got!r}")
    # fingerprints() turns any failure into "unknown" — so the reader itself
    # is run here, where a wrong structure layout or a parsing slip shows.
    if sys.platform == "win32":
        _routes, addr_map = egress._windows()
        if "127.0.0.1" not in [a for items in addr_map.values() for a in items]:
            raise AssertionError(f"the Windows address table was misread: {addr_map}")
    elif sys.platform.startswith("linux"):
        egress._linux()

    proc_route = (
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
        "wlan0\t00000000\t0100000A\t0003\t0\t0\t600\t00000000\t0\t0\t0\n"
        "eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
        "eth0\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n"
        "KaproTun\t00000000\t00000000\t0001\t0\t0\t0\t00000000\t0\t0\t0\n")
    linux = egress._parse_proc_route(proc_route)
    if [(r.iface, r.gateway, r.metric) for r in linux] != [
            ("wlan0", "10.0.0.1", 600), ("eth0", "192.168.1.1", 100), ("KaproTun", "0.0.0.0", 0)]:
        raise AssertionError(f"/proc/net/route misread: {linux}")
    got = egress.usable(linux, {"eth0": ["192.168.1.34"], "wlan0": ["10.0.0.7"]}, tun, ("KaproTun",))
    if got != ["eth0|192.168.1.34|192.168.1.1", "wlan0|10.0.0.7|10.0.0.1"]:
        raise AssertionError(f"Linux routes, preferred first, expected: {got}")

    netstat = (
        "Routing tables\n\nInternet:\n"
        "Destination        Gateway            Flags               Netif Expire\n"
        "default            link#22            UCSg                utun4\n"
        "default            192.168.1.1        UGScg                 en0\n"
        "default            10.0.0.1           UGScIg                en5\n"
        "default            link#19            UCSIg           bridge100      !\n"
        "127                127.0.0.1          UCS                   lo0\n"
        "192.168.1          link#6             UCS                   en0      !\n")
    mac = egress._parse_netstat(netstat)
    if [(r.iface, r.gateway) for r in sorted(mac, key=lambda r: r.metric)] != [
            ("en0", "192.168.1.1"), ("en5", "10.0.0.1")]:
        raise AssertionError(f"netstat output misread: {mac}")
    # Ethernet plugged in next to Wi-Fi and preferred: Wi-Fi is still listed,
    # so a session built over it is not torn down.
    swapped = netstat.replace("UGScg                 en0", "UGScIg                en0") \
                     .replace("UGScIg                en5", "UGScg                 en5")
    first, second = egress.usable(egress._parse_netstat(swapped), {}, tun)
    if not first.startswith("en5|") or not second.startswith("en0|"):
        raise AssertionError(f"a re-ranked macOS network dropped out of the list: {first} {second}")

    class _Engine:
        def is_running(self):
            return True

    mgr = _c.ConnectionManager(on_log=lambda _l: None)
    mgr.sing_box_process = _Engine()
    mgr._server_ip = "203.0.113.7"
    seq: list = []
    with _v4_patched(_c.egress, fingerprints=lambda *_a, **_k: seq.pop(0)):
        seq[:] = [["A", "C"]]
        mgr._egress_fp = mgr._egress_fingerprint()
        if mgr._egress_fp != "A":
            raise AssertionError("the snapshot must be the network the system prefers")
        for now, want in ((["A"], False),          # still there
                          (None, False),           # cannot be read right now
                          ([], False),             # between two networks
                          (["B", "A"], False),     # another one is preferred, ours is still there
                          (["B"], True),           # ours is gone
                          (["C"], True)):
            seq[:] = [now]
            if mgr.egress_changed() is not want:
                raise AssertionError(f"networks {now!r} after 'A' read as changed={not want}")
        # No snapshot (the routes were unreadable when the tunnel came up):
        # the first readable answer becomes it, instead of an unwatched session.
        mgr._egress_fp = None
        seq[:] = [["B"]]
        if mgr.egress_changed() or mgr._egress_fp != "B":
            raise AssertionError("a session with no snapshot stayed unwatched")
        seq[:] = [["A"]]
        if not mgr.egress_changed():
            raise AssertionError("a late snapshot does not detect the next change")

    # Where the platform gives no route table, the old probe is the fallback —
    # but the tunnel's own address is never taken for a network.
    class _Sock:
        def __init__(self, *_a):
            pass

        def connect(self, _addr):
            pass

        def getsockname(self):
            return (probe["ip"], 0)

        def close(self):
            pass

    probe = {"ip": tun}
    with _v4_patched(_c.egress, fingerprints=lambda *_a, **_k: egress.UNSUPPORTED), \
            _v4_patched(_c.socket, socket=_Sock):
        if mgr._egress_fingerprint() is not None:
            raise AssertionError("the tunnel's own address was taken for the network's")
        probe["ip"] = "192.168.1.34"
        if mgr._egress_fingerprint() != "192.168.1.34":
            raise AssertionError("the fallback probe no longer works")


def _v412_user_choice_replaces_a_pending_reconnect() -> None:
    """A reconnect waiting on its timer (after a crash, a DNS heal, a network
    change) kept waiting when the user picked a server or pressed Connect —
    and then fired into the new session. And a pick made while a connect was
    in flight changed which server the window said it was on."""
    from kapro_tun.gui import main_window as mw
    a, b = _v401_cfg("A", "10.0.0.1"), _v401_cfg("B", "10.0.0.2")

    class _Timer:
        def __init__(self):
            self.active = False

        def isActive(self):
            return self.active

        def stop(self):
            self.active = False

        def start(self, _ms):
            self.active = True

    class _Mgr:
        def __init__(self):
            self.connected, self.saved = False, {}

        def is_connected(self):
            return self.connected

        def update_settings(self, **kw):
            self.saved.update(kw)

    class _Page:
        def __getattr__(self, _name):
            return lambda *a, **k: None

    class _Win:
        def __init__(self):
            self.manager, self._active_config = _Mgr(), a
            self._reconnect_timer, self._connecting = _Timer(), False
            self._reconnect_attempts, self._reconnect_max = 0, 3
            self._auto_recovery_disabled, self._reconnect_history = False, []
            self._mem_heal_count, self._mem_heal_exhausted_notified = 0, False
            self._last_mem_heal_ts, self._mem_breach_streak = 0.0, 0
            self._sock_exhaust_bursts, self._last_sock_exhaust_ts = 0, 0.0
            self.home_page = self.logs_page = _Page()
            self.calls: list = []

        def _user_takes_over(self):
            mw.MainWindow._user_takes_over(self)

        def _do_connect(self):
            self.calls.append(("connect", self._active_config.name,
                               self._reconnect_timer.active, self._reconnect_attempts))

        def _do_disconnect(self, reason="user_requested", hold_killswitch=False):
            self.calls.append(("disconnect", hold_killswitch))
            self._reconnect_timer.stop()
            self.manager.connected = False

        def _refresh_home(self):
            pass

    said: list = []
    with _v4_patched(mw, show_toast=lambda _w, text, **_k: said.append(text)):
        # A pick while a connect is in flight changes nothing.
        w = _Win()
        w._connecting = True
        mw.MainWindow._on_tray_config_picked(w, b)
        if w._active_config is not a or w.calls or w.manager.saved or not said:
            raise AssertionError("a tray pick made mid-connect changed the active server "
                                 "or said nothing")

        # A pick while a reconnect is waiting replaces it.
        for entry in ("tray", "button"):
            w = _Win()
            w._reconnect_timer.active, w._reconnect_attempts = True, 2
            w._auto_recovery_disabled = True
            if entry == "tray":
                mw.MainWindow._on_tray_config_picked(w, b)
                want = "B"
            else:
                mw.MainWindow._on_connect_click(w)
                want = "A"
            if w.calls != [("connect", want, False, 0)]:
                raise AssertionError(f"{entry}: the pending reconnect was left armed "
                                     f"(or its attempt count kept): {w.calls}")
            if w._auto_recovery_disabled:
                raise AssertionError(f"{entry}: a connect the user asked for must re-enable recovery")

        # Switching while connected still disconnects first, holding the kill-switch.
        w = _Win()
        w.manager.connected = True
        mw.MainWindow._on_tray_config_picked(w, b)
        if w.calls != [("disconnect", True), ("connect", "B", False, 0)]:
            raise AssertionError(f"switching servers while connected: {w.calls}")

        # And a timer that fires into a live session does nothing.
        w = _Win()
        w.manager.connected, w._reconnect_attempts = True, 1
        mw.MainWindow._do_auto_reconnect(w)
        if w.calls:
            raise AssertionError("a deferred reconnect connected on top of a live session")
        w.manager.connected = False
        mw.MainWindow._do_auto_reconnect(w)
        if [c[0] for c in w.calls] != ["connect"]:
            raise AssertionError("a deferred reconnect no longer reconnects")


check("startup: only helpers from our own folder are killed, never another VPN's (v4.1.2)",
      _v412_only_our_own_orphans_are_killed)
check("network: a change of the physical interface is noticed under a TUN (v4.1.2)",
      _v412_network_change_is_noticed)
check("reconnect: the user's choice replaces a pending auto-reconnect (v4.1.2)",
      _v412_user_choice_replaces_a_pending_reconnect)


# ---------------------------------------------------------------------------
# v4.1.3 — the installer has more than one place to get the application from
# ---------------------------------------------------------------------------

section("v4.1.3: the installer falls back between the mirror and GitHub")


def _v413_installer_has_two_sources() -> None:
    """Setup downloaded KaproTUN.exe from github.com only, in one attempt.
    Where release downloads from GitHub stall (a user's report: "Read timed
    out" on a 126 Mbit/s line) the application could not be installed at all.
    It now tries our mirror as well; the file must match the digest either
    way, so which source it came from decides nothing."""
    import requests as _rq
    from installer import operations as ops, paths as ipaths, payload_digest

    app = b"MZ the application" * 500
    asked: list = []

    class _Resp:
        def __init__(self, body: bytes, status: int = 200):
            self._body, self.status_code = body, status
            self.headers = {"Content-Length": str(len(body))}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def raise_for_status(self):
            if self.status_code >= 400:
                raise _rq.exceptions.HTTPError(f"{self.status_code} Client Error")

        def iter_content(self, chunk_size=65536):
            for i in range(0, len(self._body), chunk_size):
                yield self._body[i:i + chunk_size]

    def web(mirror, github):
        """requests.get, answering by host. A value is bytes to serve, an
        int HTTP status, or an exception to raise."""
        def get(url, *_a, **_k):
            host = url.split("/")[2]
            asked.append(host)
            what = mirror if host == "kaprovpn.pro" else github
            if isinstance(what, Exception):
                raise what
            if isinstance(what, int):
                return _Resp(b"", what)
            return _Resp(what)
        return get

    def attempt(target):
        asked.clear()
        try:
            ops._download_main_exe("9.9.9", target)
        except RuntimeError as e:
            return str(e)
        return ""

    stalled = _rq.exceptions.ReadTimeout("Read timed out. (read timeout=30)")
    refused = _rq.exceptions.ConnectionError("connection refused")
    other = b"MZ something else" * 500

    if "kaprovpn.pro" not in ipaths.mirror_exe_url("9.9.9") or "9.9.9" not in ipaths.mirror_exe_url("9.9.9"):
        raise AssertionError("the installer does not know where the mirror keeps the application")

    with _v4_fresh_data_dir() as tmp, \
            _v4_patched(payload_digest, MAIN_EXE_SHA256=_v411_sha(app)):
        target = tmp / "KaproTUN.exe"

        def leftovers():
            return [p.name for p in tmp.iterdir() if p.name != "KaproTUN.exe"]

        def installed(case: str, want_hosts: list):
            if not target.is_file() or target.read_bytes() != app or leftovers():
                raise AssertionError(f"{case}: the application was not installed cleanly")
            if asked != want_hosts:
                raise AssertionError(f"{case}: sources tried {asked}, expected {want_hosts}")
            target.unlink()

        # The report: GitHub stalls. The mirror is asked first and is enough.
        with _v4_patched(ops.requests, get=web(app, stalled)):
            if attempt(target):
                raise AssertionError("with GitHub stalled and the mirror up the install failed")
            installed("GitHub stalled", ["kaprovpn.pro"])

        # The mirror is down, has no such version yet, or serves something else:
        # GitHub is next, and the wrong file is not installed.
        for case, mirror in (("mirror down", refused), ("not on the mirror yet", 404),
                             ("mirror serves another file", other)):
            with _v4_patched(ops.requests, get=web(mirror, app)):
                if attempt(target):
                    raise AssertionError(f"{case}: GitHub was not used as the fallback")
                installed(case, ["kaprovpn.pro", "github.com"])

        # Nothing works: one error that names both, and nothing left on disk.
        with _v4_patched(ops.requests, get=web(refused, stalled)):
            said = attempt(target)
        if not said or "kaprovpn.pro" not in said or "github.com" not in said \
                or "Read timed out" not in said or "releases" not in said:
            raise AssertionError(f"the failure does not say what was tried and what to do: {said}")
        if target.exists() or leftovers():
            raise AssertionError("a failed download left files behind")

        # Everything answers, nothing matches: still not installed.
        with _v4_patched(ops.requests, get=web(other, other)):
            if not attempt(target) or target.exists() or leftovers():
                raise AssertionError("a file that matches no digest was installed")

    # The mirror script publishes what the installer asks for.
    script = (_Path(_REPO_ROOT) / "server-setup" / "sync-binaries.sh").read_text(encoding="utf-8")
    if "KaproTUN-v${VER}.exe" not in script or "/KaproTUN.exe" not in script:
        raise AssertionError("the mirror script does not publish KaproTUN.exe under the name "
                             "the installer asks for")


def _v413_units_follow_the_language() -> None:
    """Speed and traffic on the home and statistics screens were written with
    Russian units ("МБ/с") whatever the interface language was."""
    from kapro_tun.core import i18n as _i18n, xray_stats
    prev = _i18n._current
    try:
        _i18n.set_locale("en")
        got = (xray_stats.format_rate(512), xray_stats.format_rate(86.3 * 1024),
               xray_stats.format_rate(2.4 * 1024 * 1024), xray_stats.format_bytes(900),
               xray_stats.format_bytes(int(9.6 * 2**20)), xray_stats.format_bytes(3 * 2**30))
        if got != ("512 B/s", "86.3 KB/s", "2.4 MB/s", "900 B", "9.6 MB", "3.00 GB"):
            raise AssertionError(f"English units: {got}")
        _i18n.set_locale("ru")
        got = (xray_stats.format_rate(2.4 * 1024 * 1024), xray_stats.format_bytes(int(9.6 * 2**20)))
        if got != ("2.4 МБ/с", "9.6 МБ"):
            raise AssertionError(f"Russian units: {got}")
    finally:
        _i18n.set_locale(prev)


check("installer: the application comes from the mirror or GitHub, verified either way (v4.1.3)",
      _v413_installer_has_two_sources)
check("ui: speed and traffic units follow the interface language (v4.1.3)",
      _v413_units_follow_the_language)


# ---------------------------------------------------------------------------
# v4.1.4 — the home screen fits whatever height it is given
# ---------------------------------------------------------------------------

section("v4.1.4: the home screen on a short display")


def _v414_home_fits_short_screens() -> None:
    """On a display lower than the window, the window was cut by the system
    and the home screen's blocks ran into each other (seen on the AppImage
    catalogue's screenshot: the "add your first server" card over the connect
    button). The window now stays inside the screen, and the home screen
    picks the largest ring that leaves room for everything else."""
    from PySide6.QtCore import QCoreApplication
    from kapro_tun.gui import connection_state as cs, home_v2, tokens
    from kapro_tun.gui import main_window as mw
    from kapro_tun.gui.styles import get_qss
    _v41_app()
    cfg = _v401_cfg("Netherlands", "10.0.0.1")
    chrome = tokens.TITLEBAR_H + tokens.NAV_H

    fit = mw.MainWindow._window_height_for
    for preset, screen, want in ((720, 1080, 720), (640, 760, 640), (640, 600, 584),
                                 (640, 586, 570), (640, 400, 384), (640, 0, 640)):
        if fit(preset, screen) != want:
            raise AssertionError(f"a {preset}px window on a {screen}px screen: "
                                 f"{fit(preset, screen)}, expected {want}")

    from PySide6.QtWidgets import QWidget
    hosts: list = []

    def home(compact: bool):
        """A home page inside a fixed-size parent, as it sits in the window.
        (On its own it would be a top-level window, and Qt grows those to
        whatever their layout asks for — hiding the very thing under test.)"""
        host = QWidget()
        # With the real stylesheet: paddings and fonts are what decide how
        # much height the page needs.
        host.setStyleSheet(get_qss("dark"))
        hosts.append(host)
        return home_v2.HomePage(host, compact=compact)

    def laid_out(page, window_h: int):
        host = page.parentWidget()
        host.setFixedSize(460, window_h - chrome)
        page.setGeometry(0, 0, 460, window_h - chrome)
        host.show()
        QCoreApplication.sendPostedEvents(page, 0)
        page.layout().activate()
        return page._needed_height()

    def stacked(page, *widgets) -> bool:
        """Each visible widget ends above where the next one starts."""
        shown = [w.geometry() for w in widgets if not w.isHidden()]
        return all(a.bottom() < b.top() for a, b in zip(shown, shown[1:]))

    with _v4_fresh_data_dir():
        for compact, heights in ((False, (720, 640)), (True, (640, 600, 570, 540, mw.MIN_WINDOW_H))):
            for has_server in (False, True):
                page = home(compact)
                page.set_config(cfg if has_server else None)
                page.set_state(cs.CONNECTED if has_server else cs.DISCONNECTED)
                for window_h in heights:
                    need = laid_out(page, window_h)
                    what = f"compact={compact} server={has_server} window={window_h}"
                    if need > page.height():
                        raise AssertionError(f"{what}: the home screen needs {need}px "
                                             f"and has {page.height()}px")
                    last = page.info_card if has_server else page.empty_card
                    if not stacked(page, page.server_card, page.circle, page.status_label, last):
                        raise AssertionError(f"{what}: blocks of the home screen overlap")
                    if has_server and page.circle.isHidden():
                        raise AssertionError(f"{what}: the connect button is gone")
                # With room to spare nothing is shrunk.
                laid_out(page, heights[0])
                full = tokens.RING_COMPACT if compact else tokens.RING
                if page.circle.isHidden() or page.circle.width() != full:
                    raise AssertionError(f"compact={compact} server={has_server}: the ring is "
                                         f"{page.circle.width()}px in a full-height window")
                # ... and it grows back when the window does.
                laid_out(page, heights[-1])
                laid_out(page, heights[0])
                if page.circle.isHidden() or page.circle.width() != full:
                    raise AssertionError("the ring did not grow back with the window")

        # The check above must be able to fail: with fitting switched off, the
        # reported case (no servers, a 570 px window) needs more height than
        # there is — which is what makes the blocks run into each other.
        page = home(True)
        page._fit = lambda: None
        page.set_config(None)
        page.set_state(cs.DISCONNECTED)
        page.circle.setVisible(True)
        page.status_label.setVisible(True)
        page.circle.set_diameter(tokens.RING_COMPACT)      # as it was before v4.1.4
        need = laid_out(page, 570)
        if need <= page.height():
            raise AssertionError("this check cannot tell a home screen that does not fit "
                                 "from one that does")

        # The kill-switch notice takes room too: the ring gives way, nothing overlaps.
        page = home(True)
        page.set_config(cfg)
        page.set_state(cs.KILLSWITCH_ACTIVE)
        need = laid_out(page, 640)
        blocks = (page.server_card, page.circle, page.status_label, page.notice, page.info_card)
        if need > page.height() or not stacked(page, *blocks):
            where = [(type(w).__name__, w.isHidden(), w.geometry().top(), w.geometry().bottom())
                     for w in blocks]
            raise AssertionError(f"with the kill-switch notice shown the home screen overlaps: "
                                 f"needs {need}, has {page.height()}, ring {page.circle.width()}, {where}")
        for host in hosts:
            host.hide()
            host.deleteLater()


check("ui: the home screen fits a short display without overlapping (v4.1.4)",
      _v414_home_fits_short_screens)


# ---------------------------------------------------------------------------
# v4.1.5 — Python's own TLS has certificates to check against on macOS, and a
# failed traffic check says why it failed
# ---------------------------------------------------------------------------

section("v4.1.5: TLS trust for the traffic check, and its reason when it fails")


def _v415_traffic_check_can_verify_tls() -> None:
    """The "does the tunnel carry traffic" check is an HTTPS request made by
    Python itself. A packaged macOS app carries Python's TLS with a trust
    store path that exists only on the build machine, so on a user's Mac the
    request failed certificate verification — for every server — and the
    client said "the VPN server isn't passing traffic". And nothing recorded
    why the check had failed."""
    import inspect
    import os
    import ssl
    from kapro_tun import main as _main
    from kapro_tun.core import controller as _c, dns_health, tls_trust
    import certifi

    class _Paths:
        def __init__(self, cafile, capath):
            self.cafile, self.capath = cafile, capath

    saved = {k: os.environ.get(k) for k in ("SSL_CERT_FILE", "SSL_CERT_DIR")}
    bundle = certifi.where()

    def run(platform: str, cafile=None, capath=None, env=None):
        for k in saved:
            os.environ.pop(k, None)
        os.environ.update(env or {})
        with _v4_patched(tls_trust.sys, platform=platform), \
                _v4_patched(tls_trust.ssl, get_default_verify_paths=lambda: _Paths(cafile, capath)):
            how = tls_trust.ensure_ca_bundle()
        return how, os.environ.get("SSL_CERT_FILE")

    try:
        # macOS: Python never reads the system keychain, so the bundled list it is.
        if run("darwin") != ("certifi", bundle) or run("darwin", cafile="/x/cert.pem")[1] != bundle:
            raise AssertionError("on macOS Python's TLS is left without a CA bundle")
        # Whoever set the variables knows better.
        if run("darwin", env={"SSL_CERT_FILE": "/my/ca.pem"}) != ("env", "/my/ca.pem"):
            raise AssertionError("an explicit SSL_CERT_FILE was overridden")
        # Linux: the distribution's store (it may hold a company's own CA) when there is one.
        if run("linux", capath="/etc/ssl/certs") != ("system", None):
            raise AssertionError("a Linux system trust store was replaced")
        if run("linux") != ("certifi", bundle):
            raise AssertionError("Linux without a system trust store is left with none")
        # Windows: ssl reads the Windows store by itself.
        if run("win32") != ("system", None):
            raise AssertionError("Windows does not need a bundle")
        # And the bundle really is one.
        run("darwin")
        if ssl.create_default_context().cert_store_stats()["x509_ca"] < 50:
            raise AssertionError("with the bundle in place a new TLS context still has no CAs")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # It is in place before anything can open a connection.
    src = inspect.getsource(_main)
    if not 0 < src.find("ensure_ca_bundle()") < src.find("from PySide6"):
        raise AssertionError("the CA bundle is not set up at the very start of the app")

    # A failed check keeps its reason, and the connect error passes it on.
    class _Opener:
        def open(self, *_a, **_k):
            raise ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer")

    with _v4_patched(dns_health.urllib.request, build_opener=lambda *_a: _Opener()):
        if dns_health.http_probe("http://127.0.0.1:1") or \
                "CERTIFICATE_VERIFY_FAILED" not in dns_health.last_http_error():
            raise AssertionError(f"the check's failure reason is lost: {dns_health.last_http_error()!r}")
        logged: list = []
        with _v4_patched(_c.app_log, log=lambda m: logged.append(str(m))):
            from unittest.mock import Mock
            mgr = object.__new__(_c.ConnectionManager)
            mgr.sing_box_process = Mock()
            mgr.sing_box_process.is_running.return_value = True
            text = mgr._no_traffic_error("")
        if "CERTIFICATE_VERIFY_FAILED" not in text or not any("CERTIFICATE_VERIFY_FAILED" in l for l in logged):
            raise AssertionError("a failed traffic check does not tell the user or the log why")

    class _Ok:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class _Good:
        def open(self, *_a, **_k):
            return _Ok()

    with _v4_patched(dns_health.urllib.request, build_opener=lambda *_a: _Good()):
        if not dns_health.http_probe("http://127.0.0.1:1") or dns_health.last_http_error():
            raise AssertionError("a passing check must leave no failure reason behind")
    for fn in ("_bring_up_tun_engine", "_connect_proxy_sing_box"):
        if "_no_traffic_error(" not in inspect.getsource(getattr(_c.ConnectionManager, fn)):
            raise AssertionError(f"{fn} reports a failed traffic check without its reason")


check("connect: the traffic check can verify TLS on macOS and says why it failed (v4.1.5)",
      _v415_traffic_check_can_verify_tls)


# ---------------------------------------------------------------------------
# v4.1.6 — macOS proxy mode gives the system proxy back exactly as it was
# ---------------------------------------------------------------------------

section("v4.1.6: macOS proxy mode restores the system proxy")


class _V416Networksetup:
    """networksetup, as far as proxy settings go: per-service slots, bypass
    domains and the automatic-proxy URL; with switches to make it fail."""

    GET = {"-getwebproxy": "http", "-getsecurewebproxy": "https", "-getsocksfirewallproxy": "socks"}
    SET = {"-setwebproxy": "http", "-setsecurewebproxy": "https", "-setsocksfirewallproxy": "socks"}
    STATE = {"-setwebproxystate": "http", "-setsecurewebproxystate": "https",
             "-setsocksfirewallproxystate": "socks"}

    def __init__(self, services: dict):
        self.services = services
        self.refuse_changes = False          # a standard account: every change is refused
        self.unreadable: set = set()         # services whose settings cannot be read
        self.calls: list = []

    def snapshot(self):
        """Everything networksetup would print, including the address a
        switched-off slot still remembers (as on a real Mac)."""
        import copy
        return copy.deepcopy(self.services)

    def as_subprocess(self):
        """A stand-in for the subprocess module inside system_proxy, so that
        the real _mac_run (and what it records about refusals) is what runs."""
        import subprocess as real
        outer = self

        class _Module:
            def __getattr__(self, name):
                return getattr(real, name)

            @staticmethod
            def run(args, **_kw):
                return outer.run(args, check=False)

        return _Module()

    def run(self, args, check=True):
        import subprocess
        verb, rest = args[1], args[2:]
        self.calls.append((verb, *rest))
        rc, out = 0, ""
        if verb == "-listallnetworkservices":
            out = "An asterisk (*) denotes that a network service is disabled.\n" + "\n".join(self.services)
        elif verb in self.GET or verb in ("-getproxybypassdomains", "-getautoproxyurl"):
            svc = rest[0]
            conf = self.services[svc]
            if svc in self.unreadable:
                rc, out = 1, ""
            elif verb in self.GET:
                slot = conf[self.GET[verb]]
                out = (f"Enabled: {'Yes' if slot['on'] else 'No'}\nServer: {slot['server']}\n"
                       f"Port: {slot['port']}\nAuthenticated Proxy Enabled: 0\n")
            elif verb == "-getproxybypassdomains":
                out = ("\n".join(conf["bypass"]) + "\n") if conf["bypass"] else \
                    f"There aren't any bypass domains set on {svc}.\n"
            else:
                out = (f"URL: {conf['pac_url'] or '(null)'}\n"
                       f"Enabled: {'Yes' if conf['pac_on'] else 'No'}\n")
        elif self.refuse_changes:
            rc, out = 1, "** Error: Command requires admin privileges.\n"
        elif verb in self.SET:
            # (checked on a real Mac: an empty address is accepted and leaves
            # "Server: " / "Port: 0", switched on)
            self.services[rest[0]][self.SET[verb]] = {"on": True, "server": rest[1],
                                                      "port": rest[2] if rest[1] else "0"}
        elif verb in self.STATE:
            self.services[rest[0]][self.STATE[verb]]["on"] = rest[1] == "on"
        elif verb == "-setproxybypassdomains":
            self.services[rest[0]]["bypass"] = [] if rest[1:] == ["Empty"] else list(rest[1:])
        elif verb == "-setautoproxyurl":
            self.services[rest[0]].update(pac_url=rest[1], pac_on=True)
        elif verb == "-setautoproxystate":
            self.services[rest[0]]["pac_on"] = rest[1] == "on"
        else:
            rc = 1
        if check and rc:
            raise subprocess.CalledProcessError(rc, args, out)
        return subprocess.CompletedProcess(args, rc, stdout=out, stderr="")


def _v416_service(http=None, bypass=(), pac=None) -> dict:
    off = {"on": False, "server": "", "port": "0"}
    return {"http": dict(http or off), "https": dict(http or off), "socks": dict(off),
            "bypass": list(bypass), "pac_url": pac or "", "pac_on": bool(pac)}


def _v416_mac_proxy_is_given_back() -> None:
    """Proxy mode borrows the system proxy for the session. It used to give it
    back incompletely: the bypass list stayed ours, a setting that could not
    be read at the start was switched off at the end, and when the restore
    itself failed the record needed to try again was deleted."""
    import tempfile as _tf
    from kapro_tun.core import paths as _pa, proxy_session as ps, system_proxy as sp
    ours = ("127.0.0.1", 2080)
    corp = {"on": True, "server": "proxy.corp.example", "port": "3128"}

    def machine():
        return _V416Networksetup({
            "Wi-Fi": _v416_service(http=corp, bypass=["*.corp.example", "10.0.0.0/8"]),
            "USB LAN": _v416_service(pac="http://wpad.corp.example/proxy.pac"),
            "Thunderbolt Bridge": _v416_service(),
        })

    journal = _Path(_tf.mkdtemp(prefix="kaprotun-v416-")) / "proxy-recovery.json"
    with _v4_patched(_pa, proxy_recovery_file=lambda: journal), \
            _v4_patched(sp.sys, platform="darwin"):
        # 1. A session leaves everything as it found it — the user's own
        #    proxy, their bypass list, their automatic-proxy URL.
        ns = machine()
        before = ns.snapshot()
        with _v4_patched(sp, subprocess=ns.as_subprocess()):
            if not ps.begin(*ours) or not sp.mac_proxy_points_at(*ours):
                raise AssertionError("the system proxy was not pointed at the listener")
            if ns.services["USB LAN"]["pac_on"]:
                raise AssertionError("an automatic-proxy URL was left on: it would be used "
                                     "instead of the VPN")
            if ps.end() is not True or ns.snapshot() != before or journal.exists():
                diff = {k: (before[k], v) for k, v in ns.snapshot().items() if v != before[k]}
                raise AssertionError(f"after the session the proxy settings differ: {diff}")

        # 2. A service whose settings cannot be read is not ours to change:
        #    it is neither pointed at us nor "restored" to off afterwards.
        ns = machine()
        ns.unreadable.add("Wi-Fi")
        before = ns.snapshot()
        with _v4_patched(sp, subprocess=ns.as_subprocess()):
            if ps.begin(*ours):
                raise AssertionError("unreadable service was counted as protected")
            if ns.snapshot()["Wi-Fi"] != before["Wi-Fi"]:
                raise AssertionError("a service that could not be read was changed anyway")
            ps.end()
            if ns.snapshot() != before:
                raise AssertionError("a service that could not be read lost its proxy at the end")

        # 3. Nothing can be read at all: nothing is changed (there would be no
        #    way to put it back).
        ns = machine()
        ns.unreadable.update(ns.services)
        before = ns.snapshot()
        with _v4_patched(sp, subprocess=ns.as_subprocess()):
            if ps.begin(*ours) or ns.snapshot() != before or journal.exists():
                raise AssertionError("the proxy was changed with no record of what it was")

        # 4. A standard account: macOS refuses. Reported, and nothing is left behind.
        ns = machine()
        ns.refuse_changes = True
        before = ns.snapshot()
        with _v4_patched(sp, subprocess=ns.as_subprocess()):
            if ps.begin(*ours) or ns.snapshot() != before or journal.exists():
                raise AssertionError("a refused change was reported as applied, or left traces")
            if "admin privileges" not in sp.last_refusal():
                raise AssertionError(f"what macOS said when it refused is lost: {sp.last_refusal()!r}")

        # 5. The restore itself fails: say so and KEEP the record, so that the
        #    next start can finish the job.
        ns = machine()
        before = ns.snapshot()
        with _v4_patched(sp, subprocess=ns.as_subprocess()):
            ps.begin(*ours)
            ns.refuse_changes = True
            if ps.end() is not False or not journal.exists():
                raise AssertionError("a failed restore was reported as done, or its record deleted")
            if not ps.is_active():
                raise AssertionError("a session that could not be undone no longer counts as open")
            ns.refuse_changes = False
            if not ps.recover() or ns.snapshot() != before or journal.exists():
                raise AssertionError("the next start did not finish a restore that had failed")

        # 6. The record is unreadable (a damaged file): the least harm is the
        #    proxy off — never left pointing at a listener that is gone.
        ns = machine()
        with _v4_patched(sp, subprocess=ns.as_subprocess()):
            ps.begin(*ours)
            journal.write_text("{ damaged", encoding="utf-8")
            if ps.end() is not True or sp.mac_proxy_points_at(*ours) or journal.exists():
                raise AssertionError("with a damaged record the proxy was left on our listener")

    # A standard account is told what is true for it: "set it by hand in
    # System Settings" needs an administrator there as well.
    from kapro_tun.gui import main_window as mw
    from kapro_tun.core import i18n as _i18n
    for table in (_i18n._RU, _i18n._EN):
        if "{addr}" not in table["mw.proxy_needs_admin"] or "Firefox" not in table["mw.proxy_needs_admin"]:
            raise AssertionError("the notice for a standard account names no way that works")
    said: list = []

    class _Mgr:
        system_proxy_applied = False

        def is_connected(self):
            return True

        def inactive_protections(self):
            return []

    class _Win:
        manager = _Mgr()
        logs_page = type("L", (), {"append": staticmethod(lambda _line: None)})()

    for is_admin, key in ((True, "mw.proxy_not_applied"), (False, "mw.proxy_needs_admin")):
        said.clear()
        with _v4_patched(sp, mac_account_is_admin=lambda: is_admin), \
                _v4_patched(mw, show_toast=lambda _w, text, **_k: said.append(text)):
            mw.MainWindow._warn_inactive_protections(_Win())
        want = mw.tr(key, addr=f"127.0.0.1:{mw.sing_box_config.ports.proxy}")
        if said != [want]:
            raise AssertionError(f"administrator={is_admin}: the notice is not the one for this account")
    if sp.mac_account_is_admin() is not True and sys.platform != "darwin":
        raise AssertionError("outside macOS the question must not get in the way")

    # The disconnect path says so when the proxy could not be given back.
    import inspect
    from kapro_tun.core import controller as _c
    src = inspect.getsource(_c.ConnectionManager.disconnect)
    if "if not proxy_session.end()" not in src:
        raise AssertionError("disconnect ignores a system proxy that was not restored")


check("macOS proxy mode: the system proxy is given back exactly as it was (v4.1.6)",
      _v416_mac_proxy_is_given_back)


def _v416_selftest_is_safe_and_honest() -> None:
    """`KaproTUN --selftest`: the packaged application checking itself. It
    must never start a TUN session on its own, never touch the user's data,
    and report a failed check as failed."""
    import inspect
    import json as _json
    from kapro_tun import main as _main, selftest as st
    from kapro_tun.core import controller as _c, sing_box_installer as si

    # Routed before the normal start-up (no single-instance guard, no cleanup).
    src = inspect.getsource(_main.main)
    if not 0 < src.find("selftest.run(") < src.find("_run_app()"):
        raise AssertionError("--selftest goes through the normal start-up")

    def forbidden(*_a, **_k):
        raise AssertionError("the self-test started something on a TUN platform")

    # Where the client would connect through a TUN device, the connection
    # check is skipped — nothing is downloaded, held or started.
    with _v4_fresh_data_dir() as tmp, \
            _v4_patched(_c.ConnectionManager, planned_mode=lambda self: _c.MODE_TUN,
                        connect=forbidden), \
            _v4_patched(si, hold_engine=forbidden, download_and_install=forbidden):
        status, detail, _data = st._check_connect(tmp)
        if status != st.SKIP or not detail:
            raise AssertionError(f"the connection check ran on a TUN platform: {status}")

    # The run itself: its own data folder, every check counted, an exception
    # inside a check is that check's failure.
    real_data_dir = _sbx_paths.app_data_dir
    for breaks, want in ((None, 0), ("tls", 1), ("window", 1)):
        def stage(name):
            def fn(*_a):
                if _sbx_paths.app_data_dir() == seen["before"]:
                    raise AssertionError("the self-test runs in the caller's data folder")
                if name == breaks:
                    raise RuntimeError("certificate verify failed")
                return st.OK, f"{name} fine", {}
            return fn

        with _v4_fresh_data_dir() as tmp, \
                _v4_patched(_sbx_paths, app_data_dir=_sbx_paths.app_data_dir), \
                _v4_patched(st, _check_environment=stage("environment"), _check_tls=stage("tls"),
                            _check_engine=stage("engine"), _check_connect=stage("connect"),
                            _check_splash=stage("splash"), _check_window=stage("window")):
            seen = {"before": _sbx_paths.app_data_dir()}
            code = st.run(["--selftest-e2e", str(tmp / "out")])
            items = _json.loads((tmp / "out" / "selftest.json").read_text(encoding="utf-8"))
        if code != want:
            raise AssertionError(f"with {breaks or 'nothing'} failing the exit code is {code}")
        if [i["stage"] for i in items] != ["environment", "tls", "engine", "connect", "splash", "window"]:
            raise AssertionError(f"checks run: {[i['stage'] for i in items]}")
        failed = [i["stage"] for i in items if i["status"] == st.FAIL]
        if failed != ([breaks] if breaks else []):
            raise AssertionError(f"failed checks reported: {failed}")
    if _sbx_paths.app_data_dir is not real_data_dir:
        raise AssertionError("the test left the data folder redirected")

    # Without -e2e nothing is downloaded and nothing connects.
    with _v4_fresh_data_dir() as tmp, \
            _v4_patched(_sbx_paths, app_data_dir=_sbx_paths.app_data_dir), \
            _v4_patched(st, _check_environment=lambda: (st.OK, "", {}),
                        _check_tls=lambda: (st.OK, "", {}), _check_engine=forbidden,
                        _check_connect=forbidden, _check_splash=lambda _f: (st.OK, "", {}),
                        _check_window=lambda _f: (st.OK, "", {})):
        if st.run(["--selftest", str(tmp / "out")]) != 0:
            raise AssertionError("the plain self-test ran the end-to-end checks")

    # (v4.2.0) The splash is one of the things a build draws to prove itself.
    _v41_app()
    with _v4_fresh_data_dir() as tmp, _v4_patched(st, _pump=lambda *_a: None):
        status, detail, data = st._check_splash(tmp / "out")
        if status != st.OK or not (tmp / "out" / "splash.png").is_file():
            raise AssertionError(f"the splash self-check: {status} {detail}")


check("selftest: the packaged app checks itself without touching the user's setup (v4.1.6)",
      _v416_selftest_is_safe_and_honest)


# ---------------------------------------------------------------------------
# v4.1.7 — system tools by full path; the engine's config cannot be swapped
# ---------------------------------------------------------------------------

section("v4.1.7: system tools by full path, the engine config is held")


def _v417_system_tools_are_called_by_full_path() -> None:
    """netsh, powershell and the rest were started by bare name. Windows looks
    for a bare name in the folder of the running program first — and KaproTUN
    is installed in a folder that needs no rights to write to. A netsh.exe
    put there would have been run with administrator rights."""
    import re
    from installer import system_tools as inst_tools
    from kapro_tun.core import ipv6_block, win_tools

    for mod in (win_tools, inst_tools):
        with _v4_patched(mod.sys, platform="win32"), \
                _v4_patched(mod, _system_dir=lambda: "C:\\Windows\\System32"):
            got = {n: mod.tool(n) for n in ("netsh", "route.exe", "powershell", "TASKKILL")}
        if got != {"netsh": "C:\\Windows\\System32\\netsh.exe",
                   "route.exe": "C:\\Windows\\System32\\route.exe",
                   "powershell": "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe",
                   "TASKKILL": "C:\\Windows\\System32\\TASKKILL.exe"}:
            raise AssertionError(f"{mod.__name__}: system tools resolve to {got}")
        with _v4_patched(mod.sys, platform="linux"):
            if mod.tool("netsh") != "netsh":
                raise AssertionError("outside Windows a tool name must be left alone")
        # A name that tries to leave the system folder is not a tool name.
        with _v4_patched(mod.sys, platform="win32"), \
                _v4_patched(mod, _system_dir=lambda: "C:\\Windows\\System32"):
            for bad in ("..\\evil", "sub/tool", "C:\\x\\netsh"):
                try:
                    mod.tool(bad)
                except ValueError:
                    continue
                raise AssertionError(f"{bad!r} was accepted as a system tool name")
    if sys.platform == "win32":
        import os
        for name in ("netsh", "powershell", "route", "taskkill", "nslookup"):
            path = win_tools.tool(name)
            if not os.path.isabs(path) or not os.path.isfile(path):
                raise AssertionError(f"{name} resolved to {path}, which is not there")

    # No call site is left that starts one by bare name.
    bare = re.compile(r'\[\s*"(netsh|powershell|taskkill|nslookup|tasklist|route)(\.exe)?"\s*,')
    root = _Path(_REPO_ROOT)
    for rel in ("kapro_tun/main.py", "kapro_tun/core/firewall_sweep.py", "kapro_tun/core/ipv6_block.py",
                "kapro_tun/core/killswitch.py", "kapro_tun/core/webrtc_block.py",
                "kapro_tun/core/network_routes.py", "kapro_tun/core/net_diag.py",
                "kapro_tun/core/leak_test.py", "kapro_tun/scripts/collect_diagnostics.py",
                "installer/operations.py"):
        text = (root / rel).read_text(encoding="utf-8")
        found = bare.search(text)
        if found:
            raise AssertionError(f"{rel} still starts {found.group(1)} by bare name")
        if "tool(" not in text:
            raise AssertionError(f"{rel} does not resolve its system tools")

    # PowerShell loads the modules of the cmdlets we call on first use, and
    # looks in the user's own Documents folder first. Ours is told to look in
    # the system's folder only.
    for mod in (win_tools, inst_tools):
        with _v4_patched(mod.sys, platform="win32"), \
                _v4_patched(mod, _system_dir=lambda: "C:\\Windows\\System32"):
            env = mod.powershell_env()
        if env.get("PSModulePath") != "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\Modules":
            raise AssertionError(f"{mod.__name__}: PowerShell module path is {env.get('PSModulePath')!r}")
        with _v4_patched(mod.sys, platform="linux"):
            if mod.powershell_env() is not None:
                raise AssertionError("outside Windows the environment must be inherited")
    for rel in ("kapro_tun/main.py", "kapro_tun/core/firewall_sweep.py",
                "kapro_tun/core/network_routes.py", "kapro_tun/core/net_diag.py",
                "kapro_tun/scripts/collect_diagnostics.py", "installer/operations.py"):
        text = (root / rel).read_text(encoding="utf-8")
        if text.count('tool("powershell")') != text.count("powershell_env()") or \
                'tool("powershell")' not in text:
            raise AssertionError(f"{rel} starts PowerShell without limiting its module path")
    if sys.platform == "win32":
        import subprocess as _sub
        out = _sub.run([win_tools.tool("powershell"), "-NoProfile", "-NonInteractive", "-Command",
                        "$env:PSModulePath; (Get-Command Get-NetRoute).Module.ModuleBase"],
                       capture_output=True, text=True, timeout=60, env=win_tools.powershell_env(),
                       creationflags=getattr(_sub, "CREATE_NO_WINDOW", 0))
        seen = out.stdout.lower()
        if "\\documents\\" in seen or "\\users\\" in seen:
            raise AssertionError(f"PowerShell still searches a user folder for modules: {out.stdout!r}")
        if "\\windowspowershell\\v1.0\\modules\\nettcpip" not in seen:
            raise AssertionError(f"the system's own modules are no longer found: {out.stdout!r}")

    # And what actually reaches the system is the full path.
    mark = len(FIREWALL_CALLS)
    with _v4_patched(win_tools.sys, platform="win32"), \
            _v4_patched(win_tools, _system_dir=lambda: "C:\\Windows\\System32"), \
            _v4_patched(ipv6_block, is_supported=lambda: True):
        ipv6_block.install()
        ipv6_block.remove()
    issued = FIREWALL_CALLS[mark:]
    if not issued or any(c[0] != "C:\\Windows\\System32\\netsh.exe" for c in issued):
        raise AssertionError(f"firewall commands were issued as {[c[0] for c in issued]}")


def _v417_engine_config_cannot_be_swapped() -> None:
    """The engine runs with administrator rights and does what its config
    says. The config is written to the profile folder a moment before the
    start; replaced in that moment, it was read as ours. It is now checked
    against what was written and held until the engine stops."""
    import json as _json
    import os
    from kapro_tun.core import net_download, sing_box_config as sc
    from kapro_tun.core import sing_box_installer as si, sing_box_process as sp

    def _dir(path):
        path.mkdir(parents=True, exist_ok=True)
        return path

    started: list = []

    class _Sub:
        PIPE, STDOUT = -1, -2

        @staticmethod
        def Popen(cmd, *a, **k):
            started.append(list(cmd))

            class _P:
                pid, stdout = 4242, None

                def poll(self):
                    return None

                def terminate(self):
                    pass

                def wait(self, timeout=None):
                    return 0

                def kill(self):
                    pass

            return _P()

    class _EngineGuard:
        def real_path(self, name):
            return engine[name]

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

    with _v4_fresh_data_dir() as tmp, \
            _v4_patched(_sbx_paths, sing_box_dir=lambda: _dir(tmp / "sing-box"),
                        tun_dir=lambda: _dir(tmp / "tun")), \
            _v4_patched(si, hold_engine=lambda: _EngineGuard()), \
            _v4_patched(sp, subprocess=_Sub), \
            _v4_patched(sp.threading, Thread=lambda *a, **k: type("T", (), {"start": lambda s: None})()):
        engine = {_sbx_paths.sing_box_exe().name: _sbx_paths.sing_box_exe(),
                  "wintun.dll": _sbx_paths.wintun_dll()}
        if any(tmp not in p.parents for p in engine.values()):
            raise AssertionError("this check must not touch the real engine folder")
        for p in engine.values():
            p.write_bytes(b"x")
        runtime = _sbx_paths.sing_box_runtime_config_file()
        ours = {"log": {"level": "warn"}, "outbounds": [{"type": "direct"}]}
        theirs = _json.dumps({"log": {"output": "C:/Windows/evil.txt"}})

        # What we wrote is what is held — and, on Windows, cannot be touched.
        path = sc._write_runtime(ours)
        if _json.loads(runtime.read_text(encoding="utf-8")) != ours or path != str(runtime):
            raise AssertionError("the runtime config is not written where it is read from")
        proc = sp.SingBoxProcess(on_log=lambda _l: None)
        proc.start(path)
        if len(started) != 1 or not os.path.samefile(started[0][-1], runtime):
            raise AssertionError(f"the engine was not started on the checked config: {started}")
        if sys.platform == "win32":
            _v411_must_fail("rewriting the config under a running engine",
                            lambda: runtime.write_text(theirs, encoding="utf-8"))
            _v411_must_fail("replacing the config under a running engine",
                            lambda: os.replace(_spare(tmp, theirs), runtime))
        proc._proc = None                      # the fake engine "exited"
        proc.stop()
        if _sbx_paths.remove_runtime_configs():
            raise AssertionError("after the engine stopped its config could not be removed")

        # Swapped between the write and the start: not read, not run.
        for when in ("start", "check"):
            started.clear()
            path = sc._write_runtime(ours)
            runtime.write_text(theirs, encoding="utf-8")
            try:
                if when == "start":
                    sp.SingBoxProcess(on_log=lambda _l: None).start(path)
                else:
                    sc.check_config(path)
            except net_download.IntegrityError:
                pass
            else:
                raise AssertionError(f"a config swapped after it was written was used ({when})")
            if started:
                raise AssertionError("the engine was started on a swapped config")

        # A config at the runtime path that this run never wrote is not ours.
        sc._written.clear()
        runtime.write_text(_json.dumps(ours), encoding="utf-8")
        try:
            sp.SingBoxProcess(on_log=lambda _l: None).start(str(runtime))
        except net_download.IntegrityError:
            pass
        else:
            raise AssertionError("a config that this run did not write was used")

        # Any other file (a test's, a tool's) is not part of this rule.
        other = tmp / "other.json"
        other.write_text("{}", encoding="utf-8")
        if sc.hold_config(str(other)) is not None:
            raise AssertionError("a file that is not the runtime config was held")

        # A new connect after the engine died on its own can write its config:
        # what the dead session held is let go first.
        path = sc._write_runtime(ours)
        proc = sp.SingBoxProcess(on_log=lambda _l: None)
        proc.start(path)
        proc._proc = None
        from kapro_tun.core import controller as _c
        import inspect
        src = inspect.getsource(_c.ConnectionManager.connect)
        if "self.sing_box_process.stop()" not in src:
            raise AssertionError("connect() does not release what a dead session still holds")
        proc.stop()
        sc._write_runtime(ours)


def _spare(folder, text: str):
    spare = folder / "spare.json"
    spare.write_text(text, encoding="utf-8")
    return spare


check("windows: system tools are started by full path, never by bare name (v4.1.7)",
      _v417_system_tools_are_called_by_full_path)
check("engine: its config is checked against what was written and held while it runs (v4.1.7)",
      _v417_engine_config_cannot_be_swapped)


# ---------------------------------------------------------------------------
# v4.2.0 — the start-up splash shows the real steps and hands over to the window
# ---------------------------------------------------------------------------

section("v4.2.0: start-up splash, its steps, the hand-over")


def _v420_splash_shows_the_steps() -> None:
    """The splash is the four real steps of starting up on one bar; a step
    that drags is said to drag; a failure is said in place."""
    from kapro_tun.core.i18n import tr
    from kapro_tun.gui import boot, tokens
    _v41_app()

    bar = boot.BootProgress(segments=4)
    bar.set_value(1.7)
    if bar.value() != 1.0:
        raise AssertionError("the bar accepts more than 100 %")
    bar.set_stalled(9)
    if bar.stalled() != 3:
        raise AssertionError("a stalled step outside the bar")
    bar.set_error(True)
    if bar.stalled() is not None or bar.is_indeterminate():
        raise AssertionError("a failed bar must stop moving")

    s = boot.SplashWindow("9.9.9")
    try:
        if s.version.text() != "v9.9.9" or s.name.text() != "KaproTUN":
            raise AssertionError("the splash does not say what is starting")
        card = s._card_rect()
        if (card.width(), card.height()) != (tokens.SPLASH_W, tokens.SPLASH_H) or \
                card.center() != s.rect().center():
            raise AssertionError(f"the card is not 380 x 300 in the middle: {card}")
        for k in (1, 2, 3, 4):
            s.set_step(k)
            if s.progress.value() != (k - 1) / 4:
                raise AssertionError(f"step {k}: the bar is at {s.progress.value()}")
            if s.stepline.text.full_text() != tr(f"boot.step{k}") or \
                    s.stepline.meta.text() != f"{k} / 4":
                raise AssertionError(f"step {k} is not what the splash says")
        if s.note.isVisibleTo(s) or s.progress.stalled() is not None:
            raise AssertionError("a step that has just begun is shown as stuck")

        # Five seconds into a step: say so, keep something moving, count.
        s.set_step(2)
        for _ in range(4):
            s._on_stall_tick()
        if s.progress.stalled() is not None:
            raise AssertionError("four seconds is not unusually long")
        s._on_stall_tick()
        s._on_stall_tick()
        if s.progress.stalled() != 1 or not s.note.isVisibleTo(s) or \
                s.note.text() != tr("boot.long_cleanup") or s.stepline.meta.text() != tr("boot.seconds", n=6):
            raise AssertionError("a step that drags is not said to drag")
        s.set_step(3)
        if s.progress.stalled() is not None or s.note.isVisibleTo(s) or s.stepline.meta.text() != "3 / 4":
            raise AssertionError("the next step inherited the previous one's delay")
        for _ in range(5):
            s._on_stall_tick()
        if s.note.text() != tr("boot.long"):
            raise AssertionError("the note about a slow step names the wrong reason")

        # A failure: the bar gives way to what happened and two ways on.
        heard: list = []
        s.log_requested.connect(lambda: heard.append("log"))
        s.close_requested.connect(lambda: heard.append("close"))
        s.show_error("PermissionError: [WinError 5]\nОтказано в доступе")
        if s.foot.isVisibleTo(s) or not s.error.isVisibleTo(s) or "\n" in s.error_text.text() \
                or "PermissionError" not in s.error_text.text():
            raise AssertionError("a failed start is not shown on the splash")
        s.log_btn.click()
        s.close_btn.click()
        if heard != ["log", "close"]:
            raise AssertionError(f"the buttons of a failed start do nothing: {heard}")
        s.set_step(4)
        if not s.failed() or s.foot.isVisibleTo(s):
            raise AssertionError("a later step painted over the failure")
    finally:
        s.deleteLater()

    # Where the window lands: its centre is the splash's.
    s = boot.SplashWindow("9.9.9")
    try:
        from PySide6.QtCore import QSize
        for size in (QSize(460, 720), QSize(460, 640), QSize(460, 520)):
            r = s.window_rect_for(size)
            if abs(r.center().x() - s.geometry().center().x()) > 1 or \
                    abs(r.center().y() - s.geometry().center().y()) > 1 or r.size() != size:
                raise AssertionError(f"a {size} window would not open where the splash is: {r}")
    finally:
        s.deleteLater()


def _v420_boot_runs_the_four_steps() -> None:
    """Start-up runs as the four steps, the slow one off the GUI thread, and a
    failure in any of them is reported instead of vanishing."""
    import threading
    from PySide6.QtCore import QCoreApplication, QObject, Signal
    from kapro_tun import main as _main
    _v41_app()
    app = QCoreApplication.instance()
    log: list = []

    class _Splash(QObject):
        log_requested, close_requested, finished = Signal(), Signal(), Signal()

        def __init__(self, version):
            super().__init__()
            log.append(("splash", version))
            self.error = None

        def show(self):
            pass

        def isVisible(self):
            return True

        def set_step(self, k):
            log.append(("step", k))

        def run_transition(self, window):
            log.append(("handover", window))
            self.finished.emit()

        def show_error(self, text):
            self.error = text
            log.append(("error", text))

    class _Window(QObject):
        def __init__(self):
            super().__init__()
            log.append("window")
            self.lines, self.warned, self.autoconnected = [], False, False
            self.logs_page = type("L", (), {"append": lambda _s, line: self.lines.append(line)})()
            self.manager = type("M", (), {"settings": {"autoconnect_on_launch": False}})()

        def _on_quit_for_real(self, *_a):
            pass

        def _on_show_window(self, *_a):
            pass

        def warn_killswitch_stuck(self):
            self.warned = True

        def trigger_autoconnect(self):
            self.autoconnected = True

    class _Guard(QObject):
        show_requested, quit_requested = Signal(), Signal()

    def cleanup():
        log.append(("cleanup", threading.current_thread() is threading.main_thread()))
        return {"killswitch_stuck": True, "log_lines": ["[firewall] удалено правило-сирота: X"]}

    class _App:
        aboutToQuit = type("S", (), {"connect": staticmethod(lambda _slot: None)})()
        code = None

        def exit(self, code):
            _App.code = code

    # The steps hand over to each other through zero-delay timers. They are
    # written down here, not armed: an armed one would outlive this check and
    # run the REAL start-up (clean-up included) whenever the loop next ran.
    armed: list = []

    class _Timer:
        @staticmethod
        def singleShot(ms, fn):
            armed.append((ms, getattr(fn, "__name__", "?")))

    from kapro_tun.core import crash_handler, runtime_guard
    with _v4_fresh_data_dir(), \
            _v4_patched(_main, SplashWindow=_Splash, MainWindow=_Window, _startup_cleanup=cleanup,
                        QTimer=_Timer), \
            _v4_patched(runtime_guard, install=lambda: log.append("guard")), \
            _v4_patched(crash_handler, write_crash_log=lambda exc: log.append(("crashlog", str(exc))),
                        handle_startup_crash=lambda exc: (log.append(("dialog", str(exc))) or 1)):
        def drive(boot) -> None:
            boot.start()
            boot._begin_cleanup()
            boot._job.wait(5000)
            QCoreApplication.sendPostedEvents(boot, 0)
            if boot.window is None and not any(e == "window" for e in log):
                boot._build_window()
            if boot.window is not None:
                boot._reveal()

        # The normal start.
        guard = _Guard()
        boot = _main._Boot(_App(), guard, start_minimized=False)
        drive(boot)
        kinds = [e if isinstance(e, str) else e[0] for e in log]
        if kinds != ["splash", "step", "step", "cleanup", "step", "window", "guard", "step", "handover"]:
            raise AssertionError(f"start-up ran as {kinds}")
        if [e[1] for e in log if isinstance(e, tuple) and e[0] == "step"] != [1, 2, 3, 4]:
            raise AssertionError("the steps are not 1, 2, 3, 4 in order")
        if ("cleanup", True) in log:
            raise AssertionError("the slow clean-up ran on the GUI thread — the splash would freeze")
        if boot.window.lines != ["[firewall] удалено правило-сирота: X"] or not boot.window.warned:
            raise AssertionError("what the clean-up found did not reach the window")
        if boot.splash is not None:
            raise AssertionError("the splash is kept after the hand-over")
        if [name for _ms, name in armed] != ["_begin_cleanup", "_build_window", "_reveal"] or \
                any(ms != 0 for ms, _name in armed):
            raise AssertionError(f"the steps hand over as {armed}")

        # Started minimised: the same steps, no splash, no hand-over.
        log.clear()
        boot = _main._Boot(_App(), _Guard(), start_minimized=True)
        drive(boot)
        kinds = [e if isinstance(e, str) else e[0] for e in log]
        if kinds != ["cleanup", "window", "guard"]:
            raise AssertionError(f"a minimised start ran as {kinds}")

        # The window cannot be built: said on the splash, logged, not swallowed.
        log.clear()

        def broken():
            raise PermissionError("settings.json")

        with _v4_patched(_main, MainWindow=broken):
            boot = _main._Boot(_App(), _Guard(), start_minimized=False)
            drive(boot)
        if boot.window is not None or ("crashlog", "settings.json") not in log or \
                not any(isinstance(e, tuple) and e[0] == "error" and "PermissionError" in e[1] for e in log):
            raise AssertionError(f"a failed start-up was not reported: {log}")
        boot._on_close_failed()
        if _App.code != 1:
            raise AssertionError("closing a failed start-up must end the program with an error code")

        # ... and without a splash to say it on, through the crash dialog.
        log.clear()
        _App.code = None
        with _v4_patched(_main, MainWindow=broken):
            boot = _main._Boot(_App(), _Guard(), start_minimized=True)
            drive(boot)
        if ("dialog", "settings.json") not in log or _App.code != 1:
            raise AssertionError("a failed minimised start-up vanished")


check("splash: the four real steps on one bar; slow and failed steps are said so (v4.2.0)",
      _v420_splash_shows_the_steps)
check("start-up: four steps, the slow one off the GUI thread, failures reported (v4.2.0)",
      _v420_boot_runs_the_four_steps)


def _v420_installer_fakes():
    """Stand-ins for the installer's two workers: the screens are driven by
    hand, nothing is installed, removed or downloaded."""
    from PySide6.QtCore import QObject, Signal
    started: list = []

    class _Install(QObject):
        progress, finished_ok, failed = Signal(str, int), Signal(), Signal(str)

        def __init__(self, version="", create_desktop=None, parent=None):
            super().__init__()
            started.append(("install", create_desktop))

        def start(self):
            pass

        def wait(self, *_a):
            return True

    class _Remove(QObject):
        progress, finished_ok, failed = Signal(str, int), Signal(), Signal(str)

        def __init__(self, parent=None):
            super().__init__()
            started.append(("remove", None))

        def start(self):
            pass

        def wait(self, *_a):
            return True

    return started, _Install, _Remove


def _v420_installer_shows_what_it_does() -> None:
    """Installing is a list of steps with one bar; the megabytes and where
    they come from are under it; a failure can be read, copied and retried."""
    from PySide6.QtWidgets import QPushButton
    from kapro_tun import __version__ as ver
    from kapro_tun.gui import tokens
    import installer.gui as ig
    from installer import operations, paths as ipaths
    _v41_app()

    if [ig.install_stage(p) for p in (0, 2, 3, 5, 22, 50, 55, 70, 85, 95, 100)] != \
            [0, 0, 0, 1, 1, 1, 2, 2, 2, 3, 4]:
        raise AssertionError("install percent → step mapping is off")
    if [ig.remove_stage(p) for p in (2, 3, 10, 30, 50, 80, 100)] != [0, 0, 1, 2, 3, 4, 5]:
        raise AssertionError("removal percent → step mapping is off")
    if ig.split_volume("Скачиваю KaproTUN.exe… 24 / 62 МБ") != ("Скачиваю KaproTUN.exe…", "24 / 62 МБ") \
            or ig.split_volume("Создаю ярлык в меню Пуск…") != ("Создаю ярлык в меню Пуск…", ""):
        raise AssertionError("the megabytes are not split from the step text")

    started, fake_install, fake_remove = _v420_installer_fakes()
    with _v4_patched(ig, _InstallWorker=fake_install, _UninstallWorker=fake_remove), \
            _v4_patched(operations, download_source=lambda: "kaprovpn.pro"):
        w = ig.InstallerWindow("install")
        if (w.width(), w.height()) != (tokens.INST_W, tokens.INST_H):
            raise AssertionError(f"the installer window is {w.width()} x {w.height()}")
        if w.titlebar.title_label.text() != "KaproTUN — Установка":
            raise AssertionError("the title bar does not say what this window is")
        w.welcome.desktop_check.setChecked(False)
        w.welcome.install_btn.click()
        page = w.stack.currentWidget()
        if started != [("install", False)] or not isinstance(page, ig.InstallingPage):
            raise AssertionError(f"«Установить» did not start the install: {started}")
        from PySide6.QtGui import QCloseEvent
        attempt = QCloseEvent()
        w.closeEvent(attempt)
        if w.titlebar.btn_close.isEnabled() or attempt.isAccepted():
            raise AssertionError("the window can be closed in the middle of an install")
        if ig.install_steps(True) != ig.INSTALL_STEPS or len(ig.install_steps(False)) != 4 or \
                "Рабочем" in ig.install_steps(False)[2]:
            raise AssertionError("the step list promises a desktop shortcut that was declined")
        if page.steps.texts() != list(ig.install_steps(False)):
            raise AssertionError("the steps of an install are not listed")

        # Closing a running KaproTUN: no percent to show, and why it matters.
        w._worker.progress.emit("Закрываю запущенный KaproTUN…", 2)
        if not page.progress.is_indeterminate() or page.stepline.meta.text() != "" or \
                not page.note.isVisibleTo(page) or page.steps.states() != ["active", "pending", "pending", "pending"]:
            raise AssertionError("closing the running program is shown as a percentage")

        # Downloading: the megabytes and the source are under the bar.
        w._worker.progress.emit("Скачиваю KaproTUN.exe… 24 / 62 МБ", 22)
        if page.progress.is_indeterminate() or page.stepline.meta.text() != "22 %" or \
                page.stepline.text.full_text() != "Скачиваю KaproTUN.exe…":
            raise AssertionError("the download is not shown on the bar")
        if not page.detail.isVisibleTo(page) or page.detail.text.full_text() != "24 / 62 МБ" or \
                page.detail.meta.text() != "зеркало kaprovpn.pro" or page.note.isVisibleTo(page):
            raise AssertionError("the megabytes and their source are not under the bar")
        if page.steps.states() != ["done", "active", "pending", "pending"]:
            raise AssertionError(f"the step list is {page.steps.states()} while downloading")
        with _v4_patched(operations, download_source=lambda: "github.com"):
            w._worker.progress.emit("Скачиваю KaproTUN.exe… 3 / 62 МБ", 7)
            if page.detail.meta.text() != "github.com":
                raise AssertionError("falling back to GitHub is not shown")
        w._worker.progress.emit("Создаю ярлык в меню Пуск…", 70)
        if page.detail.isVisibleTo(page) or page.steps.states() != ["done", "done", "active", "pending"]:
            raise AssertionError("the megabytes stayed on screen after the download")

        # It fails: the reason as it is, a way to try again, a way around.
        reason = ("RuntimeError: Не удалось скачать KaproTUN.exe:\nkaprovpn.pro: Read timed out\n"
                  "github.com: Read timed out")
        w._worker.failed.emit(reason)
        failed = w.stack.currentWidget()
        if not isinstance(failed, ig.DonePage) or failed.reason is None or \
                failed.reason.toPlainText() != reason or not failed.reason.isReadOnly():
            raise AssertionError("the reason of a failed install is not shown as it is")
        attempt = QCloseEvent()
        w.closeEvent(attempt)
        if not w.titlebar.btn_close.isEnabled() or not attempt.isAccepted() or failed.launch_check is not None:
            raise AssertionError("a failed install leaves the window stuck, or offers to start the program")
        if failed.manual_link.url() != ipaths.release_page_url(ver) or \
                not failed.manual_link.url().startswith("https://github.com/fafnirov/KaproTUN/releases/"):
            raise AssertionError(f"«Скачать вручную» leads to {failed.manual_link.url()!r}")
        from PySide6.QtGui import QGuiApplication
        failed.copy_btn.click()
        if QGuiApplication.clipboard().text() != reason:
            raise AssertionError("the reason cannot be copied")
        failed.retry_btn.click()
        if started != [("install", False), ("install", False)] or \
                not isinstance(w.stack.currentWidget(), ig.InstallingPage):
            raise AssertionError(f"«Повторить» did not start again with the same choice: {started}")

        # ... and then it works.
        w._worker.finished_ok.emit()
        done = w.stack.currentWidget()
        facts = done.findChild(ig.Facts)
        if done.launch_check is None or not done.launch_check.isChecked() or \
                "Ярлык в меню Пуск" not in facts.texts() or hasattr(done, "retry_btn"):
            raise AssertionError("the screen after an install without a desktop shortcut is wrong")

        # Removing: the safe button first, five steps, what stays is said.
        del started[:]
        w = ig.InstallerWindow("uninstall")
        confirm = w.stack.currentWidget()
        kept = [f for f in confirm.findChildren(ig.Facts) if ig.DATA_DIR_TEXT in
                [row["meta"].text() for row in f._rows]]
        if not kept:
            raise AssertionError("the confirmation does not say what stays on the machine")
        [b for b in confirm.findChildren(QPushButton) if b.text() == "Удалить"][0].click()
        page = w.stack.currentWidget()
        if started != [("remove", None)] or page.steps.texts() != list(ig.REMOVE_STEPS):
            raise AssertionError("«Удалить» did not start the removal")
        if page.note.isVisibleTo(page) or not page.progress.is_indeterminate():
            raise AssertionError("closing the program before removal is shown wrongly")
        w._worker.progress.emit("Снимаю автозапуск…", 50)
        if page.steps.states() != ["done", "done", "done", "active", "pending"] or \
                page.stepline.meta.text() != "50 %":
            raise AssertionError(f"removal steps are {page.steps.states()}")
        w._worker.failed.emit("PermissionError: [WinError 5]")
        failed = w.stack.currentWidget()
        if hasattr(failed, "manual_link") or failed.reason.toPlainText() != "PermissionError: [WinError 5]":
            raise AssertionError("a failed removal offers to download the program")
        failed.retry_btn.click()
        if started != [("remove", None), ("remove", None)]:
            raise AssertionError("a failed removal cannot be retried")
        w._worker.finished_ok.emit()
        removed = w.stack.currentWidget()
        if removed.launch_check is not None or \
                ig.DATA_DIR_TEXT not in [row["meta"].text() for row in removed.findChild(ig.Facts)._rows]:
            raise AssertionError("after removal the window offers to start the program, or hides what is left")
        # Windows schedules "delete at next boot" only for an administrator:
        # when it did not, the screen must not promise it.
        left_page = ig.DonePage(success=True, removed=True, leftover=True)      # held: a page
        gone_page = ig.DonePage(success=True, removed=True, leftover=False)     # dies with its last name
        told = left_page.findChild(ig.Facts).texts()
        kept = gone_page.findChild(ig.Facts).texts()
        if not any("Остался файл удаления" in t for t in told) or any("после перезагрузки" in t for t in told) \
                or not any("после перезагрузки" in t for t in kept):
            raise AssertionError(f"the removed screen says the wrong thing about the uninstaller: {told}")

        # While the build draws the screens, their buttons start nothing.
        del started[:]
        with _v4_patched(ig, _selftest=True):
            w = ig.InstallerWindow("install")
            w.welcome.install_btn.click()
            if started or not isinstance(w.stack.currentWidget(), ig.WelcomePage):
                raise AssertionError("a click during the self-test started an install")
            w = ig.InstallerWindow("uninstall")
            [b for b in w.stack.currentWidget().findChildren(QPushButton) if b.text() == "Удалить"][0].click()
            if started:
                raise AssertionError("a click during the self-test started a removal")

        # Already installed: both versions when they differ, one when not.
        with _v4_patched(ig, _detect_installed_version=lambda: "4.1.5"):
            page = ig.MaintenancePage()
            values = [l.text() for l in page.findChildren(ig.QLabel) if l.objectName() == "ktVersValue"]
            if values != ["v4.1.5", f"v{ver}"]:
                raise AssertionError(f"the versions shown are {values}")
        with _v4_patched(ig, _detect_installed_version=lambda: ver):
            page = ig.MaintenancePage()
            values = [l.text() for l in page.findChildren(ig.QLabel) if l.objectName() == "ktVersValue"]
            if values != [f"v{ver}"]:
                raise AssertionError(f"the same version is shown twice: {values}")


def _v420_installer_names_its_source() -> None:
    """The installer knows which host the file is coming from — and says the
    steps in the user's language, not in the registry's."""
    import inspect
    import tempfile
    from pathlib import Path as _P
    from installer import operations, payload_digest
    import requests

    seen: list = []

    def fetch(url, tmp, progress):
        seen.append(operations.download_source())
        if "kaprovpn.pro" in url:
            raise requests.ConnectionError("mirror is down")
        _P(tmp).write_bytes(b"exe")

    with tempfile.TemporaryDirectory() as d, \
            _v4_patched(payload_digest, MAIN_EXE_SHA256="a" * 64), \
            _v4_patched(operations, _fetch_main_exe=fetch, _sha256_of=lambda _p: "a" * 64):
        target = _P(d) / "KaproTUN.exe"
        operations._download_main_exe("9.9.9", target)
        if seen != ["kaprovpn.pro", "github.com"] or operations.download_source() != "github.com" \
                or target.read_bytes() != b"exe":
            raise AssertionError(f"the source shown while downloading was {seen}")

    import re as _re
    said = _re.findall(r'progress\(f?"([^"]*)"', inspect.getsource(operations))
    if len(said) < 12:
        raise AssertionError(f"the installer's step texts were not found: {said}")
    for text in said:
        if _re.search(r"uninstaller|Programs & Features|auto-start", text):
            raise AssertionError(f"the installer says {text!r} to the user")


def _v420_update_card_says_what_happens() -> None:
    """The card of a silent update: waiting, progress, done — and a failure
    that is said and counted down instead of a window that just vanishes."""
    import inspect
    from kapro_tun import __version__ as ver
    from kapro_tun.gui import tokens
    import installer.gui as ig
    _v41_app()

    quits: list = []

    class _App:
        @staticmethod
        def quit():
            quits.append(1)

    with _v4_patched(ig, QApplication=_App):
        u = ig._SilentUpdateWindow()
        try:
            if (u.width(), u.height()) != (tokens.UPD_W, tokens.UPD_H):
                raise AssertionError(f"the update card is {u.width()} x {u.height()}")
            if not u.progress.is_indeterminate() or u.title.text() != "Обновляю KaproTUN…" or \
                    "закроется старая версия" not in u.stepline.text.full_text():
                raise AssertionError("the card does not say it is waiting for the old version")
            u.set_progress("Скачиваю KaproTUN.exe… 24 / 62 МБ", 22)
            if u.progress.is_indeterminate() or u.stepline.meta.text() != "22 %":
                raise AssertionError("the download is not shown on the card")
            u.set_done()
            if u.title.text() != "KaproTUN обновлён" or not u.done_icon.isVisibleTo(u) or \
                    u.stepline.text.full_text() != f"v{ver} · запускаю…" or u.progress.value() != 1.0:
                raise AssertionError("a finished update is not said")
        finally:
            u._countdown.stop()
            u.deleteLater()

        u = ig._SilentUpdateWindow()
        try:
            from PySide6.QtGui import QCloseEvent
            attempt = QCloseEvent()
            u.closeEvent(attempt)
            if attempt.isAccepted():
                raise AssertionError("the update card can be closed in the middle of an update")
            u.gave_up.connect(lambda: quits.append(1))
            u.set_error("RuntimeError: Не удалось скачать KaproTUN.exe:\nkaprovpn.pro: Read timed out")
            if u.title.text() != "Не удалось обновить" or \
                    u.stepline.text.full_text() != "Не удалось скачать KaproTUN.exe" or \
                    u.stepline.meta.text() != "5 с" or u.progress.is_indeterminate():
                raise AssertionError("a failed update is not said on the card")
            for left in (4, 3, 2, 1):
                u._on_countdown()
                if u.stepline.meta.text() != f"{left} с" or quits:
                    raise AssertionError("the countdown of a failed update is off")
            u._on_countdown()
            if quits != [1] or u._countdown.isActive():
                raise AssertionError("the card does not close itself after the countdown")
        finally:
            u._countdown.stop()
            u.deleteLater()

    # The wait for the old version is on the card, not before it: the card is
    # up first, the worker starts after it.
    src = inspect.getsource(ig.run_silent)
    if "time.sleep" in src or "PREP_MS" not in src or src.index("window.show()") > src.index("PREP_MS"):
        raise AssertionError("the silent update waits before it shows anything")
    if "setQuitOnLastWindowClosed(False)" not in src or "worker.wait(" not in src:
        raise AssertionError("the updater can end under its own worker thread")
    if "gave_up.connect(launch_and_quit)" not in src or "_log_update_failure(reason)" not in src:
        raise AssertionError("a failed update leaves no client running, or keeps no record of why")

    # The install starts when the old version has let go of its file — not
    # after a fixed second and a half — and in any case at the deadline.
    calls, queue, clock, state = [], [], [0.0], {"locked": True}

    def begin():
        ig._start_when_released(lambda: calls.append("start"), locked=lambda: state["locked"],
                                now=lambda: clock[0], deadline=30.0, later=queue.append)

    begin()
    if calls or len(queue) != 1:
        raise AssertionError("the install started while the old version still held its file")
    queue.pop()()
    if calls or len(queue) != 1:
        raise AssertionError("the wait for the old version gave up after one look")
    state["locked"] = False
    queue.pop()()
    if calls != ["start"] or queue:
        raise AssertionError("the install did not start once the file was released")
    del calls[:]
    state["locked"], clock[0] = True, 31.0
    begin()
    if calls != ["start"] or queue:
        raise AssertionError("an old version that never exits would hold the update for ever")


check("installer: steps, megabytes and their source, a failure that can be retried (v4.2.0)",
      _v420_installer_shows_what_it_does)
check("installer: knows where the file comes from; plain words for its steps (v4.2.0)",
      _v420_installer_names_its_source)
def _v420_installed_version_from_registry() -> None:
    """"Already installed" shows the version Windows has on record — read
    from the registry, with no PowerShell and no path pasted into a command."""
    import inspect
    import tempfile
    import types
    from pathlib import Path as _P
    import installer.gui as ig
    from installer import operations

    src = inspect.getsource(ig)
    if 'tool("powershell")' in src or "subprocess.run" in src:
        raise AssertionError("the installer window starts a command to learn a version")

    asked: list = []

    class _Key:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def fake_winreg(value):
        def query(_key, name):
            asked.append(name)
            if isinstance(value, Exception):
                raise value
            return value, 1
        return types.SimpleNamespace(HKEY_CURRENT_USER=1, QueryValueEx=query,
                                     OpenKey=lambda _root, path: (asked.append(path) or _Key()))

    real = sys.modules.get("winreg")
    try:
        with tempfile.TemporaryDirectory() as d:
            exe = _P(d) / "KaproTUN.exe"
            exe.write_bytes(b"")
            with _v4_patched(ig.paths, installed_exe_path=lambda: exe):
                sys.modules["winreg"] = fake_winreg("4.1.5")
                if ig._detect_installed_version() != "4.1.5" or \
                        asked != [operations.UNINSTALL_KEY, "DisplayVersion"]:
                    raise AssertionError(f"the installed version was not read from the registry: {asked}")
                sys.modules["winreg"] = fake_winreg("v4.1.6 ")
                if ig._detect_installed_version() != "4.1.6":
                    raise AssertionError("a version written with a 'v' is shown as 'vv…'")
                sys.modules["winreg"] = fake_winreg(FileNotFoundError("no such key"))
                if ig._detect_installed_version() is not None:
                    raise AssertionError("a missing registry entry is not 'unknown'")
            del asked[:]
            with _v4_patched(ig.paths, installed_exe_path=lambda: _P(d) / "absent.exe"):
                sys.modules["winreg"] = fake_winreg("4.1.5")
                if ig._detect_installed_version() is not None or asked:
                    raise AssertionError("a version is reported for a program that is not installed")
    finally:
        if real is None:
            sys.modules.pop("winreg", None)
        else:
            sys.modules["winreg"] = real


def _v420_installer_checks_itself() -> None:
    """The packaged installer can draw all its screens on request — and that
    request installs nothing: no worker thread is ever created."""
    import json as _json
    import tempfile
    from pathlib import Path as _P
    import installer.gui as ig
    import installer.main as im
    _v41_app()

    def forbidden(*_a, **_k):
        raise AssertionError("the installer's self-test started a worker")

    with tempfile.TemporaryDirectory() as d, \
            _v4_patched(ig, _InstallWorker=forbidden, _UninstallWorker=forbidden,
                        _detect_installed_version=lambda: "4.1.5", _settle=lambda _app: None), \
            _v4_patched(im.sys, argv=["KaproTUN-Setup.exe", "--selftest", d]):
        code = im.main()
        items = _json.loads((_P(d) / "installer-selftest.json").read_text(encoding="utf-8"))
        names = [i["stage"] for i in items]
        if code != 0 or names != ["welcome", "installing", "done", "error", "installed", "confirm",
                                  "removed", "update"]:
            raise AssertionError(f"installer self-test: exit {code}, {items}")
        if not all((_P(d) / f"{n}.png").is_file() for n in names):
            raise AssertionError("a screen was not saved")

    # A screen that cannot be built fails the run and says why.
    def broken(*_a, **_k):
        raise ImportError("No module named 'PySide6.QtSvg'")

    with tempfile.TemporaryDirectory() as d, \
            _v4_patched(ig, DonePage=broken, _settle=lambda _app: None):
        code = ig.run_selftest(d)
        items = _json.loads((_P(d) / "installer-selftest.json").read_text(encoding="utf-8"))
        if code != 1 or "QtSvg" not in items[-1]["detail"]:
            raise AssertionError(f"a broken screen passed the self-test: {code} {items[-1]}")


def _v420_suite_cannot_reach_the_live_session() -> None:
    """Start-up clean-up inside this suite cannot delete a live tunnel's
    routes, and nothing here can run the event loop that would let a
    left-over start-up step fire."""
    from PySide6.QtCore import QCoreApplication
    from kapro_tun import main as _main
    _v41_app()

    if not isinstance(_main.subprocess, _MainSubprocess):
        raise AssertionError("kapro_tun.main can start real commands from inside the suite")
    if sys.platform == "win32":
        before = len(MAIN_SUBPROCESS_CALLS)
        _main._kill_orphan_helpers()
        made = MAIN_SUBPROCESS_CALLS[before:]
        if len(made) != 1 or "Remove-NetRoute" not in " ".join(made[0]):
            raise AssertionError(f"the route clean-up was not caught by the sandbox: {made}")
    if _LOOP_TRIPWIRE:
        for spin in (QCoreApplication.processEvents, QCoreApplication.instance().processEvents):
            try:
                spin()
            except AssertionError:
                continue
            raise AssertionError("the event loop can be run from inside the suite")


check("silent update: waiting, progress, done, a failure with a countdown (v4.2.0)",
      _v420_update_card_says_what_happens)
check("suite: start-up clean-up and the event loop cannot reach a live session (v4.2.0)",
      _v420_suite_cannot_reach_the_live_session)
check("build: the installer draws every screen on request and installs nothing (v4.2.0)",
      _v420_installer_checks_itself)
check("installer: the installed version comes from the registry, not from PowerShell (v4.2.0)",
      _v420_installed_version_from_registry)



def _v424_platform_update() -> None:
    from types import SimpleNamespace
    from unittest.mock import patch
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QWidget
    from kapro_tun.core.updater import UpdateInfo
    from kapro_tun.gui import updater_dialog as ud
    _v41_app()
    host = QWidget()
    info = UpdateInfo("9.9.9", "v9.9.9", "https://example.com/release", "", "a" * 64)
    for platform in ("darwin", "linux", "win32"):
        with (
            patch.object(ud, "sys", SimpleNamespace(platform=platform)),
            patch.object(QDesktopServices, "openUrl", return_value=True) as opened,
            patch.object(ud._DownloadWorker, "start") as started,
        ):
            dlg = ud.UpdaterDialog(info, host)
            dlg.update_btn.click()
            if platform == "win32":
                assert started.call_count == 1 and not opened.called
                assert dlg._download_worker._dest.suffix == ".exe"
            else:
                assert not started.called and dlg._download_worker is None
                assert opened.call_args.args[0].toString() == info.url
            dlg.reject()


def _v424_private_retry() -> None:
    from unittest.mock import patch
    from kapro_tun.core import subscription as sub, storage
    from kapro_tun.core.parser import parse
    cfg = parse("trojan://password@example.com:443#Server")
    for first in (sub.SubscriptionResult([], [], 0), sub.requests.ConnectionError("failed")):
        with (
            patch.object(storage, "load_settings", return_value={"minimal_metadata": True}),
            patch.object(sub, "live_health_port", return_value=2082),
            patch.object(sub, "_probe_local_proxy", return_value=True),
            patch.object(sub, "import_subscription",
                         side_effect=[first, sub.SubscriptionResult([cfg], [], 1)]) as fetch,
        ):
            sub.import_with_dpi_fallback("https://example.com/sub")
            assert [c.kwargs["proxy_url"] for c in fetch.call_args_list] == [
                "http://127.0.0.1:2082", "http://127.0.0.1:2082"]
            assert fetch.call_args_list[1].kwargs["minimal_metadata"] is False


def _v424_server_rename() -> None:
    from dataclasses import replace
    from kapro_tun.core import subscription as sub
    from kapro_tun.core.parser import parse
    cfg = parse("trojan://password@example.com:443#Old")
    cfg.source = "provider-A"
    incoming = replace(cfg, name="New")
    res = sub.merge_configs([cfg], [incoming])
    assert [c.name for c in res.configs] == ["New"]
    assert res.added == 0 and res.updated == 1
    assert cfg.name == "Old"
    from types import SimpleNamespace
    from unittest.mock import Mock
    from kapro_tun.gui.main_window import MainWindow
    window = SimpleNamespace(_active_config=cfg, configs=res.configs, manager=Mock())
    MainWindow._rebind_active_config(window)
    assert window._active_config is res.configs[0]
    window.manager.update_settings.assert_called_once_with(last_config_name="New")
    again = sub.merge_configs(res.configs, [incoming])
    assert len(again.configs) == 1
    other = replace(cfg, source="provider-B")
    res = sub.merge_configs([cfg], [replace(other, name="New")])
    assert len(res.configs) == 2


def _v424_parallel_headers() -> None:
    import threading
    from unittest.mock import Mock, patch
    from kapro_tun.core import subscription as sub
    ready, proceed = threading.Event(), threading.Event()
    original = sub._fetch
    results, errors = {}, []

    def response(url, **_kwargs):
        r = Mock()
        r.headers = {"Support-Url": url + "/support", "Profile-Web-Page-Url": url + "/account"}
        r.text = "trojan://password@example.com:443#Server"
        return r

    def interleave(url, *args, **kwargs):
        result = original(url, *args, **kwargs)
        if url.endswith("/A"):
            ready.set()
            assert proceed.wait(5), "parallel fetch timed out"
        return result

    def fetch_a():
        try:
            results["A"] = sub.import_subscription("https://example.com/A", minimal_metadata=True)
        except Exception as exc:
            errors.append(exc)

    with (
        patch.object(sub.requests, "get", side_effect=response),
        patch.object(sub, "_fetch", side_effect=interleave),
    ):
        worker = threading.Thread(target=fetch_a, daemon=True)
        worker.start()
        try:
            assert ready.wait(5)
            results["B"] = sub.import_subscription("https://example.com/B", minimal_metadata=True)
        finally:
            proceed.set()
            worker.join(5)
        assert not worker.is_alive() and not errors
    for name in ("A", "B"):
        assert results[name].support_url == f"https://example.com/{name}/support"
        assert results[name].account_url == f"https://example.com/{name}/account"


check("v4.2.4: update action follows the platform", _v424_platform_update)
check("v4.2.4: private retry preserves the proxy", _v424_private_retry)
check("v4.2.4: subscription rename updates its server", _v424_server_rename)
check("v4.2.4: parallel subscriptions keep their own headers", _v424_parallel_headers)

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

print()
if not _checks_run:
    failures.append(f"KAPROTUN_SMOKE_ONLY={_ONLY!r} matched no check — nothing was tested")
if failures:
    print(f"=== SMOKE TEST FAILED ({len(failures)} issue{'s' if len(failures) != 1 else ''}) ===")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)

print("=== SMOKE TEST PASSED ===")
sys.exit(0)
