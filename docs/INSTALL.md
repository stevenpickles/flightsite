# Installing FlightSite

FlightSite runs as two Docker containers — a Python backend and an nginx frontend —
managed by a single `compose.yaml`. This guide takes a bare Raspberry Pi 4 or generic
Linux host to a working install.

Read [§2 Preflight](#2-preflight-checks) before you start. Two of those checks take
thirty seconds and between them account for most first-install failures.

- [1. What you need](#1-what-you-need)
- [2. Preflight checks](#2-preflight-checks)
- [3. Install Docker](#3-install-docker)
- [4. Create the data directory](#4-create-the-data-directory)
- [5. Get FlightSite and start it](#5-get-flightsite-and-start-it)
- [6. First-run setup](#6-first-run-setup)
- [7. Verify the install](#7-verify-the-install)
- [Feeders (optional)](#feeders)
- [SDR dongle resilience (optional)](#sdr-dongle-resilience)
- [8. Upgrading](#8-upgrading)
- [9. Troubleshooting](#9-troubleshooting)

---

## 1. What you need

| | Requirement |
|---|---|
| **Host** | Raspberry Pi 4 (4 GB or better) or any x86-64 Linux box |
| **OS** | A **64-bit** OS. Raspberry Pi OS (64-bit), Debian 12+, or Ubuntu 22.04+ |
| **Disk** | 8 GB free to start. The database then grows with traffic — measured at **~1.7 GB/year** for a typical suburban receiver (~1,500 sightings/day) and **~20 GB/year** at the design envelope (~18,000/day), so a busy site wants **128 GB or more, and realistically an SSD**. Allow room for backups and compaction too: an archive is about a fifth of the database, and `VACUUM` needs free space of twice its size. See [DATA_MODEL.md §9](DATA_MODEL.md) and [PERFORMANCE.md §7](PERFORMANCE.md) |
| **Docker** | Docker Engine 24+ with the Compose v2 plugin |
| **Decoder** | A running ADS-B decoder that serves `aircraft.json` over HTTP — readsb, dump1090-fa, or a tar1090 install |

FlightSite does **not** talk to an SDR dongle directly. It polls the JSON document
your existing decoder already publishes, so the decoder keeps working exactly as it
does today and FlightSite is purely additive. The decoder may run on the same host or
another machine on your LAN.

FlightSite has no login and is designed for a **trusted home network only**. Do not
port-forward it to the internet — see [SECURITY.md](SECURITY.md).

---

## 2. Preflight checks

### 2.1 Confirm your userland is 64-bit

This is the single most common install failure, and its error message does not point
at the cause. Run **both** commands:

```bash
uname -m                    # kernel architecture
dpkg --print-architecture   # userland architecture
```

You want them to agree:

| `uname -m` | `dpkg --print-architecture` | Verdict |
|---|---|---|
| `aarch64` | `arm64` | Good — a real 64-bit install |
| `x86_64` | `amd64` | Good |
| `aarch64` | **`armhf`** | **Mixed** — see below |
| `armv7l` | `armhf` | 32-bit only — not supported |

A **mixed** Pi runs a 64-bit kernel under a 32-bit userland. This is the default state
of a Raspberry Pi OS install that was upgraded in place from a 32-bit release, and it
is easy to have without knowing. Docker asks the registry for a 32-bit ARM image,
FlightSite publishes only `linux/amd64` and `linux/arm64`, and the pull fails with:

```
no matching manifest for linux/arm/v8 in the manifest list entries
```

**The fix, in order of preference:**

1. **Reinstall with a 64-bit OS.** This is the only configuration FlightSite is tested
   and performance-qualified on ([PERFORMANCE.md §5](PERFORMANCE.md)), and it is what
   a Pi 4 should be running anyway.
2. **Force the platform**, if reinstalling is not practical right now. The images
   themselves run fine — it is only image *selection* that is wrong. Set this in the
   shell, or in an `.env` file next to `compose.yaml`:

   ```bash
   export DOCKER_DEFAULT_PLATFORM=linux/arm64
   ```

   It must be set for every `docker compose` invocation, which is what makes the
   `.env` file the more reliable of the two. Alternatively, pin it per service in
   `compose.yaml`:

   ```yaml
   services:
     flightsite-backend:
       platform: linux/arm64
     flightsite-frontend:
       platform: linux/arm64
   ```

   A 32-bit userland with a 64-bit kernel can execute 64-bit containers, so this
   works. It is a workaround, not a supported configuration.

### 2.2 Check your libseccomp version

```bash
dpkg -l libseccomp2 | tail -1
```

Bullseye-era hosts ship a libseccomp that predates the system calls modern Python
builds use. Rather than letting an unrecognised call through, it kills the process
with `SIGSYS`. Anything from bookworm onward is new enough; on bullseye, the version
in `bullseye-backports` is. The symptom is distinctive and misleading — see
[§9.2](#92-backend-restarts-forever-exit-code-159-and-no-logs).

If your host is bookworm or newer (or any current Ubuntu), you can skip this.

### 2.3 Note your decoder's address and port

You will need this during setup. Two things to get right:

- **Use a LAN IP address, not a `.local` hostname.** `192.168.1.50`, not
  `piaware.local`. See [§9.5](#95-decoder-connection-test-fails-on-a-local-hostname).
- **Note which port the decoder's web UI is on.** It is very often 8080, which is why
  FlightSite publishes itself on 8090 by default.

---

## 3. Install Docker

Use Docker's official convenience script — distribution packages are frequently far
behind and some ship Compose v1, which this project does not support:

```bash
curl -fsSL https://get.docker.com | sudo sh
```

Then add yourself to the `docker` group so you do not need `sudo` for every command:

```bash
sudo usermod -aG docker "$USER"
```

**You must now log out and back in.** Group membership is established when your login
session starts, so the change does not apply to the shell you typed it in — including
an existing SSH session. Until you reconnect, every Docker command fails with:

```
permission denied while trying to connect to the Docker daemon socket
```

Reconnect and confirm both pieces work:

```bash
docker run --rm hello-world
docker compose version        # must report v2.x or newer
```

---

## 4. Create the data directory

Everything FlightSite persists — `config.yaml`, `secrets.yaml`, the SQLite database,
logs, and backups — lives under one directory, bind-mounted into the backend
container. Moving that directory plus your `compose.yaml` moves the whole
installation.

```bash
sudo mkdir -p /opt/flightsite/data
sudo chown 1000:1000 /opt/flightsite/data
```

The `chown` is required, not cosmetic. The backend container runs as **uid 1000**
(a non-root user, per [SECURITY.md §7](SECURITY.md)), and a bind mount keeps its host
ownership. A directory owned by root gives a container that cannot create its own
database — see [§9.6](#96-permission-denied-on-the-data-directory).

On most single-user Linux installs your own account is already uid 1000, so
`ls -ld /opt/flightsite/data` showing your username afterwards is expected and correct.
If your account is a different uid, `1000:1000` is still the right answer — it is the
container's uid that matters, not yours.

---

## 5. Get FlightSite and start it

FlightSite ships as prebuilt images; you only need the compose file.

```bash
cd /opt/flightsite          # created in step 4
sudo curl -fsSLO https://raw.githubusercontent.com/stevenpickles/flightsite/main/compose.yaml
```

Or clone the repository if you would rather have the docs and example config locally:

```bash
git clone https://github.com/stevenpickles/flightsite.git
cd flightsite
```

Then pull and start:

```bash
docker compose pull
docker compose up -d
```

Watch it come up:

```bash
docker compose ps            # both services should reach "healthy"
docker compose logs -f       # Ctrl-C to stop following
```

Open **`http://<host-ip>:8090/`** in a browser.

### About port 8090

FlightSite publishes on host port **8090**, not 8080. Decoder web UIs
(dump1090-fa, tar1090, readsb) conventionally own 8080, and FlightSite is usually
installed on the same machine as the decoder — defaulting to 8080 would collide with
the one service you are guaranteed to be running.

To use a different port, set `FLIGHTSITE_HOST_PORT`. There is no need to edit
`compose.yaml`:

```bash
FLIGHTSITE_HOST_PORT=9000 docker compose up -d
```

Or persist it in an `.env` file beside `compose.yaml`:

```
FLIGHTSITE_HOST_PORT=9000
```

Only the published host port changes. The frontend container always listens on 8080
internally, so the right-hand side of the mapping must stay `8080`.

### Trying it without a decoder

To see FlightSite working before you point it at real hardware, start it in demo
mode — a deterministic simulated receiver with about 110 aircraft, including
military, government, police, MLAT, non-positioned and emergency-squawk traffic:

```bash
FLIGHTSITE_DEMO=1 docker compose up -d
```

Demo mode needs no configuration and no decoder, and unlike a real install it starts
producing traffic immediately. Use a separate data directory if you do not want demo
data in your real database (see `FLIGHTSITE_HOST_DATA_DIR` in
[CONFIGURATION.md](CONFIGURATION.md)).

---

## 6. First-run setup

On first load FlightSite redirects you to the setup wizard at `/setup`. It collects
your site name and location, your decoder endpoint (with a live connection test),
units and timezone, aircraft metadata, alert templates and notification preference.

**Finishing the wizard is the whole of setup — no restart needed.** Saving starts the
decoder connection in the running backend and anchors distance and bearing at the
location you entered, so aircraft begin appearing on the Live Map within seconds. The
alert templates you chose are created on the same save.

If the map stays empty, the decoder endpoint is the thing to check rather than the
restart: the Health page (§7 below) reports the decoder connection state directly, and
the wizard's connection test is available again from **Settings → Decoder**.

Settings changed *later* are a different matter for two sections: the decoder endpoint
and the receiver location are read when ingestion starts, so changing either one after
setup does need a backend restart, and the Settings UI marks those sections **"Applies
on next restart"**. See
[CONFIGURATION.md](CONFIGURATION.md#which-settings-need-a-restart) for the full list
of which settings apply live and which wait for a restart.

---

## 7. Verify the install

Give it a minute after finishing the wizard, then check, in order:

1. **The Live Map** at `http://<host-ip>:8090/` shows aircraft.
2. **The Health page** at `http://<host-ip>:8090/health` — reachable from the
   Receiver and Settings pages via the stethoscope icon. This is the place to
   diagnose an install; it shows decoder connection state, time since the last
   aircraft update, ingestion counts, database size and integrity, free disk space,
   backend uptime and version, metadata dataset ages, WebSocket clients, and a list
   of recent errors. **You should not need to SSH into the box to find out whether
   FlightSite is healthy.**
3. From a shell, if you prefer:

   ```bash
   curl -fsS http://localhost:8090/api/v1/health
   ```

   ```json
   {"status":"ok","version":"0.1.0","uptime_s":42.1,
    "counters":{"ingestion_failures":0,"db_errors":0,"enrichment_failures":0,
                "ws_disconnects":0,"live_events_dropped":0},"demo":false}
   ```

A healthy install shows `"status":"ok"` with `ingestion_failures` staying flat over
time. A climbing `ingestion_failures` means FlightSite cannot reach the decoder — go
to the Health page's Decoder card for the specific error.

---

## Feeders

Optional (slice 077). If this host also runs feeders for FlightAware, FlightRadar24,
ADS-B Exchange, OpenSky or AeroDataBox, the **Feeders** page (Receiver → Feeders) shows
their status once you add them under Settings → Feeders. Nothing here is needed for the
rest of FlightSite. The full key reference is in
[CONFIGURATION.md](CONFIGURATION.md#feeders--feeder-status-monitoring); the design and
its trade-offs are in [ADR-0017](adr/0017-feeder-status-sources.md).

### Let the backend reach the feeders on this host

The backend polls each feeder's status page from **inside its container**, where
`localhost` is the container itself. Map the Docker host to a name the container can
use by adding `extra_hosts` to the `flightsite-backend` service in `compose.yaml`:

```yaml
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

Then configure each entry's `url` with that name — for example
`http://host.docker.internal:8081/status.json` for piaware,
`http://host.docker.internal:8754/monitor.json` for fr24feed, and
`http://host.docker.internal:8080/` for readsb/ultrafeeder. A feeder on another
machine is reached by its LAN address as usual.

Two things catch people out:

- **piaware's `status.json` lives at `:8081/status.json`, outside `/skyaware/`.** If
  you only ever open SkyAware at `/skyaware/`, the status document is still at the
  root of port 8081.
- **Reverse proxies.** `url` is fetched by the backend, so it should be the direct LAN
  address, not a URL behind your reverse proxy (which may require auth, rewrite paths,
  or not serve `/status.json` at all). `web_url` and the local-page links are opened by
  *your browser*, so those are the ones to point at your proxy hostnames
  (`https://adsb.example.com/…`) if that is how you reach them.

### The Docker socket (opt-in)

OpenSky, and ADS-B out on the ultrafeeder connectors (ADS-B Exchange, AeroDataBox),
report their state only in their container logs. To show those, FlightSite needs
read access to the Docker socket. **Read [SECURITY.md §10](SECURITY.md#the-docker-socket-feeder-monitoring-opt-in)
first: access to the socket is root-equivalent on most hosts, even mounted read-only.**
Without it, those rows read `unknown` — everything else on the page still works.

1. Find the socket's group id on the host:

   ```bash
   stat -c '%g' /var/run/docker.sock      # e.g. 994
   ```

2. Uncomment the two socket lines in `compose.yaml` under `flightsite-backend`, with
   your gid:

   ```yaml
       volumes:
         - ${FLIGHTSITE_HOST_DATA_DIR:-/opt/flightsite/data}:/opt/flightsite/data
         - /var/run/docker.sock:/var/run/docker.sock:ro
       group_add: ["994"]
   ```

   The backend runs as uid 1000; `group_add` is what lets it open the socket.

3. `docker compose up -d`, then set **Docker socket** to `/var/run/docker.sock` in
   Settings → Feeders (or `feeders.docker_socket` in `config.yaml`). It applies on
   save. The Health page's Feeders card reports the socket as `available`, `unset` or
   `unreachable`.

Per-network **stats links** are secrets: paste each full URL into the stats-URL field
of its entry in Settings → Feeders (or `feeders.stats_urls` in `secrets.yaml`). They
are never shown back, only linked through FlightSite.

---

## SDR dongle resilience

Optional (slice 103), and about your **decoder stack**, not FlightSite. When an RTL-SDR
dongle drops off the USB bus and comes back (`usb … error -71` in `dmesg`), it gets a
new device number. With the common `devices: - /dev/bus/usb:/dev/bus/usb` line,
ultrafeeder never sees the new node and decodes nothing until someone restarts it —
FlightSite shows the receiver offline and raises `decoder_down`, but cannot fix it. The
full manual is [`deploy/sdr-watchdog/README.md`](../deploy/sdr-watchdog/README.md),
which starts with the hardware causes worth fixing first; the decision is
[ADR-0018](adr/0018-host-sdr-watchdog.md).

**1. Apply ultrafeeder's hot-plug configuration (recommended).** Merge
[`deploy/sdr-watchdog/compose.ultrafeeder.example.yaml`](../deploy/sdr-watchdog/compose.ultrafeeder.example.yaml)
into the `ultrafeeder` service of your decoder stack's compose file: remove the
`devices:` block, add the `device_cgroup_rules` line and the `/dev/bus/usb` volume. Read
[SECURITY.md §11](SECURITY.md#11-host-side-sdr-watchdog-and-usb-hot-plug-optional)
first: the rule lets the container open any USB device on the host. Then recreate the
container (`restart` is not enough) and check it:

```bash
cd /opt/adsb                       # wherever your decoder stack's compose file lives
docker compose config --quiet && docker compose up -d ultrafeeder
docker exec ultrafeeder ls /dev/bus/usb/*    # matches `ls /dev/bus/usb/*` on the host
```

**With the bias tee (`READSB_ENABLE_BIASTEE`), step 1 alone is not enough.**
ultrafeeder switches the bias tee — the power for an LNA on the coax — on only when the
container starts. A replug that cuts the dongle's power switches it off, and with
hot-plug readsb reopens the dongle without a container restart: it processes samples
but decodes almost nothing until someone restarts ultrafeeder. Install the watchdog
(step 2): by default it restarts the decoder once after every dongle reappearance.

**2. Optionally install the watchdog.** A small root systemd service on the host that
restarts the decoder container if it stops processing samples while the dongle is
present, and once after the dongle reappears — the backstop for the cases step 1
cannot cover. It needs `/usr/bin/python3`
3.11+ (Debian 12 / Raspberry Pi OS bookworm or newer) and installs nothing from PyPI.
Install it from a **tagged checkout** of the release you run:

```bash
git clone --depth 1 --branch vX.Y.Z https://github.com/stevenpickles/flightsite
sudo flightsite/deploy/sdr-watchdog/install.sh --dry-run    # preview, changes nothing
sudo flightsite/deploy/sdr-watchdog/install.sh
journalctl -u flightsite-sdr-watchdog -n 20                 # event=start, event=config
```

The defaults fit a stock ultrafeeder stack; settings live in
`/etc/flightsite/sdr-watchdog.env`. The installer probes the decoder's `stats.json`
once and stops if it cannot read it (`--force` overrides): if the ultrafeeder web UI
is not on host port 8080, set `SDRWD_STATS_URL` in that file first. Stop it (`sudo systemctl stop
flightsite-sdr-watchdog`) while you work on the decoder stack or the dongle.

**3. Optionally show it on the Health page.** FlightSite's Health page has an *SDR
watchdog* card (slice 107). Without further setup it reads **Not installed** — the
FlightSite containers cannot see the host's `/run`. To let the backend read the
watchdog's `status.json`, uncomment this line under `flightsite-backend` → `volumes`
in FlightSite's `compose.yaml` and recreate the backend:

```yaml
      - /run/flightsite-sdr-watchdog:/run/flightsite-sdr-watchdog:ro
```

```bash
cd /opt/flightsite && docker compose up -d flightsite-backend
```

Mount the **directory**, read-only, never the file itself: the watchdog replaces
`status.json` on every tick, and a single-file mount keeps showing the first copy.

Keep the short `host:container:ro` form shown above. `/run` is a tmpfs that is emptied
on every boot, and at boot Docker usually starts the backend before systemd starts the
watchdog and creates its directory. The short form lets Docker create the missing
directory, and the watchdog then adopts it when it starts. The long form
(`type: bind`) refuses a missing source, so the backend would fail to start after
every reboot. Recreating the directory at each boot is harmless.

The file holds no secrets, and FlightSite publishes only an allowlisted subset of it
(no device paths). Leave the line commented on a host without the watchdog: Docker
would create an empty `/run/flightsite-sdr-watchdog` there, which is harmless but
pointless.

If you uninstall and reinstall the watchdog while FlightSite runs, the uninstall
deletes the directory and the reinstall creates a new one. Run
`docker compose restart flightsite-backend` so the mount points at the new directory.

The card reads **Not reporting** while the watchdog is stopped for maintenance, and
**Not armed** while a watchdog that reports arming has not yet seen the decoder live.

---

## 8. Upgrading

```bash
cd /opt/flightsite
docker compose pull
docker compose up -d
```

Database migrations run automatically at startup. Take a backup first if you are
upgrading across more than a patch release —
see [BACKUP.md](BACKUP.md#before-upgrading).

### 8.1 The upgrade that removes the false rarity alerts (rev 0021)

Builds before the fix for issue #360 recorded a "First-ever aircraft" and a "Locally
rare aircraft" match for almost every sighting. The first start of a build that
contains migration 0021 deletes those matches permanently, along with their
activity-feed entries and sighting-timeline events, and recomputes each sighting's
alert severity. [DATA_MODEL.md §4.3.1](DATA_MODEL.md#431-purge-of-the-false-rarity-matches-rev-0021-slice-126)
says exactly what is deleted.

**Before you start:**

- **Take a backup on the old version.** The migration cannot be undone except from a
  backup. Run `docker compose exec -T flightsite-backend flightsite-backup create`
  *before* you pull the new images.
- **Check the free disk space.** The migration is one transaction, so SQLite keeps
  every page it changes in the `-wal` file until the commit. It also writes a
  temporary table of the matches it is working on. Have free space of about the
  database's own size in `/opt/flightsite/data`. As an estimate, a 1.3 GB database
  needs 0.6 to 0.8 GB of WAL plus about 100 MB of temporary table.
- **Expect a slow first start.** The migration takes about a minute on a desktop. On
  a Pi with a few months of history, estimate 3 to 5 minutes. Then, on the same
  start, every day of the analytics rollups is rebuilt so that the "interesting"
  counts match. Estimate another 30 to 60 s on a Pi. The backend does not answer its
  health check until both have finished.

**Start the backend on its own first:**

```bash
cd /opt/flightsite
docker compose pull
docker compose up -d flightsite-backend      # does not wait for the health check
docker compose logs -f flightsite-backend    # optional: watch the migration
until docker compose exec -T flightsite-backend python -c \
  "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=3)" \
  2>/dev/null; do sleep 10; done
if docker compose exec -T flightsite-backend python -c \
  "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/api/v1/ready', timeout=3)" \
  2>/dev/null; then
  docker compose up -d                       # now starts the frontend too
  echo "READY: upgrade complete."
else
  echo "NOT READY: the migration or the integrity check failed. Do not start the frontend."
fi
```

Run the `/ready` check once, after the loop. The backend migrates before it starts
listening, so while the migration runs, requests get "connection refused" and the loop
keeps waiting. Once the backend listens, `/api/v1/health` answers whether or not the
migration succeeded, because a failed migration does not abort startup. So the loop
ending does not mean the upgrade worked. `/api/v1/ready` answers 200 when the database
is ready. It answers 503 after a failed migration or a failed integrity check. `urlopen`
then raises `HTTPError`, so python exits non-zero and the block does not start the
frontend. In that case read the backend log for the error. After a failed migration
the database is unchanged, because a failed 0021 rolls back whole, so restoring the
backup you took before the upgrade (see [BACKUP.md](BACKUP.md#before-upgrading)) is a
precaution. After a failed integrity check the migration may already have committed:
restore the backup.

In the logs, `Found N false rarity alert matches` marks the start of the purge.
`Purged N false rarity alert matches on M sightings` means the purge has finished.
The commit, the integrity check and the analytics rebuild follow. The loop ends when
the backend answers. The upgrade is complete only when the `/ready` check above
prints `READY`.

**Why not a plain `docker compose up -d`:** the backend's health check
(`start_period` 15 s, `interval` 30 s, `retries` 3) marks the container unhealthy
roughly 75 to 105 s into a start that is still migrating. The frontend has
`depends_on: condition: service_healthy`, so `docker compose up -d` stops with an
error and leaves the frontend down. Nothing restarts the backend because of this:
`restart: unless-stopped` does not restart a container for being unhealthy, so the
migration carries on. Even if the container is killed, nothing is half-done. The
migration is one transaction, so a kill rolls all of it back, and the next start
runs it again from the beginning.

**Afterwards (optional):**

- **Get the space back.** Deleted rows leave free pages in the database file. To
  return them to the filesystem, stop the stack and run `VACUUM` on the database.
  This is optional, because SQLite reuses the free pages either way.
- **The WAL file stays large.** The `-wal` file keeps its high-water size until a
  truncating checkpoint. The hourly database maintenance does one once the file is
  over its size threshold. So does a clean shutdown, when the last connection closes.

---

## 9. Troubleshooting

### 9.1 `no matching manifest for linux/arm/v8`

Your userland is 32-bit. See [§2.1](#21-confirm-your-userland-is-64-bit).

### 9.2 Backend restarts forever, exit code 159, and no logs

The signature is unmistakable once you know it:

```bash
docker compose ps        # flightsite-backend: Restarting (159)
docker compose logs flightsite-backend    # empty, or a truncated startup line
```

Exit 159 is `128 + 31` — **SIGSYS**, "bad system call". The container is killed by the
kernel's seccomp filter before Python can write anything, which is why the logs are
empty. Your host's libseccomp is too old to recognise system calls the runtime uses,
so it denies them instead of allowing them through.

Confirm:

```bash
dpkg -l libseccomp2 | tail -1
```

**Preferred fix — upgrade libseccomp2** (on bullseye, from backports):

```bash
echo 'deb http://deb.debian.org/debian bullseye-backports main' \
  | sudo tee /etc/apt/sources.list.d/backports.list
sudo apt update
sudo apt install -t bullseye-backports libseccomp2
docker compose up -d
```

**Fallback — disable seccomp for the backend.** Add to `compose.yaml`:

```yaml
services:
  flightsite-backend:
    security_opt:
      - seccomp=unconfined
```

Understand the tradeoff: this removes the seccomp sandbox from that container
entirely, so a compromised backend process faces one fewer barrier to the host
kernel. On a trusted LAN appliance that is a defensible risk, but it is strictly
worse than upgrading the library, and it is a permanent change to a file you own.
Prefer the upgrade; use this only when you cannot.

The real fix is a supported 64-bit OS — bookworm and later ship a new enough
libseccomp and this never arises.

### 9.3 `port is already allocated` / `address already in use`

Something else owns the port. Find it:

```bash
sudo ss -lptn 'sport = :8090'
```

Then publish FlightSite somewhere else:

```bash
FLIGHTSITE_HOST_PORT=9000 docker compose up -d
```

If you are upgrading from a build that defaulted to 8080, this is most likely your
decoder's own web UI — that collision is exactly why the default moved to 8090.

### 9.4 `permission denied while trying to connect to the Docker daemon socket`

You are not in the `docker` group *in this session*. Log out and back in; see
[§3](#3-install-docker). `newgrp docker` works as a stopgap for the current shell.

### 9.5 Decoder connection test fails on a `.local` hostname

`.local` names are resolved by mDNS, and the backend container's resolver does not do
mDNS — the base image has no Avahi client. A name that resolves perfectly from your
laptop and from the Pi's own shell will fail from inside the container. The
connection test reports:

```
unreachable — could not reach http://piaware.local:8080/data/aircraft.json:
[Errno -2] Name or service not known
```

"Name or service not known" is the giveaway: this is a name-resolution failure, not a
network or firewall problem.

**Use a LAN IP address instead:** `192.168.1.50`, not `piaware.local`. Give the
decoder a DHCP reservation so the address is stable.

If the decoder runs in another container on the same host, you can instead put both
on a shared Docker network and use its *service name* — Docker's embedded DNS
resolves that inside the network, and it survives IP changes.

Note that `127.0.0.1` in the decoder settings means *inside the backend container*,
not the host. Even for a decoder on the same machine, use the host's LAN IP.

### 9.6 Permission denied on the data directory

Symptoms are a backend that will not start, with a permission error on
`/opt/flightsite/data` or the SQLite file in `docker compose logs flightsite-backend`.

```bash
ls -ld /opt/flightsite/data
sudo chown -R 1000:1000 /opt/flightsite/data
docker compose up -d
```

The container runs as uid 1000 and cannot change ownership of a host bind mount.

### 9.7 The map is blank but aircraft are listed

Basemap tiles come from a third-party provider over the internet; aircraft data does
not. If the map is dark but the aircraft list and counts are populated, FlightSite is
working and tile fetching is not — check the host's internet access, or pick a
different basemap in Settings. Coverage of what leaves your network is in
[SECURITY.md §10](SECURITY.md).

### 9.8 Still stuck

Check the **Health page** first (`/health`) — recent ingestion, database, enrichment
and WebSocket errors are listed there with timestamps. If the backend is unreachable
entirely, that page cannot help, and the logs are next:

```bash
docker compose logs --tail 200 flightsite-backend
```

Logs are also written to `<data-dir>/logs/flightsite.log` and survive a restart.
