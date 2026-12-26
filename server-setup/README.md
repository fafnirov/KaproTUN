# KaproTUN file mirror — server setup

Replace `mirror.example.org` in the examples with the hostname configured in the client.

The client fetches its engine and its own updates from
`https://mirror.example.org/files/`, falling back to upstream GitHub on any
failure. This directory holds everything needed to run that mirror.

**Why mirror at all?** The fallback is `github.com`, which is exactly what
gets DNS-blocked or throttled for a large share of our users. For them the
mirror is not an optimisation — it is the only working path. A dead mirror
does not look broken from a developer's machine, because the fallback
quietly succeeds there.

```
client (first launch / update)
  ├─ wants sing-box, WinTUN, or KaproTUN-Setup.exe
  ├─ tries  https://mirror.example.org/files/<asset>     ← this server
  └─ falls back to GitHub — unreachable for RU users
```

## What is served

Exactly four things, and nothing else:

| Asset | Upstream | Required? |
|---|---|---|
| `sing-box-<pin>-<platform>.zip` / `.tar.gz` (6 platforms) | `SagerNet/sing-box` | **yes** — no engine, no VPN |
| `wintun-<ver>.zip` | `wintun.net` | no — wintun.net isn't blocked in RU |
| `KaproTUN-Setup-v<ver>.exe` | our own release, asset `KaproTUN-Setup.exe` | **yes** — the auto-updater's only RU-reachable path |
| `KaproTUN-v<ver>.exe` | our own release, asset `KaproTUN.exe` | **yes** — what the installer downloads (since v4.1.3 it asks the mirror first) |

The geoip zone file is **not** mirrored: `geoip_ru.py` fetches ipdeny.com
directly and ipdeny is not blocked.

Disk usage: roughly 450 MB with three installers and three application
files retained.

Versions are **not** pinned in the sync script. It reads
`SINGBOX_PINNED_VERSION` and `WINTUN_FILENAME` straight out of
`kapro_tun/core/sing_box_installer.py` on `main`, so bumping the pin in a
commit is all it takes — the mirror follows on its next run and can never
drift from what the client actually requests.

---

## Fresh VPS? Use bootstrap.sh

`bootstrap.sh` does sections 1-4 in one pass: packages, a fail-closed
`default_server`, the vhost, the certificate, the sync script, the daily
timer and log rotation. It is idempotent and refuses rather than guesses
whenever it meets configuration it did not write.

```bash
scp -r server-setup root@<new-vps>:/tmp/
ssh root@<new-vps> 'bash /tmp/server-setup/bootstrap.sh'
```

**Point DNS at the new box first.** The client has the mirror hostname
compiled in (`KAPROTUN_MIRROR_BASE`), so the new server has to answer for
`mirror.example.org` itself — a different hostname would strand every client
already installed. bootstrap.sh checks this and refuses to run certbot if
the A record still points elsewhere, because the HTTP-01 challenge would
be answered by the old server.

Then verify from somewhere else, and only then retire the old box.

---

## Deployed on a box that already hosts other sites

That is what production actually is, so it is worth writing down. The mirror
runs alongside four unrelated sites, which rules out `bootstrap.sh`: that
script assumes an empty machine and installs a `default_server` that would
change how every other vhost answers an unmatched hostname.

The additive path instead:

1. Point the A records (`@` and `www`) at the box and wait for the
   authoritative nameserver to serve them — check the registrar's own NS, not
   a public resolver, or you will be reading a cache.
2. `tar czf` the nginx config first. There is no undo.
3. Record what the existing sites return, so "did I break anything" is a
   comparison and not a feeling.
4. Add ONE file to `sites-available` with only `server_name mirror.example.org
   www.mirror.example.org` and the `/files/` location. No `default_server`.
5. `nginx -t`, reload, re-check the other sites, then
   `certbot --nginx -d mirror.example.org -d www.mirror.example.org --redirect`.
6. Install the sync script and timer, run the first sync, and verify from
   somewhere else with `verify-mirror.sh`.

**The `default_server` hardening is still worth doing** — a box with no
default vhost answers an unknown hostname with whichever server block loads
first, including its certificate, which is exactly how the previous host
served KaproTUN clients a stranger's certificate for weeks. But on a machine
with live sites that is its own deliberate change, not a side effect of
standing up a mirror.

---

## 0. First: is the mirror even reachable?

Run this from a machine that is **not** the VPS. A local `curl` can
succeed while the public TLS path is broken:

```bash
./verify-mirror.sh
```

It checks the certificate (validity, hostname match, days to expiry) and
every asset the client will ask for. Exit code is non-zero on any problem,
so it can gate a cron job or CI.

### If it reports a hostname mismatch

The server is presenting a certificate issued for a different domain. That
means nginx never matched a `server_name mirror.example.org` block and fell
through to whatever `:443` block came first — typically another site on
the same box.

Diagnose:

```bash
sudo nginx -T | grep -n "server_name\|ssl_certificate\|listen 443"
```

Look for: is there still a block with `server_name mirror.example.org;`? Is it
`include`d? Does its certificate exist on disk?

Reissue or renew the certificate:

```bash
sudo certbot --nginx -d mirror.example.org
sudo certbot certificates          # confirm expiry and the domains covered
sudo nginx -t && sudo systemctl reload nginx
```

Then add the `default_server` block from `nginx.conf.example`. Without it
this failure mode is silent — any unmatched hostname borrows a neighbour's
certificate instead of being refused.

Re-run `./verify-mirror.sh` from outside the box to confirm.

---

## 1. nginx — serve `/files/` (manual path)

Paste the `location /files/` block from `nginx.conf.example` into the
existing `mirror.example.org` `:443` server block, and add the `default_server`
block alongside it. Then:

```bash
sudo mkdir -p /var/www/mirror.example.org/files
sudo chown -R www-data:www-data /var/www/mirror.example.org/files
sudo nginx -t && sudo systemctl reload nginx
```

## 2. Install the sync script

```bash
sudo install -m 755 sync-binaries.sh /usr/local/bin/kaprotun-sync
sudo /usr/local/bin/kaprotun-sync
```

It stages every download in a temp dir and only then renames each file
into the docroot, so nginx never serves a partially written file. A failed
download leaves the **previous** copy in place — a stale mirror still
serves clients; a truncated one does not. The script exits non-zero if any
required asset failed.

It refuses to mirror a sing-box 1.13.x pin: that line breaks the VLESS
data-path on Windows, and if a bad pin ever lands in a commit the mirror
should not amplify it.

## 3. Schedule it

systemd (preferred — `systemctl list-timers` shows the next run):

```bash
sudo install -m 644 kaprotun-mirror.service /etc/systemd/system/
sudo install -m 644 kaprotun-mirror.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kaprotun-mirror.timer
```

Check on it:

```bash
systemctl list-timers kaprotun-mirror
journalctl -u kaprotun-mirror -n 50
```

Or plain cron, if you'd rather:

```bash
sudo crontab -e
# 04:17 daily, log kept for the last run only
17 4 * * * /usr/local/bin/kaprotun-sync > /var/log/kaprotun-sync.log 2>&1
```

## 4. After every release

The timer picks up a new installer within a day on its own. To publish it
immediately:

```bash
sudo /usr/local/bin/kaprotun-sync && ./verify-mirror.sh
```

Worth doing as the last step of the release ritual — a release whose
installer isn't on the mirror is a release RU users can't update to.

---

## Logs

Access-log retention is deliberately short — see
[nginx-log-rotation.md](nginx-log-rotation.md).
