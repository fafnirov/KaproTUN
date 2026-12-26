"""Linux: ручная маршрутизация TUN в обход сломанного sing-box auto_route.

На свежих ядрах (проверено: Linux 7.0 / Ubuntu 26.04) sing-box `auto_route`
падает с «add route 0: invalid argument» — его netlink-вызовы несовместимы с
изменениями ядра, и это воспроизводится на ВСЕХ версиях sing-box (1.11–1.13).
При этом само TUN-устройство поднимается, а системная iproute2 маршруты
добавляет нормально. Поэтому на Linux мы запускаем sing-box с
`auto_route=False` и руками реплицируем то, что делал бы auto_route:

  • policy-route: весь трафик → таблица 2022 → `default dev KaproTun`;
  • fwmark-исключение: собственный egress sing-box (он помечен
    `route.default_mark=1`) уходит мимо TUN через основную таблицу — иначе
    соединение к VPN-серверу зациклилось бы обратно в туннель;
  • systemd-resolved: DNS вешается на TUN (`resolvectl dns/default-route`),
    чтобы getaddrinfo резолвил через туннель (sing-box hijack-dns ловит :53).

Для локального TUN глобальный IP forwarding не меняем. `teardown()` возвращает систему как было.
Только Linux: на Windows/macOS auto_route работает, модуль не задействуется.
"""
from __future__ import annotations

import subprocess
import sys
import time

TABLE = "2022"
TUN_DEVICE = "KaproTun"
MARK = "0x1"
RULE_MARK_PRIORITY = "8999"   # egress sing-box (по fwmark) — в main, мимо TUN
RULE_TUN_PRIORITY = "9000"    # весь остальной трафик — в таблицу TUN
# Любой адрес в TUN-подсети: systemd-resolved отправит DNS через KaproTun, а
# sing-box hijack-dns перехватит :53 независимо от адреса назначения.
TUN_DNS_TARGET = "10.255.0.1"
# На Linux TUN только IPv4 (см. sing_box_config), поэтому глобальный IPv6 шёл бы
# мимо туннеля через реальный интерфейс. Маршрут `unreachable` на весь
# global-unicast закрывает это: приложение сразу получает отказ и переходит на
# IPv4. Локальная сеть (fe80::/10, ULA, on-link /64) точнее этого маршрута и
# продолжает работать.
IPV6_GLOBAL_UNICAST = "2000::/3"


def applies() -> bool:
    """True только на Linux — единственная платформа, где auto_route ломается и
    нужен ручной обход."""
    return sys.platform.startswith("linux")


def _run(args: list[str]) -> int:
    """Тихо выполнить команду, вернуть код возврата (-1 при сбое запуска)."""
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=10).returncode
    except (OSError, subprocess.SubprocessError):
        return -1


def _require(args: list[str]) -> None:
    if _run(args) != 0:
        raise RuntimeError("Linux TUN: " + " ".join(args))


def setup() -> None:
    """Fail closed if the proxy is alive but system routing did not come up."""
    if not applies():
        return
    teardown()
    try:
        # Popen returns before sing-box has necessarily created the interface.
        deadline = time.monotonic() + 4
        while _run(["ip", "link", "show", "dev", TUN_DEVICE]):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Linux TUN: {TUN_DEVICE} unavailable")
            time.sleep(0.1)
        _require(["ip", "route", "add", "default", "dev", TUN_DEVICE, "table", TABLE])
        _require(["ip", "rule", "add", "fwmark", MARK, "lookup", "main",
                  "priority", RULE_MARK_PRIORITY])
        _require(["ip", "-6", "route", "add", "unreachable", IPV6_GLOBAL_UNICAST])
        _require(["resolvectl", "dns", TUN_DEVICE, TUN_DNS_TARGET])
        _require(["resolvectl", "default-route", TUN_DEVICE, "yes"])
        _require(["ip", "rule", "add", "from", "all", "lookup", TABLE,
                  "priority", RULE_TUN_PRIORITY])
        _run(["resolvectl", "flush-caches"])
    except RuntimeError:
        teardown()
        raise


def teardown() -> None:
    """Match our routes and rules rather than flushing an entire routing table."""
    if not applies():
        return
    _run(["ip", "rule", "del", "from", "all", "lookup", TABLE, "priority", RULE_TUN_PRIORITY])
    _run(["ip", "rule", "del", "fwmark", MARK, "lookup", "main", "priority", RULE_MARK_PRIORITY])
    _run(["ip", "route", "del", "default", "dev", TUN_DEVICE, "table", TABLE])
    _run(["ip", "-6", "route", "del", "unreachable", IPV6_GLOBAL_UNICAST])
    _run(["resolvectl", "revert", TUN_DEVICE])
    _run(["resolvectl", "flush-caches"])
