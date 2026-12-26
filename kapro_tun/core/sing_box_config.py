"""Generate a sing-box runtime config for TUN mode (v3.0.0 primary engine).

The big win over the classic xray+tun2socks dataplane: sing-box owns the TUN
device natively and proxies/routes itself, so there is NO local SOCKS bridge
(127.0.0.1:2081) and NO separate tun2socks process — the loopback ephemeral-port
exhaustion that wedged the classic engine simply cannot happen. sing-box's
`auto_route` + `route.auto_detect_interface` also send `direct` traffic straight
out the physical NIC, so the freedom→TUN routing loop is impossible too.

Protocol mapping is almost free: core/parser.py already emits sing-box-shaped
outbound dicts (that's what ProxyConfig.outbound is — xray_config converts the
OTHER way). We copy it, tag it `proxy`, and pin its `server` to the
already-resolved IP so sing-box needs no DNS bootstrap.

Anything sing-box can't faithfully do raises UnsupportedBySingBox so the caller
can offer the legacy engine — never a silent wrong behaviour.
"""
from __future__ import annotations

import json
import re
import socket
import struct
import subprocess
import sys
from typing import Any, NamedTuple, Optional

from . import geoip_ru, paths, win_tools

# Linux runs sing-box with auto_route OFF (the kernel-7.0 netlink incompat breaks
# it) and replicates routing via iproute2 — see core/linux_tun_route.py.
_IS_LINUX = sys.platform.startswith("linux")
_IS_MAC = sys.platform == "darwin"

# TUN device + addressing — mirrors the classic engine so nothing else changes.
TUN_DEVICE_NAME = "KaproTun"
TUN_INET4 = "10.255.0.2/30"
# v3.0.9: give the TUN a ULA IPv6 address so auto_route ALSO captures ::/0 into
# the tunnel. Without this the TUN was IPv4-only, native IPv6 stayed on the
# physical NIC, and IPv6-leak protection had to firewall-block 2000::/3 — which
# returns WSAEACCES → the browser's ERR_NETWORK_ACCESS_DENIED. With v6 captured
# in-tunnel we instead REJECT global-unicast v6 with a clean TCP RST (see the
# route rules), so Happy-Eyeballs falls back to IPv4 instantly and v6 never leaks.
TUN_INET6 = "fdfe:dcba:9876::1/126"

# v4.1.1: the IPv6 address is not always possible. Where Windows has IPv6
# switched off for its adapters, the engine cannot give the tunnel one and
# exits — "configure tun interface: set ipv6 address: Element not found" —
# and the user cannot connect at all. The tunnel is then built IPv4-only:
# known in advance where the system says so (the registry policy below), and
# learned from the engine's own words otherwise (the controller sees the line
# and calls note_tun_ipv6_refused()). IPv6 that the tunnel then no longer
# captures is closed at the firewall instead — controller._maybe_arm_ipv6_block.
IPV6_REFUSED_MARK = "set ipv6 address"
_tun_ipv6_refused = False     # learned from the engine in this run


def _ipv6_disabled_by(value) -> bool:
    """Does this DisabledComponents value switch IPv6 off on ordinary (non-
    tunnel) adapters? That is bit 0x10; 0xFF — the usual "disable IPv6" recipe
    — includes it. 0x20 ("prefer IPv4") and 0x01 (tunnel interfaces only) do
    not: our TUN is an ordinary virtual adapter."""
    try:
        return bool(int(value) & 0x10)
    except (TypeError, ValueError):
        return False


def _windows_ipv6_disabled() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Services\Tcpip6\Parameters") as key:
            value, _kind = winreg.QueryValueEx(key, "DisabledComponents")
    except OSError:
        return False              # not set: IPv6 is on
    return _ipv6_disabled_by(value)


def note_tun_ipv6_refused() -> None:
    """The engine could not set the tunnel's IPv6 address on this system.
    Remembered until the app exits, so later connects do not fail first."""
    global _tun_ipv6_refused
    _tun_ipv6_refused = True


def tun_carries_ipv6() -> bool:
    """Will the TUN be given an IPv6 address (and so capture IPv6)? Never on
    Linux (see build_config), and not where the system cannot do it."""
    return not (_IS_LINUX or _tun_ipv6_refused or _windows_ipv6_disabled())
# Conservative internet-safe MTU. A jumbo 9000-byte TUN MTU made tiny probes
# succeed while larger TLS/WebSocket/video flows stalled on paths where PMTUD or
# fragmentation was filtered. 1400 leaves room for VLESS/REALITY and other
# encapsulation overhead without depending on ICMP fragmentation feedback.
TUN_MTU = 1400
# TUN network stack. "gvisor" runs the whole L3→L4 in userspace; "mixed" uses
# the kernel TCP stack (only UDP via gVisor) and is faster ON PAPER — but on
# real Windows machines (drivers / AV / 3rd-party network filters) the kernel
# path through WinTUN frequently carries NO traffic at all: the tunnel comes up,
# the egress IP flips to the VPN, yet every app request dies with a connection
# error (v3.1.3 field repro: `mixed`/`system` → 100% URLError, `gvisor` →
# Google/Telegram load fine). gVisor is the universally-working path, so we
# default to it for reliability over a throughput optimisation that doesn't
# deliver when it doesn't connect. (A future Settings toggle could let advanced
# users pick `mixed` where their NIC supports it.)
TUN_STACK = "gvisor"
HEALTH_PROXY_HOST = "127.0.0.1"
HEALTH_PROXY_PORT = 2082

# Private / LAN / Docker / link-local / loopback + multicast/broadcast that must
# always stay OFF the tunnel (routed to `direct`, which exits the physical NIC).
PRIVATE_CIDRS: list[str] = [
    "10.0.0.0/8",
    "172.16.0.0/12",      # Docker/WSL 172.19.x lives here
    "192.168.0.0/16",
    "169.254.0.0/16",
    "127.0.0.0/8",
    "224.0.0.0/4",        # multicast
    "255.255.255.255/32",  # limited broadcast
]

# LAN ranges excluded from the TUN at the ROUTE level (v3.7.6), on top of the
# `direct` rule for PRIVATE_CIDRS above.
#
# The `direct` rule alone is not enough for the local network. Outbound LAN
# traffic still crosses the gVisor userspace stack (same tax as the games, see
# _GAME_DIRECT_CIDRS), and INBOUND LAN connections break outright: a printer
# scanning to this PC over FTP, an SMB share, RDP from another machine. The
# LAN host's packet arrives on the physical NIC, but Windows routes our reply
# into the TUN, where gVisor has no flow for it and drops it — so the printer
# reports "Connection to the server has failed" while the VPN is on and works
# the moment it is off. Excluded here, LAN goes straight out the physical NIC,
# exactly as with the VPN switched off.
#
# 10.0.0.0/8 is deliberately NOT excluded: our own TUN subnet (10.255.0.0/30,
# DNS 10.255.0.3) lives inside it and must stay captured for the DNS hijack.
# A 10.x LAN keeps the old behaviour (`direct` rule).
_LAN_ROUTE_EXCLUDE: list[str] = [
    "192.168.0.0/16",
    "172.16.0.0/12",
    "169.254.0.0/16",
    "224.0.0.0/4",
    "255.255.255.255/32",
]


# IPv6 LAN / ULA / link-local / multicast — kept DIRECT (NAS, printers, local
# discovery keep working) and, crucially, NOT rejected by the global-v6 reject
# rule below. Everything else in global unicast (2000::/3) is rejected in-tunnel.
PRIVATE_CIDRS6: list[str] = [
    "fc00::/7",     # Unique Local Addresses (incl. our own TUN_INET6)
    "fe80::/10",    # link-local
    "ff00::/8",     # multicast
]

# Globally-restricted services that must ALWAYS ride the proxy, even with
# route_ru_direct on. Their CDNs frequently resolve to IPs that land in
# geoip:ru (Cloudflare / Fastly RU edge), and a geoip:ru rule would then send
# them out the real IP — which breaks the (geo-restricted) service: ChatGPT
# loads but files.oaiusercontent.com images hang. Matched by SNIFFED SNI (a
# sub-resource like files.oaiusercontent.com is forced through proxy regardless
# of its IP), so this rule must sit BEFORE any direct/bypass rule.
_ALWAYS_PROXY_SUFFIXES = [
    # Deterministic system-TUN health endpoint. The same Cloudflare trace is
    # requested through the loopback health proxy and through Windows' normal
    # network stack; both must report the same VPN egress IP.
    "www.cloudflare.com",
    # OpenAI / ChatGPT
    "openai.com",
    "chatgpt.com",
    "oaistatic.com",
    "oaiusercontent.com",   # covers files.oaiusercontent.com, *.oaiusercontent.com
    # YouTube + its CDNs — these often land in geoip:ru (Google Global Cache /
    # GGC nodes hosted by RU ISPs), which would otherwise pull them out the real
    # IP and either geo-restrict or kill throughput. The user expects YouTube
    # "through the VPN", so force it. NOTE: we list the YouTube-specific
    # googleapis host only (youtubei.googleapis.com), NOT bare googleapis.com —
    # that would drag every Google API + RU services that legitimately use it.
    "youtube.com",
    "youtu.be",
    "googlevideo.com",      # *.googlevideo.com — the actual video byte streams
    "ytimg.com",            # i.ytimg.com thumbnails
    "ggpht.com",            # YouTube avatars/thumbs
    "youtubei.googleapis.com",
    # WhatsApp + Meta (v3.4.2) — DPI-blocked in RU (ERR_CONNECTION_CLOSED = a
    # TLS-SNI reset on the DIRECT path). Meta operates RU edge PoPs whose IPs can
    # land in geoip:ru, so "RU IP → direct" would push these OUT the real
    # interface straight into the block. Force them through the tunnel (encrypted
    # SNI) like YouTube. whatsapp.net covers the media/websocket backend
    # (*.whatsapp.net); the others cover Meta's family which is blocked too.
    "whatsapp.com",         # web.whatsapp.com + *.whatsapp.com
    "whatsapp.net",         # g/mmg/media *.whatsapp.net (chat + media transport)
    "wa.me",
    "facebook.com",
    "fbcdn.net",            # Meta CDN (also serves WhatsApp/Instagram assets)
    "facebook.net",
    "fb.com",
    "instagram.com",
    "cdninstagram.com",
]


class UnsupportedBySingBox(Exception):
    """The parsed config uses a feature sing-box can't faithfully reproduce.
    The caller should offer the legacy (xray + tun2socks) engine, NOT silently
    switch or produce wrong behaviour."""


def _mask_to_prefix(mask: str) -> int:
    return bin(struct.unpack(">I", socket.inet_aton(mask))[0]).count("1")


def _ru_cidrs() -> list[str]:
    """geoip:ru as CIDR strings for a sing-box ip_cidr rule (from the same
    cached source the classic engine uses for its kernel routes)."""
    out: list[str] = []
    try:
        for net, mask in geoip_ru.load_cidrs():
            out.append(f"{net}/{_mask_to_prefix(mask)}")
    except Exception:
        pass
    return out


def ensure_supported(outbound: dict[str, Any]) -> None:
    """Raise UnsupportedBySingBox if `outbound` (a parser-produced sing-box
    outbound) uses something we won't ship on sing-box yet. Never raises for
    the common vless/vmess/trojan/shadowsocks/hysteria2 cases."""
    otype = str(outbound.get("type", ""))
    supported = {"vless", "vmess", "trojan", "shadowsocks", "hysteria2"}
    if otype not in supported:
        raise UnsupportedBySingBox(
            f"Протокол «{otype or '?'}» пока не поддержан в движке sing-box.")
    # Shadowsocks SIP003 plugins are configured differently in sing-box than in
    # the xray-shaped parser output — refuse rather than mis-handshake.
    if otype == "shadowsocks" and outbound.get("plugin"):
        raise UnsupportedBySingBox(
            "Shadowsocks-плагины (obfs/v2ray-plugin) не поддерживаются. "
            "Используй сервер без плагина.")


# Transports sing-box implements as a v2ray-transport. Anything outside this
# set that isn't plain TCP (e.g. XHTTP / splithttp — Xray-only) cannot be
# faithfully reproduced; sing-box would silently fall back to plain TCP and
# mis-handshake the REALITY/TLS server ("unknown version: N" on the data
# channel). We must reject such configs, not ship a half-working outbound.
_SING_BOX_TRANSPORTS = {"ws", "grpc", "h2", "http", "httpupgrade"}
_TCP_LIKE_NETWORKS = {"", "tcp", "raw", "none"}


def ensure_transport_supported(proxy) -> None:
    """Raise UnsupportedBySingBox if the config's transport can't be faithfully
    reproduced by sing-box. The parser records the raw `network` (type=) on the
    ProxyConfig; plain-TCP and the v2ray transports sing-box implements pass,
    everything else (XHTTP/splithttp and any future Xray-only transport) is
    refused with a clear 'switch to legacy' message — NEVER silently downgraded
    to TCP."""
    network = str(getattr(proxy, "network", "") or "").strip().lower()
    # Belt-and-suspenders: XHTTP / splithttp are Xray-only and must NEVER reach
    # sing-box (they'd become a plain-TCP outbound that mis-handshakes). Catch
    # them from the raw share URL too, in case a parse path didn't populate
    # .network (e.g. a config carried over from an older build).
    raw = str(getattr(proxy, "raw_url", "") or "").lower()
    if ("xhttp" in network or "splithttp" in network
            or "type=xhttp" in raw or "type=splithttp" in raw):
        raise UnsupportedBySingBox(
            "Транспорт XHTTP/splithttp не поддерживается этим клиентом. "
            "Возьми сервер на обычном TCP / WS / gRPC.")
    if network in _TCP_LIKE_NETWORKS or network in _SING_BOX_TRANSPORTS:
        return
    raise UnsupportedBySingBox(
        f"Транспорт «{network}» не поддерживается этим клиентом. "
        f"Возьми сервер на обычном TCP / WS / gRPC.")


# --- games bypass (v3.5.0) -------------------------------------------------
# Games have no reason to ride the tunnel here: they aren't geo-blocked, and a
# proxied hop only adds latency + jitter, which is exactly what matters in a
# match. Domain rules DON'T work for this: gameplay is UDP straight to raw IPs
# (Valve's SDR relays, Riot Direct), with no DNS lookup in the hot path.
#
# So we match by PROCESS, which sing-box resolves per-connection on Windows —
# that catches every packet a game emits regardless of protocol, port or IP.
_GAME_PROCESS_NAMES = [
    # Steam client + its helpers (store, downloads, friends overlay)
    "steam.exe", "steamwebhelper.exe", "steamservice.exe", "steamerrorreporter.exe",
    # Riot client stack
    "riotclientservices.exe", "riotclientux.exe", "riotclientcrashhandler.exe",
    # League of Legends
    "leagueclient.exe", "leagueclientux.exe", "league of legends.exe",
    # VALORANT
    "valorant.exe", "valorant-win64-shipping.exe",
]

# Every game INSTALLED under these paths, without enumerating each .exe: Steam
# puts games in <library>/steamapps/common/<Game>/…, Riot under …/Riot Games/….
# Go RE2, case-insensitive; the class matches either slash flavour.
_GAME_PATH_REGEXPS = [
    r"(?i)[\\/]steamapps[\\/]common[\\/]",
    r"(?i)[\\/]riot games[\\/]",
]

# Store / CDN / auth hosts — these DO resolve, and sending downloads + login
# direct keeps patch speed at line rate instead of the proxy's.
_GAME_DIRECT_SUFFIXES = [
    # Valve / Steam
    "steampowered.com", "steamcommunity.com", "steamcontent.com",
    "steamstatic.com", "steamusercontent.com", "steamgames.com",
    "steamserver.net", "valvesoftware.com", "valve.net",
    # Riot
    "riotgames.com", "riotcdn.net", "leagueoflegends.com",
    "playvalorant.com", "valorant.com",
]


# Game-server networks excluded from the TUN at the ROUTE level (v3.6.0).
#
# This is the difference between "direct" and actually fast. A sing-box `direct`
# rule still makes the packet travel: app -> TUN device -> gVisor USERSPACE
# stack -> sing-box -> physical NIC. Measured on a live session: traffic matched
# by the geoip:ru direct rule still moved the KaproTun interface counters. So a
# latency-sensitive game paid the full userspace tax even while "bypassing" the
# VPN, which is why the process rules alone never fixed the in-game stalls.
#
# route_exclude_address tells auto_route not to capture these destinations at
# all, so Windows routes them straight out the physical NIC — the same path the
# packets take with the VPN switched off. Kernel bypass, zero userspace cost.
#
# Ranges: Riot Direct (AS6507) and Valve/Steam game networks — the published
# game-server blocks, NOT their web/CDN frontends (those live on Cloudflare and
# excluding them would punch a hole through the tunnel for unrelated traffic).
# Regenerating this list (do it when stalls come back on some matches but not
# others — that pattern means a server landed outside it):
#
#   curl -s "https://stat.ripe.net/data/announced-prefixes/data.json?resource=AS6507"
#
# then collapse with ipaddress.collapse_addresses(). The v3.5.0 list was a
# hand-picked sample of the real announcements and covered 3 of Riot's 15
# aggregated prefixes: it had 104.160.128.0/22 where Riot actually announces
# 104.160.128.0/19, so seven eighths of that block still went through the
# tunnel, and it missed 151.106.246-254 entirely — the European servers a
# player in Russia is most likely to be matched onto. That is why the stalls
# were intermittent rather than constant: they depended on which server the
# match landed on.
#
# An over-broad entry costs privacy (that traffic leaves the tunnel with the
# real IP), an under-broad one costs latency. These are game-server networks,
# not the web/CDN frontends — those live on Cloudflare, and excluding them
# would punch a hole for unrelated browsing.
_GAME_DIRECT_CIDRS = [
    # Riot Direct (AS6507) — League of Legends / Valorant game servers.
    "43.229.64.0/22",
    "45.7.36.0/22",
    "45.250.208.0/22",
    "103.219.128.0/22",
    "103.240.224.0/22",
    "104.160.128.0/19",
    "138.0.12.0/22",
    "151.106.246.0/23",
    "151.106.248.0/22",
    "151.106.252.0/23",
    "151.106.254.0/24",
    "162.249.72.0/21",
    "185.40.64.0/22",
    "192.64.168.0/21",
    "192.207.0.0/24",
    # No longer in AS6507's announcements, kept because excluding an unused
    # range is harmless while dropping one still in service is not.
    "203.29.184.0/21",
    "216.133.224.0/19",
    # Valve / Steam (AS32590) — game + content servers.
    "45.121.184.0/24",
    "103.10.124.0/23",
    "103.28.54.0/24",
    "146.66.152.0/24",
    "146.66.155.0/24",
    "155.133.224.0/19",
    "162.254.192.0/21",
    "185.25.180.0/22",
    "192.69.96.0/22",
    "205.196.6.0/24",
    "208.64.200.0/22",
    "208.78.164.0/22",
]


def _games_direct_rules() -> list[dict[str, Any]]:
    """Route rules that send Steam/Riot traffic out the real NIC.

    Deliberately emitted BEFORE the QUIC reject: some titles speak QUIC/UDP 443,
    and the reject rule would otherwise kill those flows before this rule is
    reached (first match wins)."""
    return [
        {"process_name": list(_GAME_PROCESS_NAMES),
         "action": "route", "outbound": "direct"},
        {"process_path_regex": list(_GAME_PATH_REGEXPS),
         "action": "route", "outbound": "direct"},
        {"domain_suffix": list(_GAME_DIRECT_SUFFIXES),
         "action": "route", "outbound": "direct"},
    ]


def _dns_block(upstream_dns: str = "") -> dict[str, Any]:
    """DNS is ALWAYS the system resolver (v3.1.1).

    The previous custom DoH / smart-split resolver was DPI-throttled on many
    RU networks: the direct DoH exchange to a public resolver timed out
    ("dns: exchange failed ... context deadline exceeded"), which black-holed
    DNS *and* failed the connect-gate's egress trace — so a perfectly good VPN
    transport got reported as "doesn't pass real traffic". A `type: local`
    server resolves through the OS resolver over the physical NIC (the user's
    already-working ISP/router DNS), so DNS can never be the thing that blocks a
    connect. App :53 is still hijacked into this module (see the route rules),
    so every lookup follows one consistent, reliable path.

    Trade-off the user explicitly chose: queries reach the system DNS as plain
    UDP/53 (no DoH), i.e. the ISP can see requested domains — reliability over
    query-content hiding. `ipv4_only` keeps apps off AAAA, matching the
    in-tunnel 2000::/3 reject so no app wastes time on an IPv6 attempt.

    No loop: `local` does NOT ride a sing-box outbound — it dials the OS
    resolver, which sing-box binds to the default physical interface
    (auto_detect_interface). On Windows that means the stub at 127.0.0.1:53 and
    any upstream it forwards to leave via the real NIC, NOT back through the TUN,
    so the hijacked-:53 → local-resolve path can't re-capture itself."""
    # Clean resolver for BLOCKED / geo-restricted domains (v3.4.3). RKN poisons
    # the physical-NIC system resolver for blocked hosts — web.whatsapp.com comes
    # back as a fake ULA (fdfe:dcba:9876::2) and/or a tampered A record, so the
    # browser connects into a black hole → ERR_CONNECTION_CLOSED, even though the
    # domain is force-proxied. A DoH resolver dialed THROUGH the proxy resolves
    # server-side, past the poisoning. This is NOT the direct-DoH removed in
    # v3.1.1 (that was DPI-throttled on the physical NIC): it rides the already-up
    # tunnel, invisible to client-side DPI, and is used ONLY for the force-proxied
    # domains — everything else keeps the fast, reliable system resolver.
    proxy_dns = {"type": "https", "server": "1.1.1.1", "detour": "proxy",
                 "tag": "proxy-dns"}
    poison_rule = {"domain_suffix": list(_ALWAYS_PROXY_SUFFIXES),
                   "server": "proxy-dns"}
    if _IS_LINUX:
        # On Linux the OS resolver is systemd-resolved (127.0.0.53). A `type:
        # local` server would ask IT, but systemd-resolved forwards back through
        # the TUN where hijack-dns re-captures the query → an infinite loop that
        # black-holes DNS (the classic systemd-resolved + hijack-dns regression).
        # So resolve through an explicit UDP upstream — the system's real
        # upstream when we can read it, else a public fallback. sing-box dials it
        # with route.default_mark set, so the query leaves via the physical NIC,
        # not back into the tunnel.
        return {
            "servers": [
                {"type": "udp", "server": _linux_upstream_dns(), "tag": "local"},
                proxy_dns,
            ],
            "rules": [poison_rule],
            "final": "local",
            "strategy": "ipv4_only",
        }
    # Windows: the `local` server above turned out NOT to be loop-free, whatever
    # the docstring assumed. It resolves through the Windows DNS client, which
    # asks the highest-priority interface first — our own KaproTun, whose DNS is
    # 10.255.0.3 — so the query is hijacked straight back into this module,
    # which asks the DNS client again. Windows gives up on that server after
    # ~5 s and falls through to the real network's resolver. Measured on a live
    # session: the network's own DNS answered in 135-207 ms, every fresh name
    # through the tunnel took 5.0-5.2 s, and 10.255.0.3 never answered at all.
    # Every uncached lookup paid those 5 s — which is exactly the timeout the
    # League client and Vanguard use, so they failed with "Resolving timed out
    # after 5006 milliseconds" and VAN 68.
    #
    # So, as on Linux, ask the physical network's resolver directly, over the
    # physical NIC, so nothing re-enters the tunnel. Same resolver, same ISP visibility as before — just
    # without going the long way round. When the upstream can't be discovered
    # we keep `local`: slower on some networks, never worse than before.
    if upstream_dns:
        # No `detour`: a DNS server without one dials through sing-box's default
        # dialer — straight out the physical NIC (auto_detect_interface), not
        # through the proxy. 1.12 refuses `detour: direct` at START with "detour
        # to an empty direct outbound makes no sense"; `sing-box check` does not
        # catch that, which is how the first cut of this fix reached a live
        # connect and failed it.
        local_server = {"type": "udp", "server": upstream_dns, "tag": "local"}
    else:
        local_server = {"type": "local", "tag": "local"}
    return {
        "servers": [
            local_server,
            proxy_dns,
        ],
        "rules": [poison_rule],
        "final": "local",
        "strategy": "ipv4_only",
    }


# Addresses that are never a usable upstream: loopback stubs, and our own TUN
# subnet (a KaproTun left over from a crash still advertises 10.255.0.3).
_NOT_AN_UPSTREAM = ("127.", "0.", "10.255.0.")


def tun_interface_name() -> str:
    """Name of the tunnel's network interface as the OS knows it.

    Windows and Linux: the fixed TUN_DEVICE_NAME. macOS: the utunN the system
    assigned, recognised by the tunnel's own IPv4 address — or "" while no
    tunnel is up. Never a guess: counters read off the wrong utun would be
    some other VPN's traffic."""
    if not _IS_MAC:
        return TUN_DEVICE_NAME
    try:
        import socket
        import psutil
        ours = TUN_INET4.split("/")[0]
        for name, addrs in psutil.net_if_addrs().items():
            if any(a.family == socket.AF_INET and a.address == ours for a in addrs):
                return name
    except Exception:
        pass
    return ""


def windows_upstream_dns(server_ip: str = "") -> str:
    """IPv4 DNS server of the interface Windows would use to reach the VPN
    server, i.e. the real network's resolver — or "" when it can't be read.

    Called once per connect from write_config, before the tunnel is up, so the
    route lookup still sees the physical NIC. One PowerShell round-trip."""
    if sys.platform != "win32":
        return ""
    target = server_ip if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", server_ip or "") else "1.1.1.1"
    try:
        from . import network_routes
        rc, out, _ = network_routes._ps(
            # The route Windows would use to the server, unless that is our own
            # TUN (still up during a fast reconnect, or left over from a crash)
            # — then the physical default route with the lowest metric instead.
            f"$r = Find-NetRoute -RemoteIPAddress '{target}' -ErrorAction "
            f"SilentlyContinue | Where-Object {{ $_.InterfaceIndex -and "
            f"$_.InterfaceAlias -ne '{TUN_DEVICE_NAME}' }} | Select-Object -First 1; "
            f"if (-not $r) {{ $r = Get-NetRoute -DestinationPrefix '0.0.0.0/0' "
            f"-AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object {{ "
            f"$_.InterfaceAlias -ne '{TUN_DEVICE_NAME}' -and $_.NextHop -ne '0.0.0.0' }} "
            f"| Sort-Object RouteMetric | Select-Object -First 1 }}; "
            f"if ($r) {{ (Get-DnsClientServerAddress -InterfaceIndex $r.InterfaceIndex "
            f"-AddressFamily IPv4 -ErrorAction SilentlyContinue).ServerAddresses -join ',' }}",
            timeout=8.0,
        )
    except Exception:
        return ""
    if rc != 0:
        return ""
    for ip in re.findall(r"\b\d+\.\d+\.\d+\.\d+\b", out or ""):
        if not ip.startswith(_NOT_AN_UPSTREAM):
            return ip
    return ""


def _linux_upstream_dns() -> str:
    """The system's real upstream DNS on Linux (for the udp resolver above).

    Reads `resolvectl dns`, drops the 127.x stub (systemd-resolved itself), and
    returns the first real server. Falls back to a public resolver if that can't
    be read. Called once per connect at config-generation time."""
    try:
        out = subprocess.run(["resolvectl", "dns"], capture_output=True,
                             text=True, timeout=5).stdout
        for ip in re.findall(r"\b\d+\.\d+\.\d+\.\d+\b", out):
            if not ip.startswith("127."):
                return ip
    except (OSError, subprocess.SubprocessError):
        pass
    return "8.8.8.8"


def build_config(
    proxy,
    direct_domains: list[str],
    *,
    proxy_domains: list[str] | None = None,
    server_ip: str = "",
    dns_option: str = "system",
    dns_leak_protection: bool = True,
    block_ads: bool = False,
    route_ru_direct: bool = False,
    high_speed: bool = False,
    games_direct: bool = False,
    bypass_apps: list | None = None,
    log_level: str = "warn",
    on_log=None,
    upstream_dns: str = "",
    lockdown: bool = False,
) -> dict[str, Any]:
    """Full sing-box config dict for TUN mode. Raises UnsupportedBySingBox if
    the proxy can't be faithfully reproduced. `on_log` (optional) receives
    human notices about limitations (e.g. ad-block).

    `high_speed` (v3.3.0): False → gvisor stack (userspace, universally works);
    True → "mixed" stack (kernel TCP, much faster, but carries no traffic on
    some Windows setups). Opt-in "Turbo" — see TUN_STACK.

    `dns_option` / `dns_leak_protection` are accepted for call-site
    compatibility but IGNORED as of v3.1.1: DNS is always the system resolver
    (see _dns_block). They stay in the signature so older callers/tests don't
    break, not because they do anything.

    `lockdown` (v4.0.0): a kill-switch session. The firewall then drops
    everything that leaves outside the tunnel except the VPN server and the
    LAN (see killswitch.py), and a `direct` route IS traffic outside the
    tunnel — so nothing is routed direct and nothing but the LAN is excluded
    from the TUN; it all goes through the proxy instead of timing out."""
    if lockdown:
        direct_domains, route_ru_direct = [], False
        games_direct, bypass_apps = False, None
    outbound = dict(proxy.outbound)
    ensure_supported(outbound)
    # Transport gate: reject XHTTP/splithttp etc. that the parser can't render
    # as a sing-box transport (it would otherwise become a plain-TCP outbound
    # that mis-handshakes the server). Raises UnsupportedBySingBox → 'use legacy'.
    ensure_transport_supported(proxy)
    outbound["tag"] = "proxy"
    # Pin the connect target to the resolved IP so sing-box needs no DNS to
    # reach the server (TLS/REALITY SNI stays in outbound["tls"]). Falls back to
    # the parsed host if we weren't given an IP.
    if server_ip:
        outbound["server"] = server_ip

    # --- routing rules (first match wins) — sing-box 1.12+ action grammar ---
    # The legacy `{"outbound": "..."}` rule shape and the `block`/`dns` outbound
    # types are deprecated (1.11) and removed/fatal (1.13). The modern form uses
    # explicit actions: `sniff` (detect domain from SNI/Host), `hijack-dns`
    # (answer :53 from the dns module — no `dns` outbound needed), and
    # `route` → outbound for everything else.
    rules: list[dict[str, Any]] = [
        # Sniff first so domain_suffix rules below can match TLS SNI / HTTP Host.
        {"action": "sniff"},
        {"inbound": ["health-probe"], "action": "route", "outbound": "proxy"},
    ]
    # Hijack all DNS (:53) into the dns module, which resolves via the system
    # resolver (type: local) over the physical NIC. No resolver-IP carve-out
    # rule is needed any more: `local` dials the OS resolver directly instead of
    # riding a sing-box outbound, so there is nothing to re-hijack into a loop.
    rules.append({"protocol": "dns", "action": "hijack-dns"})
    # Private / LAN / Docker / multicast — never tunnel.
    rules.append({"ip_cidr": list(PRIVATE_CIDRS), "action": "route", "outbound": "direct"})
    # IPv6 (v3.0.9): the TUN now carries an inet6 address, so auto_route captures
    # ::/0 into the tunnel. LAN/ULA/link-local/multicast v6 stays DIRECT (NAS,
    # printers, local discovery). All GLOBAL-UNICAST v6 (2000::/3) is REJECTED
    # in-tunnel with a TCP RST (method=default → RST for TCP, ICMP unreachable for
    # UDP): the browser's IPv6 attempt fails instantly and Happy-Eyeballs falls
    # back to IPv4 — NO firewall WSAEACCES, hence no ERR_NETWORK_ACCESS_DENIED — and
    # v6 never egresses the physical NIC (no leak). LAN-direct MUST precede reject.
    rules.append({"ip_cidr": list(PRIVATE_CIDRS6), "action": "route", "outbound": "direct"})
    rules.append({"ip_cidr": ["2000::/3"], "action": "reject", "method": "default"})
    # Games bypass (v3.5.0) — MUST precede the QUIC reject below, or a title
    # speaking QUIC/UDP 443 would be rejected before it can be sent direct.
    if games_direct:
        rules.extend(_games_direct_rules())
    # User-defined bypass apps (v3.5.2) — the generic mechanism behind the
    # built-in games list: any .exe the user adds here leaves the VPN by the
    # same process_name match. Applied even when the games toggle is off, since
    # it is an explicit per-app choice, and at the same precedence so a bypassed
    # app is never stolen by the QUIC reject or the geoip:ru rule below.
    user_apps = sorted({str(a).strip().lower()
                        for a in (bypass_apps or []) if str(a).strip()})
    if user_apps:
        rules.append({"process_name": user_apps, "action": "route",
                      "outbound": "direct"})
    # QUIC / HTTP-3 (UDP :443) reject on the gvisor stack (v3.3.2). The
    # userspace gvisor UDP path does NOT carry QUIC-over-VLESS/Trojan
    # reliably: a foreign site loads fine over TCP at first, then the browser
    # discovers QUIC via Alt-Svc and migrates its connections to UDP :443,
    # which stalls — so "иностранное со временем перестаёт грузиться" while
    # RU-direct (real network) stays fine. Rejecting tunnelled QUIC with an
    # ICMP-unreachable makes the browser fall back instantly to HTTP/2-over-TLS
    # (TCP), which the proxy carries reliably — the same defence-in-depth trade
    # as the IPv6 reject above. LAN/private UDP already went DIRECT; RU/direct
    # sites just re-probe once over TCP (sub-second). Only the kernel "mixed"
    # stack (Turbo) handles UDP well enough to keep QUIC, so gate on gvisor.
    # NOTE: this rejects app→internet QUIC that would be PROXIED; sing-box's own
    # dial-out to a QUIC-transport server (Hysteria2/TUIC) is its outbound's
    # egress (auto_route-excluded), not TUN-inbound traffic, so it is untouched.
    if not high_speed:
        rules.append({"network": "udp", "port": 443,
                      "action": "reject", "method": "default"})
    # Always-proxy critical geo-restricted services BEFORE any direct/bypass
    # rule, so a CDN IP in geoip:ru can't pull them out the real interface.
    rules.append({"domain_suffix": list(_ALWAYS_PROXY_SUFFIXES),
                  "action": "route", "outbound": "proxy"})
    forced_domains = sorted({d.strip().lower() for d in (proxy_domains or []) if d.strip()})
    if forced_domains:
        rules.append({"domain_suffix": forced_domains, "action": "route", "outbound": "proxy"})
    cleaned_domains = sorted({d.strip().lower() for d in direct_domains if d.strip()})
    if cleaned_domains:
        rules.append({"domain_suffix": cleaned_domains, "action": "route",
                      "outbound": "direct"})
    if route_ru_direct:
        ru = _ru_cidrs()
        if ru:
            rules.append({"ip_cidr": ru, "action": "route", "outbound": "direct"})
    # NOTE: block_ads is intentionally NOT honoured here — geosite:category-ads-all
    # needs the geosite DB, which we don't ship for sing-box. The Settings UI
    # disables the ad-block checkbox + shows a 'legacy only' note when sing-box
    # is the active engine, so the limitation is surfaced there ONCE rather than
    # spamming the Logs page on every (re)connect (v3.0.3). `on_log` is kept in
    # the signature for callers/future use.
    _ = (block_ads, on_log, dns_option, dns_leak_protection)

    dns_block = _dns_block(upstream_dns)
    # Platform-split TUN inbound. Windows/macOS: native auto_route owns routing
    # and captures both v4+v6. Linux (kernel 7.0+): auto_route's netlink calls
    # fail with "add route 0: invalid argument", so we run it OFF and lay routes
    # by hand (core/linux_tun_route.py); we also stay IPv4-only there to keep the
    # manual route table simple (IPv6 leak handling on Linux is a follow-up).
    tun_inbound: dict[str, Any] = {
        "type": "tun",
        "tag": "tun-in",
        "interface_name": TUN_DEVICE_NAME,
        "address": [TUN_INET4, TUN_INET6] if tun_carries_ipv6() else [TUN_INET4],
        "mtu": TUN_MTU,
        "auto_route": not _IS_LINUX,
        "strict_route": False,
        # v3.3.0 Turbo: opt into the kernel-TCP "mixed" stack for much higher
        # throughput. Default stays gvisor (TUN_STACK) — universally works. Not
        # applied on Linux, whose manual-route path is tuned around gvisor.
        "stack": ("mixed" if (high_speed and not _IS_LINUX) else TUN_STACK),
        # Full-cone NAT for the gVisor UDP path: QUIC/HTTP3 (YouTube/Google video)
        # and WebRTC reuse one mapping instead of per-destination sessions. On
        # Linux this is also REQUIRED for plain UDP (incl. DNS) to traverse the
        # manually-routed TUN at all.
        "endpoint_independent_nat": True,
    }
    if _IS_MAC:
        # macOS only has system-numbered utunN devices and sing-box refuses any
        # other name ("bad tun name: KaproTun", issue #13). Leave the name out
        # and the engine takes the next free utun; whatever needs the device
        # afterwards finds it by address — tun_interface_name().
        del tun_inbound["interface_name"]
    # True kernel bypass for game servers (v3.6.0) — see _GAME_DIRECT_CIDRS.
    # Without this the game's packets still cross the userspace stack even when
    # a rule sends them `direct`, which is what made the tunnel add multi-second
    # stalls to League while the client was running.
    # LAN is always excluded the same way (v3.7.6) — see _LAN_ROUTE_EXCLUDE.
    if not _IS_LINUX:
        exclude = list(_LAN_ROUTE_EXCLUDE)
        if games_direct:
            exclude += list(_GAME_DIRECT_CIDRS)
        tun_inbound["route_exclude_address"] = exclude
    route_block: dict[str, Any] = {
        "rules": rules,
        "final": "proxy",
        # Resolve domains (for `direct` traffic, route rules) via the same
        # tunnelled resolver — required by sing-box 1.12+ when any outbound
        # may see a domain target.
        "default_domain_resolver": {"server": dns_block["final"]},
        # Send `direct` traffic out the real NIC automatically → direct
        # traffic can't loop back into the TUN.
        "auto_detect_interface": True,
    }
    if _IS_LINUX:
        # fwmark on every sing-box-originated connection so the manual ip-rule
        # can send sing-box's OWN egress (proxy + direct) out the physical NIC
        # instead of looping it back into the TUN. This is what auto_route would
        # set automatically; with auto_route off we set it ourselves.
        route_block["default_mark"] = 1
    return {
        "log": {"level": log_level, "timestamp": True},
        "dns": dns_block,
        "inbounds": [tun_inbound, {
            # Health checks only. User traffic still enters through native TUN;
            # this does not recreate the old tun2socks/SOCKS bridge.
            "type": "mixed",
            "tag": "health-probe",
            "listen": HEALTH_PROXY_HOST,
            "listen_port": ports.health,
        }],
        "outbounds": [
            outbound,
            {"type": "direct", "tag": "direct"},
        ],
        "route": route_block,
    }


def write_config(
    proxy,
    direct_domains: list[str],
    *,
    proxy_domains: list[str] | None = None,
    server_ip: str = "",
    dns_option: str = "system",
    dns_leak_protection: bool = True,
    block_ads: bool = False,
    route_ru_direct: bool = False,
    high_speed: bool = False,
    games_direct: bool = False,
    bypass_apps: list | None = None,
    on_log=None,
    lockdown: bool = False,
) -> str:
    """Build + atomically write the runtime config (user-only perms; it carries
    the server UUID/password). Deleted on disconnect via
    paths.remove_runtime_configs(). NEVER log its contents."""
    upstream = windows_upstream_dns(server_ip)
    if on_log:
        on_log(f"[*] DNS: {upstream} напрямую (резолвер сети)" if upstream
               else "[*] DNS: системный резолвер (резолвер сети не определён)")
    config = build_config(
        proxy, direct_domains, proxy_domains=proxy_domains,
        server_ip=server_ip, dns_option=dns_option,
        dns_leak_protection=dns_leak_protection, block_ads=block_ads,
        route_ru_direct=route_ru_direct, high_speed=high_speed,
        games_direct=games_direct, bypass_apps=bypass_apps, on_log=on_log,
        upstream_dns=upstream, lockdown=lockdown,
    )
    return _write_runtime(config)


# --- proxy mode (v3.8.0) ----------------------------------------------------
# macOS will not let an unprivileged process create a utun device, so the TUN
# engine there means an administrator password on every launch. Proxy mode is
# the answer that needs no privilege at all: sing-box runs as the user with a
# local SOCKS+HTTP listener, and the client points the macOS system proxy at
# it. The price is coverage — only apps that honour the system proxy are
# carried — which is why TUN stays available to anyone who launches as root.
PROXY_LISTEN_HOST = "127.0.0.1"
PROXY_LISTEN_PORT = 2080
# Local-only control API, used for one thing: reading the session's byte
# totals for the traffic graph. There is no TUN interface to read kernel
# counters from in this mode.
CLASH_API_PORT = 2083


class LocalPorts(NamedTuple):
    health: int = HEALTH_PROXY_PORT
    proxy: int = PROXY_LISTEN_PORT
    api: int = CLASH_API_PORT


# One engine per desktop application. Publish the entire selection together
# so the GUI, diagnostics and config writers see the same session.
ports = LocalPorts()


def select_ports(proxy_mode: bool) -> None:
    import errno
    from contextlib import ExitStack

    def choose(preferred: int) -> int:
        sock = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((HEALTH_PROXY_HOST, preferred))
        except OSError as exc:
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise
            sock.bind((HEALTH_PROXY_HOST, 0))
        return sock.getsockname()[1]

    global ports
    with ExitStack() as sockets:
        health = choose(HEALTH_PROXY_PORT)
        ports = (LocalPorts(health, choose(PROXY_LISTEN_PORT), choose(CLASH_API_PORT))
                 if proxy_mode else LocalPorts(health))


def build_proxy_config(
    proxy,
    direct_domains: list[str],
    *,
    proxy_domains: list[str] | None = None,
    server_ip: str = "",
    route_ru_direct: bool = False,
    api_secret: str = "",
    log_level: str = "warn",
) -> dict[str, Any]:
    """sing-box config for proxy mode: no TUN inbound, nothing that needs root.

    Same split as the TUN config, in the same precedence — always-proxy
    services, the user's direct list, LAN, then geoip:ru — so a site behaves
    identically in both modes. One structural difference: a proxy client hands
    us a HOSTNAME, where the TUN hands us an IP. The ip_cidr rules therefore
    need an explicit `resolve` step first, and it is placed AFTER the domain
    rules on purpose: a force-proxied (typically blocked) domain is matched by
    name and never looked up on the local, possibly tampered, resolver."""
    outbound = dict(proxy.outbound)
    ensure_supported(outbound)
    ensure_transport_supported(proxy)
    outbound["tag"] = "proxy"
    if server_ip:
        outbound["server"] = server_ip

    rules: list[dict[str, Any]] = [
        # A SOCKS client may pass a bare IP; sniffing recovers the hostname
        # from TLS SNI / HTTP Host so the domain rules still apply to it.
        {"action": "sniff"},
        {"inbound": ["health-probe"], "action": "route", "outbound": "proxy"},
        {"domain_suffix": list(_ALWAYS_PROXY_SUFFIXES),
         "action": "route", "outbound": "proxy"},
    ]
    forced_domains = sorted({d.strip().lower() for d in (proxy_domains or []) if d.strip()})
    if forced_domains:
        rules.append({"domain_suffix": forced_domains, "action": "route", "outbound": "proxy"})
    cleaned_domains = sorted({d.strip().lower() for d in direct_domains if d.strip()})
    if cleaned_domains:
        rules.append({"domain_suffix": cleaned_domains, "action": "route",
                      "outbound": "direct"})
    rules.append({"action": "resolve"})
    rules.append({"ip_cidr": list(PRIVATE_CIDRS) + list(PRIVATE_CIDRS6),
                  "action": "route", "outbound": "direct"})
    if route_ru_direct:
        ru = _ru_cidrs()
        if ru:
            rules.append({"ip_cidr": ru, "action": "route", "outbound": "direct"})

    dns_block = _dns_block()
    config: dict[str, Any] = {
        "log": {"level": log_level, "timestamp": True},
        "dns": dns_block,
        "inbounds": [
            {"type": "mixed", "tag": "proxy-in",
             "listen": PROXY_LISTEN_HOST, "listen_port": ports.proxy},
            # Same loopback health inbound as the TUN config, so readiness and
            # runtime health checks are shared code, not a second variant.
            {"type": "mixed", "tag": "health-probe",
             "listen": HEALTH_PROXY_HOST, "listen_port": ports.health},
        ],
        "outbounds": [
            outbound,
            {"type": "direct", "tag": "direct"},
        ],
        "route": {
            "rules": rules,
            "final": "proxy",
            "default_domain_resolver": {"server": dns_block["final"]},
        },
    }
    if api_secret:
        # Bound to loopback AND secret-protected: the Clash API can close
        # connections and switch modes, so "local only" is not enough on a
        # machine where any process can reach 127.0.0.1.
        config["experimental"] = {"clash_api": {
            "external_controller": f"{PROXY_LISTEN_HOST}:{ports.api}",
            "secret": api_secret,
        }}
    return config


def write_proxy_config(
    proxy,
    direct_domains: list[str],
    *,
    proxy_domains: list[str] | None = None,
    server_ip: str = "",
    route_ru_direct: bool = False,
    api_secret: str = "",
) -> str:
    """Build + atomically write the proxy-mode runtime config. Same file, same
    user-only permissions and same delete-on-disconnect lifecycle as the TUN
    config — it carries the same credentials."""
    config = build_proxy_config(
        proxy, direct_domains, proxy_domains=proxy_domains, server_ip=server_ip,
        route_ru_direct=route_ru_direct, api_secret=api_secret,
    )
    return _write_runtime(config)


# --- the runtime config is what we wrote, or it is not used (v4.1.7) ---------
# The engine runs with administrator rights and does what its config says: it
# opens the files the config names, loads the rules it lists, talks to the
# servers it gives. The config is written to the profile folder — writable
# without those rights — a moment before the engine reads it, and anything
# that replaced it in that moment had its own config obeyed. So the digest of
# what was written is remembered here, and the file is checked against it and
# held (on Windows: nothing can write, replace or delete it) from the check
# until the engine stops — the same treatment the engine's own files get.
_written: dict[str, str] = {}


def _config_key(path) -> str:
    import os
    return os.path.normcase(os.path.abspath(str(path)))


def _write_runtime(config: dict) -> str:
    """Write the runtime config and remember what exactly was written."""
    import hashlib
    text = json.dumps(config, indent=2, ensure_ascii=False)
    target = paths.write_secure_text(paths.sing_box_runtime_config_file(), text)
    _written[_config_key(target)] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return str(target)


def hold_config(config_path):
    """The runtime config, checked against what this run wrote and held until
    the returned object is closed; start the engine on its `real_path`.

    Raises net_download.IntegrityError if the file is not what was written —
    changed since, or put there by someone else. Returns None for any other
    file: only the runtime config falls under this rule."""
    from . import file_guard, net_download
    want = _written.get(_config_key(config_path))
    if want is None:
        if _config_key(config_path) != _config_key(paths.sing_box_runtime_config_file()):
            return None
        raise net_download.IntegrityError(
            "Файл конфигурации движка записан не этим запуском KaproTUN и не будет "
            "использован. Подключись ещё раз.")
    try:
        return file_guard.hold_verified(config_path, want)
    except file_guard.HoldError:
        raise
    except net_download.IntegrityError as e:
        from . import app_log
        app_log.log("[integrity] runtime config changed between write and use — refused")
        raise net_download.IntegrityError(
            "Файл конфигурации движка изменён после записи и не будет использован: "
            "его подменила другая программа. Подключись ещё раз.") from e


def check_config(config_path: str) -> tuple[bool, str]:
    """Run `sing-box check -c <path>`. Returns (ok, message). Used to validate
    the generated config before starting the real process."""
    import subprocess
    exe = paths.sing_box_exe()
    if not exe.is_file():
        return False, f"sing-box not found at {exe}"
    # This runs the engine binary too — so the same rule as for the real
    # start: only the pinned build, held while it runs.
    # A refusal here (IntegrityError) is NOT returned as "config rejected":
    # the caller reacts to a rejected config by rebuilding it, which cannot
    # help and would bury the real reason. It propagates.
    from . import sing_box_installer
    guard = sing_box_installer.hold_engine()
    try:
        # The config as well: what is checked here must be what we wrote.
        # (Propagates like the engine's refusal, for the same reason.)
        held_config = hold_config(config_path)
    except BaseException:
        guard.close()
        raise
    try:
        with guard:
            result = subprocess.run(
                [str(guard.real_path(exe.name)), "check", "-c",
                 str(held_config.real_path) if held_config is not None else config_path],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                startupinfo=win_tools.hidden_startupinfo(),
                cwd=str(paths.tun_dir()),
            )
        if result.returncode == 0:
            return True, "OK"
        return False, (result.stderr or result.stdout or "Unknown error").strip()
    except Exception as e:
        return False, str(e)
    finally:
        if held_config is not None:
            held_config.close()
