"""Download and parse VPN subscription URLs.

Most providers (dns.army, BMV, AmneziaFree, etc.) hand out a single URL
that returns a base64-encoded list of share-URLs — one per line. This
module fetches that, decodes it, and walks each line through the share-URL
parser to produce ProxyConfig objects ready for storage.

Format detection:
- Try base64-decode first; if the result starts with a known scheme
  (vless://, vmess://, trojan://, ss://, hysteria2://) treat as the
  intended payload.
- Otherwise assume the response is already plain text and parse directly.

DPI fallback:
- Many provider sites (gmailvpn.ru, getoutline.org mirrors, etc.) are
  blocked by Russian ISPs at the TLS layer — the TCP handshake completes
  but ClientHello gets RST'd before ServerHello. requests sees this as
  SSLEOFError / ConnectionResetError.
- When the VPN is connected, we can fetch the subscription *through* the
  active tunnel: route the HTTP request to sing-box's loopback health-proxy
  (127.0.0.1:HEALTH_PROXY_PORT), a mixed inbound pinned to outbound=proxy.
  Same trick the browser uses when the system proxy is set — DPI sees only
  the encrypted outbound VPN stream and can't pattern-match the inner request.
  (Before v3.1.2 this fell back to the xray HTTP proxy on :2080, which was
  removed with the engine in v3.1.0 — so the fallback hit a dead port and
  every DPI-blocked refresh/import failed.)
"""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import time
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Optional

import requests

from .. import __version__
from .i18n import tr
from .parser import ParseError, ProxyConfig, parse
from .sing_box_process import live_health_port

# Wire User-Agent for subscription fetches. This is a COMPATIBILITY TOKEN,
# not branding — DO NOT rename it to match the app.
#
# Several providers gate their subscription endpoint on a User-Agent
# allowlist and only hand back real servers when the UA begins with the
# exact prefix `KaproVPN/`. Measured directly against gmailvpn.site:
#   "KaproVPN/<ver> (...)"  -> 9 real configs
#   "KaproTUN/<ver> (...)"  -> 1 dead "App not supported" stub
#   "KaproVPN" (no slash) / "KaproVPN-TUN/..." / "...KaproVPN/" mid-string -> stub
# i.e. the match is a strict `KaproVPN/` PREFIX. When the app was rebranded
# KaproTUN (v1.22.0) we changed this UA too, which silently turned every
# such provider into a stub — paid users saw "провайдер вернул заглушку".
# So the subscription UA stays "KaproVPN/" forever, regardless of brand.
# (Format still follows the `Name/Version (Platform; +URL)` convention.)
USER_AGENT = f"KaproVPN/{__version__} (Windows; +https://github.com/fafnirov/KaproTUN)"

# Privacy mode UA (v3.6.x). Keeps the `KaproVPN/` prefix the providers gate on
# (see the block above — dropping it turns real configs into stubs), but strips
# the two fields that actually fingerprint the machine: the exact client version
# and the OS. Every user in this mode looks identical on the wire, so the
# subscription endpoint can no longer tell devices apart by their UA or watch a
# version roll out across a fleet.
# Same SHAPE as the accepted UA (`Name/Version (Platform; +URL)`) with every
# field frozen. The measurement in the block above shows providers match more
# than a bare prefix — a stripped-down "KaproVPN/1.0" was rejected in the field
# while the full-shape string works. Frozen values still deliver the privacy
# goal: the string is IDENTICAL for every user and every release, so it carries
# nothing about this particular device (the "Windows" token is a constant, not
# a report of the real OS).
USER_AGENT_MINIMAL = ("KaproVPN/1.0.0 (Windows; "
                      "+https://github.com/fafnirov/KaproTUN)")


def device_headers() -> dict:
    """Device identification for panels that enforce a device limit.

    Modern panels (Remnawave and friends) expect a client to identify the
    device it runs on; without it they return a stub instead of servers. The
    provider in the field report told the user exactly this. We therefore speak
    that protocol rather than pretending to be another app.

    The id is a random UUID stored once in settings — stable across restarts so
    the panel counts this installation as ONE device, and unrelated to any
    hardware serial, so it says nothing about the machine. Stability is the
    point: a rotating id would quietly defeat the device accounting the user's
    own subscription plan is built on."""
    try:
        from . import storage
        device_id = storage.ensure_device_id()
    except Exception:
        return {}
    import platform
    return {
        "x-hwid": device_id,
        "x-device-os": platform.system() or "Unknown",
        "x-ver-os": platform.release() or "",
        "x-device-model": "KaproTUN Desktop",
    }


def user_agent(minimal: bool = False) -> str:
    """UA for subscription fetches. `minimal` trades the version/OS fields for
    unlinkability; the provider-gating prefix is preserved either way."""
    return USER_AGENT_MINIMAL if minimal else USER_AGENT


SUPPORTED_SCHEMES = ("vless://", "vmess://", "trojan://", "ss://",
                     "hysteria2://", "hy2://")


def _human_bytes(n: int) -> str:
    """Compact byte size: 95.2 ГБ / 940 МБ / 12 КБ."""
    units = ("b", "kb", "mb", "gb", "tb", "pb")
    val = float(max(0, n))
    for u in units:
        label = tr("suberr.unit_" + u)
        if val < 1024.0 or u == units[-1]:
            return f"{int(val)} {label}" if u == "b" else f"{val:.1f} {label}"
        val /= 1024.0
    return f"{n} {tr('suberr.unit_b')}"


def humanize_ago(epoch: int, now: Optional[int] = None) -> str:
    """Compact Russian 'N ago' for a Unix timestamp, e.g. 'только что',
    '5 мин назад', '3 ч назад', '2 дня назад'. '' when epoch is unset (<=0)."""
    if not epoch or int(epoch) <= 0:
        return ""
    now = int(time.time()) if now is None else int(now)
    sec = max(0, now - int(epoch))
    if sec < 60:
        return tr("suberr.ago_just_now")
    mins = sec // 60
    if mins < 60:
        return tr("suberr.ago_minutes", mins=mins)
    hours = mins // 60
    if hours < 24:
        return tr("suberr.ago_hours", hours=hours)
    days = hours // 24
    tail = "день" if days % 10 == 1 and days % 100 != 11 else (
        "дня" if 2 <= days % 10 <= 4 and not 12 <= days % 100 <= 14 else "дней")
    return tr("suberr.ago_days", days=days, tail=tail)


@dataclass
class SubscriptionInfo:
    """Parsed `Subscription-Userinfo` header (de-facto Clash/v2ray standard):
    `upload=…; download=…; total=…; expire=…` — byte counters + a Unix expiry
    epoch. total <= 0 means unlimited; expire <= 0 means no expiry.
    """
    upload: int = 0
    download: int = 0
    total: int = 0
    expire: int = 0

    @property
    def used(self) -> int:
        return max(0, self.upload + self.download)

    @property
    def remaining(self) -> Optional[int]:
        if self.total <= 0:
            return None  # unlimited
        return max(0, self.total - self.used)

    def expire_date(self) -> Optional[datetime]:
        if self.expire <= 0:
            return None
        try:
            return datetime.fromtimestamp(self.expire)
        except (OverflowError, OSError, ValueError):
            return None

    def is_expired(self) -> bool:
        return 0 < self.expire < int(time.time())

    def days_left(self) -> Optional[int]:
        """Whole days until expiry (0 if already expired), or None if the
        provider sent no expiry."""
        if self.expire <= 0:
            return None
        return max(0, (self.expire - int(time.time())) // 86400)

    def is_low(self) -> bool:
        """True when the subscription needs attention soon — used to decide
        whether to surface a prominent banner. Triggers on: already expired,
        <= 3 days left, or <= 10% of the traffic quota remaining."""
        if self.is_expired():
            return True
        dl = self.days_left()
        if dl is not None and dl <= 3:
            return True
        if self.total > 0 and self.remaining is not None:
            return self.remaining <= self.total // 10
        return False

    def banner_text(self) -> str:
        """Short, punchy status for the home-screen banner (not the verbose
        summary()). '' when the header carried nothing useful."""
        if self.is_expired():
            return tr("suberr.banner_expired")
        parts: list[str] = []
        dl = self.days_left()
        if dl is not None:
            if dl == 0:
                parts.append(tr("suberr.banner_expires_today"))
            else:
                tail = "день" if dl % 10 == 1 and dl % 100 != 11 else (
                    "дня" if 2 <= dl % 10 <= 4 and not 12 <= dl % 100 <= 14 else "дней")
                parts.append(tr("suberr.banner_days_left", dl=dl, tail=tail))
        if self.total > 0:
            parts.append(tr("suberr.banner_traffic", size=_human_bytes(self.remaining or 0)))
        return " · ".join(parts)

    def summary(self) -> str:
        """One-line human status, or '' if the header carried nothing useful."""
        parts: list[str] = []
        if self.total > 0:
            parts.append(
                tr("suberr.summary_remaining",
                   remaining=_human_bytes(self.remaining or 0),
                   total=_human_bytes(self.total))
            )
        elif self.used > 0:
            parts.append(tr("suberr.summary_used", used=_human_bytes(self.used)))
        d = self.expire_date()
        if d is not None:
            parts.append(
                tr("suberr.summary_expired", date=f"{d:%d.%m.%Y}")
                if self.is_expired()
                else tr("suberr.summary_until", date=f"{d:%d.%m.%Y}")
            )
        return " · ".join(parts)

    def to_dict(self) -> dict:
        return {"upload": self.upload, "download": self.download,
                "total": self.total, "expire": self.expire}

    @classmethod
    def from_dict(cls, d: dict) -> "SubscriptionInfo":
        return cls(
            upload=int(d.get("upload", 0)),
            download=int(d.get("download", 0)),
            total=int(d.get("total", 0)),
            expire=int(d.get("expire", 0)),
        )


def parse_userinfo(header: str) -> Optional[SubscriptionInfo]:
    """Parse a `Subscription-Userinfo` header value. Returns None if the
    header is absent or carries no recognisable numeric fields."""
    if not header:
        return None
    fields: dict[str, int] = {}
    for part in header.split(";"):
        key, sep, val = part.partition("=")
        if not sep:
            continue
        try:
            fields[key.strip().lower()] = int(float(val.strip()))
        except ValueError:
            continue
    if not fields:
        return None
    return SubscriptionInfo(
        upload=fields.get("upload", 0),
        download=fields.get("download", 0),
        total=fields.get("total", 0),
        expire=fields.get("expire", 0),
    )


@dataclass
class SubscriptionResult:
    configs: list[ProxyConfig]
    errors: list[str]
    raw_lines: int  # how many candidate lines we tried to parse
    via_proxy: bool = False  # did we fall back to the local xray tunnel?
    # Remaining-traffic / expiry from the provider's Subscription-Userinfo
    # header (None if not sent or for the manual-paste path).
    userinfo: Optional[SubscriptionInfo] = None
    # Names of configs that parsed fine but are provider "stubs" (e.g.
    # gmailvpn's `vless://…@0.0.0.0:1 #App not supported`) — filtered out
    # of `configs` so a dead placeholder is never imported as a server.
    placeholders: list[str] = field(default_factory=list)
    # What the PROVIDER itself says when it refuses to serve us. Panels put
    # the reason in the stub's own config names ("App not supported",
    # "Happ, v2RayTun or Incy") and their contacts in response headers. Passing
    # these through turns a dead-end error into something the user can act on.
    provider_note: str = ""
    support_url: str = ""
    account_url: str = ""


@dataclass
class FetchError:
    """Structured classification of a subscription-fetch failure, so the
    UI can show an accurate cause instead of always blaming REALITY/DPI."""
    category: str        # not_found | auth | server | timeout | dpi | conn | unknown
    raw: str             # technical "TypeName: message" for the details line
    title: str           # short human-readable cause
    detail: str          # what the user should do
    suggest_manual: bool  # whether browser-copy-paste could plausibly help


# Hosts that mean "this isn't a real server" — providers hand these out as
# placeholders instead of a 404 when they won't serve a given client/plan.
PLACEHOLDER_HOSTS = {"", "0", "0.0.0.0", "127.0.0.1", "::", "::1", "localhost"}


def is_placeholder_config(cfg: ProxyConfig) -> bool:
    """True if a parsed config is a provider stub rather than a usable server.

    Catches the gmailvpn-style `vless://…@0.0.0.0:1 #App not supported`
    dummy: importing it would give the user a dead server with no hint why.
    """
    host = str(cfg.outbound.get("server", "")).strip().lower()
    if host in PLACEHOLDER_HOSTS:
        return True
    name = (cfg.name or "").lower()
    if "not supported" in name or "unsupported" in name:
        return True
    port = cfg.outbound.get("server_port", cfg.outbound.get("port"))
    try:
        if port is not None and int(port) <= 0:
            return True
    except (TypeError, ValueError):
        pass
    return False


class EmptySubscription(ValueError):
    """The provider answered but there are no usable servers to refresh."""


def refresh_subscription(url: str) -> SubscriptionResult:
    result = import_with_dpi_fallback(url)
    if not result.configs:
        raise EmptySubscription(tr("add2.none_title"))
    return result


def classify_fetch_error(exc: Exception) -> FetchError:
    """Map a fetch exception to an accurate, actionable message.

    The big win over the old "always REALITY/whitelist" hint: an HTTP
    status error means the server *answered* — it's not a TLS/DPI block,
    and manual browser-paste won't conjure a subscription that 404s.
    """
    raw = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, EmptySubscription):
        return FetchError("empty", raw, tr("add2.none_title"), tr("add2.none_text"), True)
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None) if resp is not None else None
    if status is not None:
        if status in (404, 410):
            return FetchError(
                "not_found", raw,
                tr("suberr.err_not_found_title", status=status),
                tr("suberr.err_not_found_detail"),
                suggest_manual=False,
            )
        if status in (401, 403):
            return FetchError(
                "auth", raw,
                tr("suberr.err_auth_title", status=status),
                tr("suberr.err_auth_detail"),
                suggest_manual=True,
            )
        return FetchError(
            "server", raw,
            tr("suberr.err_server_title", status=status),
            tr("suberr.err_server_detail"),
            suggest_manual=False,
        )
    if _looks_like_dpi_block(exc):
        return FetchError(
            "dpi", raw,
            tr("suberr.err_dpi_title"),
            tr("suberr.err_dpi_detail"),
            suggest_manual=True,
        )
    if isinstance(exc, requests.exceptions.Timeout):
        return FetchError(
            "timeout", raw,
            tr("suberr.err_timeout_title"),
            tr("suberr.err_timeout_detail"),
            suggest_manual=True,
        )
    if isinstance(exc, requests.exceptions.ConnectionError):
        return FetchError(
            "conn", raw,
            tr("suberr.err_conn_title"),
            tr("suberr.err_conn_detail"),
            suggest_manual=True,
        )
    return FetchError(
        "unknown", raw,
        tr("suberr.err_unknown_title"),
        tr("suberr.err_unknown_detail"),
        suggest_manual=True,
    )


def is_https_url(url: str) -> bool:
    """True only for an ``https://`` URL.

    A subscription URL is a bearer credential: anyone holding it can pull
    your paid server list. Over ``http://`` both the URL and the server list
    it returns travel in cleartext (and are trivially MITM-able on hostile
    Wi-Fi / a censored ISP). The UI therefore accepts only https:// — see
    SubscriptionDialog. The core fetch functions stay scheme-agnostic so the
    test suite can exercise them against a local ``http://127.0.0.1`` server.
    """
    return url.strip().lower().startswith("https://")


def parse_subscription_body(body: str) -> list[str]:
    """Pull share-URLs out of a subscription response body.

    Some providers ship plain text, some ship base64. We try base64 first
    if the body looks line-noise-y (no obvious share-URL anywhere), and
    fall back to the raw text otherwise.
    """
    body = body.strip()
    if not body:
        return []

    candidates = [body]
    # If the body doesn't have an obvious scheme already, try base64-decode
    if not any(sch in body for sch in SUPPORTED_SCHEMES):
        try:
            # Panels emit standard or URL-safe base64, padded or not, sometimes
            # wrapped at 76 columns. b64decode(validate=False) DROPS characters
            # outside the standard alphabet, so a URL-safe body ('-', '_')
            # decoded to garbage and imported nothing, without an error.
            compact = "".join(body.split()).replace("-", "+").replace("_", "/")
            padded = compact.rstrip("=") + "=" * ((-len(compact.rstrip("="))) % 4)
            decoded = base64.b64decode(padded, validate=True).decode(
                "utf-8", errors="replace",
            )
            if any(sch in decoded for sch in SUPPORTED_SCHEMES):
                candidates.insert(0, decoded)
        except Exception:
            pass

    for text in candidates:
        urls = [
            line.strip() for line in text.splitlines()
            if line.strip()
            and not line.strip().startswith("#")
            and any(line.strip().startswith(sch) for sch in SUPPORTED_SCHEMES)
        ]
        if urls:
            return urls
    return []


def _fetch(url: str, timeout: tuple[float, float],
           proxy_url: Optional[str] = None,
           minimal_metadata: Optional[bool] = None,
           ) -> tuple[str, Optional[SubscriptionInfo], dict[str, str]]:
    """One requests.get call; optionally routed through proxy_url.

    Returns (body, userinfo, headers) — userinfo parsed from the provider's
    `Subscription-Userinfo` header (remaining traffic + expiry), or None.
    """
    proxies = None
    if proxy_url:
        # xray's mixed inbound speaks both HTTP and SOCKS on the same port,
        # so a single http://127.0.0.1:port URL handles http+https requests.
        proxies = {"http": proxy_url, "https": proxy_url}
    if minimal_metadata is None:
        try:
            from . import storage
            minimal_metadata = bool(
                storage.load_settings().get("minimal_metadata", False))
        except Exception:
            minimal_metadata = False
    headers = {"User-Agent": user_agent(minimal_metadata)}
    if not minimal_metadata:
        # Privacy mode deliberately withholds the device id. If a panel needs it
        # the fetch returns no configs, and import_with_dpi_fallback retries
        # with the normal identity — so privacy is preferred but never costs the
        # user their servers.
        headers.update(device_headers())
    response = requests.get(url, timeout=timeout, proxies=proxies, headers=headers)
    response.raise_for_status()
    userinfo = parse_userinfo(response.headers.get("Subscription-Userinfo", ""))
    headers = {}
    for key in ("Support-Url", "Profile-Web-Page-Url", "Profile-Title", "Announce"):
        value = response.headers.get(key)
        if value:
            headers[key] = value
    return response.text, userinfo, headers


def _looks_like_dpi_block(err: Exception) -> bool:
    """Heuristic: did this failure look like a TLS-layer block?

    Russian DPI typically RSTs the connection mid-ClientHello, surfacing
    as SSLEOFError or a generic ConnectionResetError. ConnectionError with
    "EOF" / "reset" / "aborted" in the message is the same thing wrapped
    one layer up by urllib3.
    """
    msg = str(err).lower()
    needles = (
        "unexpected_eof_while_reading",
        "ssleoferror",
        "connection reset",
        "connectionreseterror",
        "connection aborted",
        "remoteend",
        "ssl: ",  # broad — covers misc handshake failures
    )
    return any(n in msg for n in needles)


def _probe_local_proxy(host: str, port: int, timeout: float = 0.5) -> bool:
    """True if something is listening at host:port (i.e. xray is up)."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def result_from_body(body: str, via_proxy: bool = False) -> SubscriptionResult:
    """Take a raw subscription response and turn it into a SubscriptionResult.

    Shared between the URL-fetch flow and the manual-paste fallback in the
    UI, so a body the user copied from their browser parses identically
    to one we downloaded ourselves.
    """
    # Some panels serve `v2ray-json` — an array of whole Xray configs — instead
    # of share-URLs. Seen live when a provider switched formats and we imported
    # zero servers from a perfectly valid 21 KB payload.
    from . import v2ray_json as _v2j
    if _v2j.looks_like_v2ray_json(body):
        cfgs, errs = _v2j.parse_v2ray_json(body)
        return SubscriptionResult(
            configs=[c for c in cfgs if not is_placeholder_config(c)],
            errors=errs,
            raw_lines=len(cfgs),
            via_proxy=via_proxy,
            placeholders=[c.name for c in cfgs if is_placeholder_config(c)],
        )
    share_urls = parse_subscription_body(body)
    configs: list[ProxyConfig] = []
    errors: list[str] = []
    placeholders: list[str] = []
    for share_url in share_urls:
        short = share_url[:60] + ("…" if len(share_url) > 60 else "")
        try:
            cfg = parse(share_url)
        except ParseError as e:
            errors.append(f"{short} — {e}")
            continue
        except Exception as e:  # noqa: BLE001
            # Belt to parse()'s braces, and the same shape v2ray_json.py
            # already uses. One unparseable line must cost the user that
            # line and nothing else — never the other servers in the
            # subscription, which is what an escaping exception did here.
            errors.append(f"{short} — {type(e).__name__}: {e}")
            continue
        if is_placeholder_config(cfg):
            placeholders.append(cfg.name or share_url[:40])
        else:
            configs.append(cfg)
    return SubscriptionResult(
        configs=configs, errors=errors, raw_lines=len(share_urls),
        via_proxy=via_proxy, placeholders=placeholders,
    )


def source_id(url: str) -> str:
    """Opaque, stable id of a subscription, recorded on every server it
    delivers. A hash, not the URL: the URL is a bearer credential and has no
    business being copied into each server record."""
    url = (url or "").strip()
    if not url:
        return ""
    return "sub:" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def endpoint_key(cfg: ProxyConfig) -> tuple:
    """What makes two records the same server: where it is and how we
    authenticate to it. The display name is deliberately not part of it."""
    ob = cfg.outbound
    return (cfg.protocol, str(ob.get("server", "")).strip().lower(),
            ob.get("server_port"), str(ob.get("uuid") or ob.get("password") or ""),
            json.dumps(ob.get("transport"), sort_keys=True, ensure_ascii=True))


def _same_server(a: ProxyConfig, b: ProxyConfig) -> bool:
    """True only when two records describe the SAME connection in every
    detail — not just the address and the key. An entry that keeps the host,
    port and UUID but drops TLS, sets `insecure`, or swaps the REALITY key is
    a different (weaker) server, and must not pass as "nothing changed"."""
    return a.protocol == b.protocol and (
        json.dumps(a.outbound, sort_keys=True, default=str)
        == json.dumps(b.outbound, sort_keys=True, default=str))


def _name_key(name: str) -> str:
    """A name as the eye reads it, for collision checks: compatibility forms
    folded, invisible characters and surrounding/duplicate spaces removed.
    "Home", "Home " and "Ho\u200bme" are one name — otherwise a twin could be
    added right beside a trusted server and be told apart only by luck."""
    text = unicodedata.normalize("NFKC", str(name))
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return " ".join(text.split())


def _unique_name(base: str, taken: set) -> str:
    n = 2
    while _name_key(f"{base} ({n})") in taken:
        n += 1
    name = f"{base} ({n})"
    taken.add(_name_key(name))
    return name


@dataclass
class MergeResult:
    """Outcome of merge_configs(). `configs` already holds everything that was
    safe to apply; `conflicts` are the (saved, incoming) pairs that need the
    user: same name, different server, different origin."""
    configs: list[ProxyConfig]
    added: int = 0
    updated: int = 0
    conflicts: list[tuple[ProxyConfig, ProxyConfig]] = field(default_factory=list)

    def replace(self) -> list[ProxyConfig]:
        """The user said: these are the same servers, take the new ones."""
        out = list(self.configs)
        taken = {_name_key(c.name) for c in out}
        for saved, incoming in self.conflicts:
            at = next((i for i, c in enumerate(out) if c is saved), None)
            if at is None:
                # A second newcomer claimed the same saved name: it cannot
                # also become that entry, so it gets a name of its own.
                out.append(replace(incoming, name=_unique_name(incoming.name, taken)))
            else:
                out[at] = incoming
        return out

    def keep_both(self) -> list[ProxyConfig]:
        """The user said: different servers. The newcomers get their own names
        and the saved ones stay exactly as they were."""
        out = list(self.configs)
        taken = {_name_key(c.name) for c in out}
        for _saved, incoming in self.conflicts:
            out.append(replace(incoming, name=_unique_name(incoming.name, taken)))
        return out


def merge_configs(existing: list[ProxyConfig],
                  incoming: list[ProxyConfig]) -> MergeResult:
    """Merge servers from a subscription (or a pasted list, or one added by
    hand) into the saved ones.

    The saved list used to be keyed by NAME alone: any subscription could
    replace any saved server — address, keys and all — by shipping an entry
    with the same name, and the user would go on connecting to "🇩🇪 Germany"
    without knowing it now pointed somewhere else. Names are chosen by the
    sender; they prove nothing.

    So an incoming server replaces a saved one only when that is provably the
    same thing:
      * the saved one came from the SAME subscription (it is updating its own
        entry — providers rotate addresses and keys), or
      * it is the same connection in every detail (_same_server): nothing
        changes but the bookkeeping. This is also how servers saved before
        sources were recorded get attributed.
    Same name, different server, different or unknown origin is a conflict:
    nothing is touched and the caller asks the user. Never deletes. Does not
    modify `existing`. Linear in the size of the lists.
    """
    out = list(existing)
    result = MergeResult(configs=out)
    by_name: dict[str, int] = {}      # name as read        -> first index
    by_own: dict[tuple, int] = {}     # (source, name)      -> index
    by_endpoint: dict[tuple, int] = {}  # (source, endpoint) -> index

    def keys(c: ProxyConfig) -> list[tuple[dict, object]]:
        nk = _name_key(c.name)
        found: list[tuple[dict, object]] = [(by_name, nk)]
        if c.source:
            found += [(by_own, (c.source, nk)), (by_endpoint, (c.source, endpoint_key(c)))]
        return found

    def index(i: int) -> None:
        for table, key in keys(out[i]):
            table.setdefault(key, i)

    def put(i: int, cfg: ProxyConfig) -> None:
        for table, key in keys(out[i]):
            if table.get(key) == i:
                del table[key]
        out[i] = cfg
        index(i)

    for i in range(len(out)):
        index(i)

    for cfg in incoming:
        src, nk = cfg.source, _name_key(cfg.name)
        own = by_own.get((src, nk)) if src else None
        if own is not None:
            put(own, cfg)
            result.updated += 1
            continue
        named = by_name.get(nk)
        ours = by_endpoint.get((src, endpoint_key(cfg))) if src else None
        if ours is not None:
            # Preserve a name chosen for a cross-source conflict. An ordinary
            # rename from this source can take the new name when it is free.
            name = cfg.name if named is None or named == ours else out[ours].name
            put(ours, replace(cfg, name=name))
            result.updated += 1
            continue
        if named is None:
            out.append(cfg)
            index(len(out) - 1)
            result.added += 1
            continue
        if _same_server(out[named], cfg):
            put(named, replace(cfg, source=src or out[named].source))
            result.updated += 1
            continue
        result.conflicts.append((out[named], cfg))
    return result


def import_subscription(
    url: str,
    timeout: tuple[float, float] = (10, 20),
    proxy_url: Optional[str] = None,
    minimal_metadata: Optional[bool] = None,
) -> SubscriptionResult:
    """Download a subscription and parse every contained share-URL.

    `url` should be the provider-supplied subscription URL.
    `proxy_url`, if set, routes the fetch through it (e.g.
    "http://127.0.0.1:2082" to go via the active sing-box VPN tunnel).
    Raises requests.RequestException on network failure.
    """
    body, userinfo, headers = _fetch(url, timeout, proxy_url=proxy_url,
                                     minimal_metadata=minimal_metadata)
    result = result_from_body(body, via_proxy=bool(proxy_url))
    # Providers sometimes give different transports the same display name.
    # Disambiguate them before merge_configs treats the name as a key rotation.
    sid = source_id(url)
    taken = {_name_key(cfg.name) for cfg in result.configs}
    seen = {}
    for cfg in result.configs:
        cfg.source = sid
        name = _name_key(cfg.name)
        key = endpoint_key(cfg)
        if name in seen and seen[name] != key:
            cfg.name = _unique_name(cfg.name, taken)
        else:
            seen[name] = key
    result.userinfo = userinfo
    result.support_url = str(headers.get("Support-Url", "") or "")
    result.account_url = str(headers.get("Profile-Web-Page-Url", "") or "")
    # The stub's own config names ARE the provider's message ("App not
    # supported", "Happ, v2RayTun or Incy") — the most direct explanation the
    # user can get, straight from the panel that refused us.
    note = " · ".join(dict.fromkeys(
        n.strip() for n in result.placeholders if n and n.strip()))
    result.provider_note = note[:200]
    return result


def import_with_dpi_fallback(
    url: str,
    local_proxy_host: str = "127.0.0.1",
    local_proxy_port: Optional[int] = None,
    timeout: tuple[float, float] = (10, 20),
) -> SubscriptionResult:
    """Fetch a subscription, automatically retrying via the active VPN tunnel
    if the direct attempt looks DPI-blocked.

    Flow:
      1. Try a normal direct fetch first — fast and avoids loading the
         tunnel for no reason. (When the VPN is connected, this already rides
         the TUN via auto_route for tunnel-routed hosts.)
      2. On TLS-handshake-EOF / connection-reset (the Russian DPI signature),
         probe 127.0.0.1:HEALTH_PROXY_PORT — sing-box's loopback health-proxy,
         pinned to outbound=proxy. If the VPN is up, retry through it so the
         fetch egresses the tunnel and bypasses the block (this also covers a
         subscription host that's routed DIRECT, e.g. geoip:ru). The result's
         `via_proxy` flag tells the caller a fallback happened.
      3. Otherwise (VPN down → nothing to tunnel through) re-raise the original
         error untouched, so the caller's "подключись и попробуй снова" hint
         makes sense.
    Privacy mode (minimal_metadata) changes step 1: when the tunnel is already
    up we fetch THROUGH it by preference, so the subscription endpoint sees the
    VPN exit IP instead of the user's home address. Panels that register a
    "device" per subscription fetch then key it to the exit, not to the home
    connection — and the user's real IP/location never reaches that endpoint at
    all. Falls back to a direct fetch when the tunnel is down.
    """
    try:
        from . import storage as _storage
        _minimal = bool(_storage.load_settings().get("minimal_metadata", False))
    except Exception:
        _minimal = False
    if local_proxy_port is None:
        local_proxy_port = live_health_port()
    if _minimal:
        # Privacy mode must never cost the user their subscription. Some
        # providers accept only their own idea of a known client, so if the
        # anonymised identity comes back with nothing usable we retry once with
        # the normal one and say so, instead of leaving an empty server list.
        proxy_url = (f"http://{local_proxy_host}:{local_proxy_port}"
                     if local_proxy_port and _probe_local_proxy(local_proxy_host, local_proxy_port)
                     else None)
        try:
            res = import_subscription(url, timeout=timeout, proxy_url=proxy_url,
                                      minimal_metadata=True)
            if res.configs:
                return res
        except requests.RequestException:
            pass          # fall through to the normal identity below
        try:
            from . import app_log
            app_log.log("[subscription] приватный режим не дал конфигов — "
                        "повтор с обычным идентификатором клиента")
        except Exception:
            pass
        return import_subscription(url, timeout=timeout, proxy_url=proxy_url,
                                   minimal_metadata=False)
    try:
        return import_subscription(url, timeout=timeout)
    except requests.RequestException as direct_err:
        if not _looks_like_dpi_block(direct_err):
            raise
        if not local_proxy_port or not _probe_local_proxy(local_proxy_host, local_proxy_port):
            # No active tunnel to fall back through — surface the
            # original DPI error so the caller's "connect first" hint
            # makes sense to the user.
            raise
        proxy_url = f"http://{local_proxy_host}:{local_proxy_port}"
        # Let the proxied attempt's own exception escape unwrapped — if
        # it ALSO fails, that's more interesting than the DPI error we
        # already explained away.
        return import_subscription(url, timeout=timeout, proxy_url=proxy_url)
