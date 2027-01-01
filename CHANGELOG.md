# Changelog

All notable changes to SkyRelay are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Releases before
security lands carry a `-preview` suffix.

## [Unreleased]

Still telemetry only. The command and mission code below is a library with unit
tests; the bridge, gateway and station do not use it yet.

### Added

- **Links:** the bridge also takes `tcp://ip:port` and
  `serial:///dev/path:baud`, with reconnect and backoff. Tested against local
  sockets and pseudo-terminals, not with a vehicle.
- **Data contract:** IDL v1 command, command status and mission types, their
  QoS profiles and the command partitions. The contract version is
  `1.0.0-preview.2`. Fields every supported autopilot has to supply are marked
  `core`.
- **Commands and missions:** request validation, a command client with retries,
  deadlines and one final status per request, and a mission client for upload
  and clear.
- **Code generation:** bounded sequences, 64-bit ids as decimal strings, and
  JSON parsing as well as writing.
- **Decision records:** ADR-0007 to ADR-0011.
- **Design:** the chaos lab design, which sets the direction from here on.

### Changed

- The first system design is archived, and the roadmap follows the new one.
  Security, video, ArduPilot and the offline release are parked.
- The roadmap builds the chaos lab before SkyRelay's own takeoff and the station's
  buttons.

## [0.1.0-preview] - 2026-11-25

> **INSECURE PREVIEW.** This release has no security at all. Run it only on a
> machine and network you trust, and do not expose it. The Security section of
> this release lists what is and is not in place.

The first walking skeleton: four simulated PX4 vehicles, through the bridge
and DDS, to a map in the browser, with the latency of the bridge measured.
Telemetry only.

### Added

- **Simulation:** `sim/sih-px4-4`, four headless PX4 v1.17.0 SIH quadrotors,
  one container and network namespace each, built from the PX4 release tag,
  each with its own home on a 45 m square; `sim/check_heartbeats.py` to check
  that every vehicle is sending.
- **MAVLink library:** `libskyrelay-mavlink` with UDP links, MAVLink 2 frame
  parsing and packing on vendored, pinned C headers, a link monitor
  (connected, degraded, lost, recovering), the setup sequence that requests
  message rates and `AUTOPILOT_VERSION`, PX4 and generic adapters, and a
  per-vehicle state model. The state machines take an injected clock and
  transport.
- **Bridge:** `skyrelay-bridge`, one session per vehicle from a YAML
  configuration, acting as a ground station (sysid 245, 1 Hz heartbeat). Each
  vehicle locks to one MAVLink system id, either the one configured with
  `sysid` or the first autopilot heartbeat on its link. It sets a vehicle up
  again after a reboot without dropping the link, and publishes under
  per-vehicle locks, dropping a failed write instead of throwing.
- **Data contract:** IDL v1 (`skyrelay::v1`) with five telemetry topics:
  `vehicle_info`, `vehicle_state`, `pose`, `health` and `link_status`. Every
  sample carries a common header (`seq`, `t_source_us`, `t_bridge_ns`,
  `valid_mask`); every struct is `@appendable`, keyed by `vehicle_id`, XCDR2.
  QoS profiles `telemetry_fast`, `telemetry_reliable` and `state_latched`, on
  DDS domain 42 with the fleet name as partition. Documented in
  `docs/contract.md` and `docs/contract/v1-fields.md`.
- **Code generation:** `tools/codegen/idl2gen.py` generates JSON converters,
  TypeScript types and the field table from the IDL, with a freshness check in
  CI.
- **Gateway:** `skyrelay-gateway` serves the station and the offline map, with
  HTTP range requests for PMTiles, and streams telemetry as JSON over a
  WebSocket (`pose` capped at 10 Hz per vehicle per client, latest-value
  fan-out, late joiners get the latched topics of writers that are still
  alive, and connected clients get a `gone` notice when a writer goes away).
  Documented in `docs/gateway-protocol.md`.
- **Web station:** offline MapLibre map from a PMTiles extract fetched once by
  `tools/maps/fetch-region.sh`, which pins and checksum-verifies the
  go-pmtiles CLI, the fonts and the sprites; the extract itself comes from a
  dated Protomaps daily build, which is not checksummed, and is checked with
  `pmtiles verify`. Fleet panel with link states, mode, armed state and
  battery, a dash for any field the vehicle marks unavailable, a STALE label
  for a vehicle whose `link_status` stops arriving or whose bridge has gone,
  and a stale-data notice when the gateway connection drops; pose-age HUD
  (nearest-rank p50 and p99 over 10 s) and the round trip to the gateway,
  labelled indicative.
- **Standalone demo:** the station at `?demo=1` with synthetic vehicles on a
  schematic map and a scripted 12 s link replay, labelled synthetic
  throughout.
- **Benchmark:** `skyrelay-bench-probe`, `bench/run.sh` and
  `bench/report/latency.py`. One command brings up the simulation and the
  bridge, records `pose` for 60 s, reports nearest-rank p50/p95/p99 per
  vehicle and overall, and gates on p99 ≤ 100 ms.
- **First published result:** M1 clean profile, overall p99 0.260 ms from
  bridge decode to DDS consumer (`docs/benchmarks/2026-11-23-m1-clean.md`,
  with the run's raw output next to it). This excludes the vehicle and the
  link.
- **Build:** CMake presets (`dev`, `asan`, `tsan`, `release`) and a vcpkg
  manifest with a pinned baseline, with overlay ports for Cyclone DDS 11.1.0
  and cyclonedds-cxx 11.1.0.
- **CI:** C++ build, unit and integration tests on Ubuntu 24.04 (GCC 13) and
  26.04 (GCC 15), codegen and Python tests, web station tests, lint and
  build.
- **Licence check:** `tools/check_licenses.py`; CI fails if any port installed
  through vcpkg is under the GPL or AGPL.
- **Nightly benchmark:** `sitl-nightly` runs the m1-clean benchmark end to end
  on a CI runner every night and keeps the results as an artifact.
- **Docs:** system design, ADRs 0001–0006, simulation and benchmark guides, and
  the landscape research behind the project.

### Security

- **No security yet.** There is no DDS-Security, no MAVLink signing, and no TLS
  or authentication at the gateway. These arrive in M3.
- Without `--insecure-allow-network`, DDS sends and advertises only on
  loopback. Its receive sockets still bind to every interface (Cyclone DDS
  11.1 has no option to bind them to one), so another host that can reach UDP
  17910–18039 (domain 42) could inject DDS traffic. Block those ports to other
  hosts with a host firewall, or keep the machine on a trusted network.
- `--insecure-allow-network` has to be given to every SkyRelay process on a
  host (bridge, gateway, `skyrelay-bench-probe`); a loopback participant and a
  network one do not discover each other.
- The gateway listens on loopback only, checks `Host` on every request and
  `Origin` on the WebSocket upgrade, and refuses non-loopback listen
  addresses.
- The station shows an INSECURE PREVIEW banner, which cannot be closed,
  whenever the gateway reports itself insecure.
- The bridge's MAVLink UDP ports (14540–14543 in the simulation configuration)
  listen on every interface and accept unsigned traffic.

[Unreleased]: https://github.com/voidcore1/skyrelay/compare/v0.1.0-preview...HEAD
[0.1.0-preview]: https://github.com/voidcore1/skyrelay/releases/tag/v0.1.0-preview
