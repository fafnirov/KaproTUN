"""Set/clear the system-wide HTTP proxy, cross-platform.

Per-OS strategy:

  Windows
    Tweak HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings
    + call WinINet's InternetSetOption to make IE/Edge/Office re-read it.

  macOS
    Shell out to `networksetup -setwebproxy / -setsecurewebproxy / -setproxybypassdomains`
    for every "active" network service (Wi-Fi, Ethernet, etc.). Most apps
    that honor system proxies pick this up immediately.

  Linux (GNOME)
    Use `gsettings` to flip /system/proxy/{mode,http,https} keys. KDE,
    XFCE etc. have their own settings stores; we cover GNOME because it's
    by far the majority desktop. For other DEs the user gets a clean
    no-op and a hint to use a per-app proxy, which xray on 127.0.0.1
    supports out of the box.

Each `get_state()` snapshot is opaque to callers — they pass it back to
`restore()` unchanged.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from typing import Any

_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
_INTERNET_OPTION_SETTINGS_CHANGED = 39
_INTERNET_OPTION_REFRESH = 37


def is_supported() -> bool:
    """True on all desktop OSes — we have at least a best-effort path
    for each. Callers should still expect set_proxy() to be a no-op
    on Linux outside GNOME.
    """
    return sys.platform in ("win32", "darwin", "linux")


def get_state() -> dict:
    """Snapshot current proxy settings so we can restore them later."""
    if sys.platform == "win32":
        return _win_get_state()
    if sys.platform == "darwin":
        return _mac_get_state()
    if sys.platform == "linux":
        return _linux_get_state()
    return {}


def set_proxy(host: str, port: int, override: str = "<local>",
              services: "list[str] | None" = None) -> None:
    """Turn on system proxy pointing at host:port.

    `services` (macOS): change only these network services — the ones a
    snapshot could be taken of, so that every change can be undone."""
    if sys.platform == "win32":
        _win_set_proxy(host, port, override)
    elif sys.platform == "darwin":
        _mac_set_proxy(host, port, override, services)
    elif sys.platform == "linux":
        _linux_set_proxy(host, port, override)


def disable_proxy() -> None:
    """Turn off system proxy (preserve last-used host:port where possible)."""
    if sys.platform == "win32":
        _win_disable_proxy()
    elif sys.platform == "darwin":
        _mac_disable_proxy()
    elif sys.platform == "linux":
        _linux_disable_proxy()


def restore(state: dict) -> None:
    """Reapply a snapshot taken with get_state()."""
    if not state:
        return
    if sys.platform == "win32":
        _win_restore(state)
    elif sys.platform == "darwin":
        _mac_restore(state)
    elif sys.platform == "linux":
        _linux_restore(state)


# ============================================================================
# Windows — registry + WinINet
# ============================================================================

def _winreg():
    import winreg
    return winreg


def _win_read(key, name, default):
    winreg = _winreg()
    try:
        return winreg.QueryValueEx(key, name)[0]
    except FileNotFoundError:
        return default


def _win_notify() -> None:
    """Tell apps (WinINet-based: IE/Edge/Office) to re-read the proxy."""
    import ctypes
    wininet = ctypes.windll.wininet
    wininet.InternetSetOptionW(0, _INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
    wininet.InternetSetOptionW(0, _INTERNET_OPTION_REFRESH, 0, 0)


def _win_get_state() -> dict:
    winreg = _winreg()
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY_PATH) as key:
        enable = _win_read(key, "ProxyEnable", 0)
        server = _win_read(key, "ProxyServer", "")
        override = _win_read(key, "ProxyOverride", "")
    return {"_os": "win", "enable": int(enable), "server": str(server), "override": str(override)}


def _win_set_proxy(host: str, port: int, override: str) -> None:
    winreg = _winreg()
    server = f"{host}:{port}"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, server)
        winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, override)
    _win_notify()


def _win_disable_proxy() -> None:
    winreg = _winreg()
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
    _win_notify()


def _win_restore(state: dict) -> None:
    winreg = _winreg()
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(state.get("enable", 0)))
        winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, str(state.get("server", "")))
        winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, str(state.get("override", "")))
    _win_notify()


# ============================================================================
# macOS — networksetup
# ============================================================================

_NETWORKSETUP = "/usr/sbin/networksetup"

# (state key, get verb, set verb, on/off verb, default port). The three proxy
# slots macOS keeps per network service. SOCKS is set alongside HTTP/HTTPS so
# apps that only speak SOCKS are carried too; sing-box's `mixed` inbound
# answers all three on one port.
_MAC_SLOTS = (
    ("http", "-getwebproxy", "-setwebproxy", "-setwebproxystate", "80"),
    ("https", "-getsecurewebproxy", "-setsecurewebproxy", "-setsecurewebproxystate", "443"),
    ("socks", "-getsocksfirewallproxy", "-setsocksfirewallproxy",
     "-setsocksfirewallproxystate", "1080"),
)


# What networksetup said the last time it refused a change ("" if it has not).
# The words matter: "requires admin privileges" (a standard account) and a
# timeout are different problems, and until v4.1.6 both were reported as
# "macOS did not allow it" with the reason thrown away.
_mac_last_refusal = ""


def last_refusal() -> str:
    return _mac_last_refusal


def _mac_run(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    global _mac_last_refusal
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        if len(args) > 1 and args[1].startswith("-set"):
            _mac_last_refusal = f"{args[1]}: {type(e).__name__}"
        raise
    if proc.returncode != 0 and len(args) > 1 and args[1].startswith("-set"):
        said = " ".join(((proc.stdout or "") + " " + (proc.stderr or "")).split())
        _mac_last_refusal = f"{args[1]}: {said[:200] or 'exit code ' + str(proc.returncode)}"
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, args, proc.stdout, proc.stderr)
    return proc


def _mac_active_services() -> list[str]:
    """Return the network-service names that aren't disabled.

    `networksetup -listallnetworkservices` prints a one-line header
    ("An asterisk (*) denotes that a network service is disabled.")
    then one service per line, with a leading "*" for disabled ones.
    We strip those and ignore VPN/Bluetooth-PAN entries that don't have
    web-proxy slots.
    """
    try:
        proc = _mac_run([_NETWORKSETUP, "-listallnetworkservices"], check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    services: list[str] = []
    for line in proc.stdout.splitlines()[1:]:  # skip header
        line = line.strip()
        if not line or line.startswith("*"):  # disabled
            continue
        services.append(line)
    return services


def _mac_get_state() -> dict:
    """Snapshot the proxy settings of every active service: the HTTP / HTTPS /
    SOCKS slots, the bypass list and the automatic-proxy URL.

    Output is {service_name: {http: {...}, https: {...}, socks: {...},
    bypass: [...], autoproxy: {...}}}.

    A service whose slots cannot be read is LEFT OUT (v4.1.6). It used to be
    recorded as empty, and an empty record restores as "off" — which switched
    off a proxy the user had before, only because networksetup hiccuped at
    the wrong moment. What we cannot read we cannot put back, so we do not
    touch it: set_proxy() is given the services of this snapshot and no
    others."""
    snapshot: dict[str, dict] = {}
    for svc in _mac_active_services():
        slots = {key: _mac_query_one(svc, get_verb)
                 for key, get_verb, _set, _state, _port in _MAC_SLOTS}
        if any("enabled" not in slot for slot in slots.values()):
            continue
        entry: dict = dict(slots)
        bypass = _mac_bypass_get(svc)
        if bypass is not None:
            entry["bypass"] = bypass
        auto = _mac_query_one(svc, "-getautoproxyurl")
        if "enabled" in auto:
            entry["autoproxy"] = auto
        snapshot[svc] = entry
    return {"_os": "mac", "services": snapshot}


def _mac_bypass_get(service: str) -> "list[str] | None":
    """The service's bypass domains; None if they cannot be read."""
    try:
        proc = _mac_run([_NETWORKSETUP, "-getproxybypassdomains", service], check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) == 1 and lines[0].lower().startswith("there aren't any"):
        return []
    return lines


def _mac_query_one(service: str, verb: str) -> dict[str, str]:
    """Parse `networksetup -getwebproxy <svc>` output into a dict.

    Output format is line-based, "Key: Value" pairs:
        Enabled: Yes
        Server: 127.0.0.1
        Port: 2080
        Authenticated Proxy Enabled: 0
    """
    out: dict[str, str] = {}
    try:
        proc = _mac_run([_NETWORKSETUP, verb, service], check=False)
    except (OSError, subprocess.SubprocessError):
        return out
    for line in proc.stdout.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        out[k.strip().lower()] = v.strip()
    return out


def _mac_set_proxy(host: str, port: int, override: str,
                   services: "list[str] | None" = None) -> None:
    """Point HTTP, HTTPS and SOCKS at host:port on every active service (or
    only on `services`).

    `<local>` (Windows convention) translates to bypass entries for
    *.local, 169.254/16, and the standard localhost set.

    An automatic-proxy URL (a PAC file) is switched off for the session:
    macOS consults it before the manual settings, so left on it would keep
    deciding where traffic goes and the VPN would carry nothing.

    Failures are swallowed per service (a Bluetooth PAN has no proxy slots),
    which is exactly why callers must not treat a clean return as success —
    use mac_proxy_applied() to find out what actually took effect.
    """
    global _mac_last_refusal
    _mac_last_refusal = ""
    bypass = _mac_bypass_list(override)
    targets = _mac_active_services() if services is None else list(services)
    for svc in targets:
        for _key, _get, set_verb, _state, _port in _MAC_SLOTS:
            try:
                _mac_run([_NETWORKSETUP, set_verb, svc, host, str(port)])
            except (OSError, subprocess.SubprocessError):
                continue
        if bypass:
            try:
                _mac_run([_NETWORKSETUP, "-setproxybypassdomains", svc, *bypass])
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            if _mac_query_one(svc, "-getautoproxyurl").get("enabled", "").lower() == "yes":
                _mac_run([_NETWORKSETUP, "-setautoproxystate", svc, "off"])
        except (OSError, subprocess.SubprocessError):
            pass


def mac_account_is_admin() -> bool:
    """Is this macOS account an administrator (a member of group `admin`)?

    It decides what can be said when the system proxy could not be switched
    on. macOS changes network settings only for an administrator: for a
    standard account neither this program nor the user in System Settings can
    do it without an administrator's name and password — so "set it by hand"
    is no advice at all there. True when it cannot be told (and elsewhere)."""
    if sys.platform != "darwin":
        return True
    try:
        import grp
        import os
        admin_gid = grp.getgrnam("admin").gr_gid
        return admin_gid in os.getgroups() or os.getegid() == admin_gid or os.geteuid() == 0
    except Exception:
        return True


def _matches_listener(slot: dict, host: str, port: int) -> bool:
    return (slot.get("enabled", "").lower() == "yes"
            and slot.get("server") == host and slot.get("port") == str(port))


def mac_proxy_applied(host: str, port: int, services: list[str]) -> bool:
    """Full coverage requires all three slots on every enabled service."""
    if not services or set(_mac_active_services()) != set(services):
        return False
    for svc in services:
        for _, verb, *_ in _MAC_SLOTS:
            if not _matches_listener(_mac_query_one(svc, verb), host, port):
                return False
        if _mac_query_one(svc, "-getautoproxyurl").get("enabled", "").lower() != "no":
            return False
    return True


def mac_proxy_points_at(host: str, port: int) -> bool:
    """Cleanup must catch even a single remaining HTTPS or SOCKS setting."""
    if sys.platform != "darwin":
        return False
    return any(_matches_listener(_mac_query_one(svc, verb), host, port)
               for svc in _mac_active_services() for _, verb, *_ in _MAC_SLOTS)


def _mac_disable_proxy() -> None:
    for svc in _mac_active_services():
        for _key, _get, _set, state_verb, _port in _MAC_SLOTS:
            try:
                _mac_run([_NETWORKSETUP, state_verb, svc, "off"])
            except (OSError, subprocess.SubprocessError):
                continue


def _mac_restore(state: dict) -> None:
    """Reapply the per-service proxy settings we snapshotted.

    A slot that was enabled goes back to its server:port; everything else is
    switched off. The bypass list and the automatic-proxy URL go back too
    (v4.1.6: they used to stay as the session left them). Anything missing
    from the snapshot is left alone rather than guessed at."""
    services = state.get("services", {})
    for svc, conf in services.items():
        for key, _get, set_verb, state_verb, default_port in _MAC_SLOTS:
            if key not in conf:
                continue
            slot = conf.get(key) or {}
            try:
                if slot.get("enabled", "").lower() == "yes" and slot.get("server"):
                    _mac_run([_NETWORKSETUP, set_verb, svc,
                              slot["server"], slot.get("port", default_port)])
                else:
                    # Off — but a slot that is off still remembers an address,
                    # and ours must not stay in that field of System Settings.
                    # Put back what it held (an empty address is accepted),
                    # then switch it off: setting an address switches it on.
                    _mac_run([_NETWORKSETUP, set_verb, svc,
                              slot.get("server", ""), slot.get("port") or "0"], check=False)
                    _mac_run([_NETWORKSETUP, state_verb, svc, "off"])
            except (OSError, subprocess.SubprocessError):
                continue
        if isinstance(conf.get("bypass"), list):
            try:
                # "Empty" is networksetup's own word for "no bypass domains".
                _mac_run([_NETWORKSETUP, "-setproxybypassdomains", svc,
                          *(conf["bypass"] or ["Empty"])])
            except (OSError, subprocess.SubprocessError):
                pass
        auto = conf.get("autoproxy") or {}
        url = auto.get("url", "")
        if auto.get("enabled", "").lower() == "yes" and url and url != "(null)":
            try:
                _mac_run([_NETWORKSETUP, "-setautoproxyurl", svc, url])
            except (OSError, subprocess.SubprocessError):
                pass


def _mac_bypass_list(override: str) -> list[str]:
    """Translate Windows-style override into a mac bypass-domains list."""
    if not override:
        return []
    # <local> → typical loopback/link-local set
    if override.strip() == "<local>":
        return [
            "*.local", "169.254/16", "localhost", "127.0.0.1",
            "::1", "*.lan", "*.home", "*.intranet",
        ]
    # Otherwise treat as semicolon-separated list (Windows format)
    return [p.strip() for p in override.split(";") if p.strip()]


# ============================================================================
# Linux — gsettings (GNOME). Other DEs get a graceful no-op.
# ============================================================================

def _gsettings_available() -> bool:
    return shutil.which("gsettings") is not None


def _gset(schema: str, key: str, value: str) -> None:
    try:
        subprocess.run(["gsettings", "set", schema, key, value],
                       check=False, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _gget(schema: str, key: str) -> str:
    try:
        proc = subprocess.run(["gsettings", "get", schema, key],
                              check=False, capture_output=True, text=True, timeout=5)
        return (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _linux_get_state() -> dict:
    if not _gsettings_available():
        return {"_os": "linux", "available": False}
    return {
        "_os": "linux",
        "available": True,
        "mode":        _gget("org.gnome.system.proxy", "mode"),
        "http_host":   _gget("org.gnome.system.proxy.http", "host"),
        "http_port":   _gget("org.gnome.system.proxy.http", "port"),
        "https_host":  _gget("org.gnome.system.proxy.https", "host"),
        "https_port":  _gget("org.gnome.system.proxy.https", "port"),
        "ignore_hosts": _gget("org.gnome.system.proxy", "ignore-hosts"),
    }


def _linux_set_proxy(host: str, port: int, override: str) -> None:
    if not _gsettings_available():
        return
    _gset("org.gnome.system.proxy.http",  "host", host)
    _gset("org.gnome.system.proxy.http",  "port", str(port))
    _gset("org.gnome.system.proxy.https", "host", host)
    _gset("org.gnome.system.proxy.https", "port", str(port))
    if override == "<local>":
        # GNOME ignore-hosts is a GVariant array literal
        _gset("org.gnome.system.proxy", "ignore-hosts",
              "['localhost', '127.0.0.0/8', '::1']")
    _gset("org.gnome.system.proxy", "mode", "manual")


def _linux_disable_proxy() -> None:
    if not _gsettings_available():
        return
    _gset("org.gnome.system.proxy", "mode", "none")


def _linux_restore(state: dict) -> None:
    if not state.get("available") or not _gsettings_available():
        return
    if state.get("http_host"):
        _gset("org.gnome.system.proxy.http", "host", state["http_host"].strip("'\""))
    if state.get("http_port"):
        _gset("org.gnome.system.proxy.http", "port", state["http_port"])
    if state.get("https_host"):
        _gset("org.gnome.system.proxy.https", "host", state["https_host"].strip("'\""))
    if state.get("https_port"):
        _gset("org.gnome.system.proxy.https", "port", state["https_port"])
    if state.get("ignore_hosts"):
        _gset("org.gnome.system.proxy", "ignore-hosts", state["ignore_hosts"])
    if state.get("mode"):
        _gset("org.gnome.system.proxy", "mode", state["mode"].strip("'\""))
