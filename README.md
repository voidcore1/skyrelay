# SkyRelay

**An open-source bridge between MAVLink drones and DDS: one versioned data
model for several vehicles at once, independent of the autopilot, and measured
rather than claimed.**

The product is a contract: the IDL data model, the QoS profiles and the
benchmark method. The bridge, the gateway and the web station are reference
implementations of it.

![The live station: four simulated PX4 vehicles on the offline map, all connected](docs/demo/live-station.png)

*The station with the [quickstart](#quickstart) stack running on one machine:
four PX4 SIH vehicles in Docker, the bridge and the gateway, captured with
headless Chrome at 1440×900. The pose-age HUD at the bottom is the browser's
indicative view; the measured number is in [Benchmark](#benchmark).*

## Status

**`v0.1.0-preview` — INSECURE PREVIEW.** There is no security yet: no
DDS-Security, no MAVLink signing, no TLS or authentication at the gateway. The
gateway listens on loopback only, and the station shows an INSECURE PREVIEW
banner, which cannot be closed, whenever it talks to a gateway. DDS sends and
advertises only on loopback, but Cyclone DDS binds its receive sockets to
every interface, so another host that can reach UDP 17910–18039 (domain 42)
could inject DDS traffic, such as a fake pose or link state. The bridge's
MAVLink ports (UDP 14540–14543) also listen on every interface so the
simulation containers can reach them, and MAVLink is unsigned. Block those
ports to other hosts with a host firewall, or run on a machine and network you
trust, and do not expose it. None of this security has a date yet (see
[Roadmap](#roadmap)).

What works today, telemetry only:

- **Simulation:** four PX4 v1.17 SIH quadrotors in Docker, one container each.
- **`skyrelay-bridge`:** MAVLink 2 into five DDS topics, one session
  per vehicle, a link monitor (connected, degraded, lost, recovering) and a
  clean re-setup when a vehicle reboots. Towards the vehicles it sends only
  its heartbeat, message-rate requests and a request for `AUTOPILOT_VERSION`;
  there are no operator commands yet.
- **Contract:** IDL v1 telemetry types, with JSON converters, TypeScript types
  and a field table generated from the IDL.
- **`skyrelay-gateway`:** serves the station and the offline map, and streams
  telemetry to browsers as JSON over a WebSocket. It listens on loopback only
  and refuses foreign `Host` and `Origin` headers.
- **Web station:** offline map, fleet panel with link states, and a pose-age
  HUD. A standalone demo with synthetic data needs nothing else.
- **Benchmark:** `skyrelay-bench-probe` and `bench/run.sh`, with a p99 gate.
- **CI:** builds, unit and integration tests on Ubuntu 24.04 (GCC 13) and
  26.04 (GCC 15), a licence check on every C++ dependency installed through
  vcpkg, and a nightly end-to-end simulation benchmark.

Only PX4 has been tested, over UDP.

On `main` since that release, and not in it: TCP and serial links for the
bridge, tested against local sockets and pseudo-terminals and not with a
vehicle, and the groundwork for commands and missions (types, validation, and
the retry and acknowledgement logic). The bridge does not use that groundwork
yet, so nothing can command a vehicle. The [changelog](CHANGELOG.md) has the
details.

## Why

Drones speak MAVLink. Larger systems (control stations, mission software,
analytics) increasingly speak DDS. Every maintained route from a drone onto DDS
belongs to one autopilot (PX4's uXRCE-DDS, ArduPilot's AP_DDS) and exposes that
autopilot's internal messages. The tools that work with any autopilot either
need ROS, serve one vehicle at a time, or forward raw frames without a typed
data model. And nobody publishes multi-vehicle latency numbers that someone
else can reproduce.

SkyRelay aims at that gap: one bridge, one versioned data model, PX4 and
ArduPilot alike, several vehicles at once, and every number backed by a
benchmark you can rerun. The evidence is in the
[landscape research](docs/research/landscape-2026-11.md).

## Architecture

```
  sim/sih-px4-4             4 × PX4 v1.17 SIH, one container each
        │  MAVLink 2 over UDP, host ports 14540–14543
        ▼
  skyrelay-bridge           one session per vehicle, link monitor
        │  DDS: skyrelay/v1/* topics, domain 42, sent on loopback
        ├──────────────────────────────┐
        ▼                              ▼
  skyrelay-gateway          skyrelay-bench-probe
        │  HTTP + WebSocket (JSON)     │  pose.csv → bench/report/latency.py
        │  127.0.0.1:8080              ▼
        ▼                       p50 / p95 / p99, gate p99 ≤ 100 ms
  web station (browser)
```

The gateway is just another DDS participant, which keeps the bridge small and
shows that any third-party DDS application can consume the contract. What comes
next is in [the chaos lab design](docs/design/2026-12-24-chaos-lab-design.md).

## Quickstart

### Prerequisites

- Linux on x86_64.
- Docker Engine with the Compose plugin, and permission to use it. The first
  start builds PX4 from source, which needs about 10 GB of disk and some
  minutes.
- GCC 13 or newer, CMake 4.2 or newer, Ninja, and what vcpkg needs (git, curl,
  zip, unzip, tar, pkg-config).
- [vcpkg](https://github.com/microsoft/vcpkg), cloned and bootstrapped, with
  `VCPKG_ROOT` pointing at it. `vcpkg.json` pins the baseline. The first
  configure builds every dependency once, which takes a while.
- Node.js 24 with npm, and Python 3.12 or newer.

### Run it

From the repository root:

1. Fetch the offline map region into `data/`. After this the station needs no
   internet. The tiles come from a Protomaps daily build, and those are kept
   for only about two months; if the pinned one is gone, pick a newer date
   with `PROTOMAPS_BUILD=YYYYMMDD tools/maps/fetch-region.sh`.

   ```sh
   tools/maps/fetch-region.sh
   ```

2. Build the bridge, gateway and probe, then the station.

   ```sh
   cmake --preset dev
   cmake --build --preset dev
   (cd web/station && npm ci && npm run build)
   ```

3. Start the four simulated vehicles.

   ```sh
   docker compose -f sim/sih-px4-4/compose.yaml up -d
   ```

4. Start the bridge in its own terminal.

   ```sh
   build/dev/apps/bridge/skyrelay-bridge --config config/bridge.sih-px4-4.yaml
   ```

   The configuration gives each vehicle an id, a UDP link and, with `sysid`,
   the MAVLink system id it must use; a vehicle without `sysid` locks to the
   first autopilot heartbeat on its port. The accepted keys are listed in
   `apps/bridge/src/config.hpp`.

5. Start the gateway in another terminal.

   ```sh
   build/dev/apps/gateway/skyrelay-gateway --listen 127.0.0.1:8080 \
       --web-root web/station/dist --data-dir data
   ```

6. Open <http://127.0.0.1:8080/>. The four vehicles appear on the map and in
   the fleet panel within a few seconds.

`curl -s http://127.0.0.1:8080/healthz` prints `ok` while the gateway is up. To
stop, press Ctrl-C in the gateway and bridge terminals, then run
`docker compose -f sim/sih-px4-4/compose.yaml down`.

If no vehicle shows up, stop the bridge and run
`python3 sim/check_heartbeats.py --ports 14540-14543 --timeout 90` to see
whether the simulation is sending; [sim/README.md](sim/README.md) has the
details. For working on the station with Vite's dev server, see
[docs/gateway-protocol.md](docs/gateway-protocol.md).

DDS sends and advertises only on loopback unless the bridge is started with
`--insecure-allow-network`, which lets it use every interface, still without
any security. The flag has to be given to every SkyRelay process on the host,
the gateway and `skyrelay-bench-probe` included: a participant on loopback and
one on the network do not discover each other, so a gateway without it shows
no vehicles.

## Quick look without the simulation

The station has a standalone demo that runs entirely in the browser. **All of
its data is synthetic:** three made-up PX4 vehicles on a schematic map, a few
fixed pose-age samples, and a scripted 12 s link replay in which vehicle 01
degrades at 3 s, loses its link at 5 s, starts recovering at 8 s and
reconnects at 10 s. A worse link shows as fewer pose samples, not older ones.
No gateway, simulator or vehicle is involved, and none of its numbers are
measurements.

```sh
cd web/station
npm ci
npm run build
npm run preview -- --host 127.0.0.1 --port 4173 --strictPort
```

Open <http://127.0.0.1:4173/?demo=1>.

![The standalone demo: three synthetic PX4 vehicles on a schematic map, labelled synthetic](docs/demo/standalone-dashboard.png)

## Benchmark

The M1 clean profile measured an overall **p99 of 0.260 ms** (p50 0.118 ms,
p95 0.203 ms, 4658 samples) from bridge decode to the DDS consumer. That is
one 60 s run on one host, with four simulated vehicles, no link impairment
and DDS over loopback. It covers only that segment: the vehicle, the link, the
gateway and the browser are left out, so it is the cost the bridge and DDS add,
not an end-to-end latency. Measuring from the vehicle side is not built yet. Full
report:
[M1 clean, 2026-11-23](docs/benchmarks/2026-11-23-m1-clean.md).

To reproduce it, stop the quickstart stack first (bridge, gateway and
`docker compose … down`), because the benchmark starts its own simulation and
bridge on the same UDP ports. It needs Docker and the build from step 2 above:

```sh
bench/run.sh m1-clean
```

It starts the simulation, the bridge and the probe, records `pose` for 60 s,
writes the report to `bench/results/`, tears everything down, and exits
non-zero if the p99 is over 100 ms. CI runs the same scenario every night; see
[docs/benchmarks](docs/benchmarks/README.md).

## Data contract

- [docs/contract.md](docs/contract.md): the five M1 topics, the common
  header, `valid_mask`, QoS profiles and publish rates.
- [idl/skyrelay/v1/types.idl](idl/skyrelay/v1/types.idl): the types
  themselves. Where the docs and the IDL disagree, the IDL is right.
- [docs/contract/v1-fields.md](docs/contract/v1-fields.md): every field with
  its unit and `valid_mask` bit, generated from the IDL.
- [docs/gateway-protocol.md](docs/gateway-protocol.md): the gateway's HTTP
  routes and the JSON it streams to browsers.

## Roadmap

SkyRelay is becoming the base for a chaos lab: it breaks things on purpose
around my own simulated drones, and checks by itself whether the drone stayed
safe and whether the operator was told the truth. None of the steps below is
built yet.

| Step | Delivers |
|---|---|
| 1. First verdict | One simulated drone loses its link in flight, and one rule gives an automatic pass or fail |
| 2. Late data | Slowly delayed data and a run with no fault, then a fix with a before and an after |
| 3. A second ground station | The same late-data test on a station that is not mine |
| 4. More drones | One of four is broken, and the other three must not be affected |
| 5. Bridge crash and a second sender | The bridge is killed in flight, and a stranger fakes a drone's position |
| 6. SkyRelay flies | Take off, land and return home from the browser, then attacks on those commands |

Parked, with no date: the ArduPilot adapter, DDS-Security, MAVLink signing,
gateway TLS and login, recording and replay, video with KLV, and the signed
offline release. Until there is security, releases are tagged `v0.x.0-preview`.
Details are in
[the design, §13](docs/design/2026-12-24-chaos-lab-design.md#13-steps).

## Docs

- [Chaos lab design](docs/design/2026-12-24-chaos-lab-design.md), the current one
- [First system design](docs/design/archive/2026-11-23-skyrelay-design.md),
  archived
- [Architecture decision records](docs/adr/)
- [Data contract](docs/contract.md) and [field table](docs/contract/v1-fields.md)
- [Gateway protocol](docs/gateway-protocol.md)
- [Benchmarks](docs/benchmarks/README.md)
- [Simulation](sim/README.md)
- [Code generation](tools/codegen/README.md)
- [Landscape research (Nov 2026)](docs/research/landscape-2026-11.md)
- [Changelog](CHANGELOG.md)

## Licence

[Apache-2.0](LICENSE). Everything linked into the SkyRelay binaries is under a
permissive licence: the C++ dependencies installed through vcpkg, and the
vendored MAVLink C headers (MIT, see `third_party/mavlink/NOTICE`). CI fails if
any port installed through vcpkg is under the GPL or AGPL
(`tools/check_licenses.py`). The vendored headers and the web station's npm
packages are not part of that check.
