# SkyRelay

**A chaos lab for simulated drones. I fly one, cut its link in the air on
purpose, and a judge decides from the recording whether it came down safely.**

![True height of three simulated flights after the link was cut: one returns home and lands after 38.2 s, one still hovers after 60 s, one falls after its motors were switched off](docs/demo/lost-link-three-flights.png)

*Three flights on 2027-01-01. Solid lines are PX4's own flight log. The log of
the falling drone stops in the air, about 1 s after it disarmed, so the dotted
part is what was read live from the simulator during the flight. Landed means on
the ground for 2 s with the motors off, so the first drone counts as landed about
6 s after it touched down.*

| What I changed | Verdict | What the judge found |
|---|---|---|
| PX4 set to return home when the link is lost | `PASS` | Landed 38.2 s after the cut, 0.6 m from where it started, never faster than 1.02 m/s on the way down |
| Nothing, PX4's default | `FAIL` `never_landed` | Still hovering 10.2 m up when the 60 s were over |
| Set to return home, and motors switched off in the air | `FAIL` `too_fast` | 5.97 m/s down and still 6.9 m up when the flight log ended. The limit is 3 m/s |

The third flight is there to test the judge. A drone that falls out of the sky
also ends up on the ground, disarmed, near its start and well inside 60 s.
Judged only by where and when it came down, it would look like a good landing.

## What works today

The [lab](lab/) is on `main`. You can check an experiment file, cut the link
and judge a recorded flight. The one-command runner is still in progress.

| Part | State |
|---|---|
| **Experiment file.** One YAML file says which drone, when to break something, what to break and which rule must hold. A file with a mistake is refused before anything starts | Works on `main` |
| **Relay.** Sits between the drone and the ground, cuts the link both ways on command, and writes down every datagram it passed or dropped | Works on `main` |
| **Judge.** `lab judge FOLDER` reads a recorded flight and writes a verdict and a report | Works on `main` |
| **Runner.** One command that flies the drone, causes the fault, records it and calls the judge | In progress. A throwaway script flew the three flights above |
| **SkyRelay itself.** Live data from four simulated drones on a map in the browser | Works, on `main` and in `v0.1.0-preview` |
| Flying a drone from the browser | Not built. Nothing in SkyRelay can fly a drone yet |

Each flight above was flown once. Repeated runs, with their recordings, come
with the runner.

## An experiment

The first flight used [this experiment file](lab/experiments/lost-link-return-home.yaml).

```yaml
name: lost-link-return-home
question: Does the drone come home by itself when the ground link dies?

fleet:
  - id: 1
    px4_params: { NAV_DLL_ACT: 2 }     # on lost link: return home

flight:
  takeoff_m: 10
  started_by: lab

trigger:
  vehicle: 1
  true_height_above_m: 8
  give_up_after_s: 60

fault:
  kind: link_loss
  vehicle: 1

watch_for_s: 70

rules:
  - lands_safely_after_fault: { within_s: 60, within_m: 5, max_descent_mps: 3 }

expected: { verdict: pass }            # my prediction; it never changes the verdict
```

I write down what I expect before the flight. The prediction is printed next to
the verdict and has no say in it.

## Why there is a third verdict

The easiest mistake in a lab like this is a broken experiment that counts as a
pass. So there are three answers:

- **`PASS`**: the rule was put to the test and it held.
- **`FAIL`**: the rule was broken, or SkyRelay itself crashed.
- **`INVALID`**: the recording does not prove anything, and the report says why.

A run is `INVALID` when, for example:

- a single datagram got through after the cut
- the true position has a hole in it, or jumps
- the drone landed within every limit, but it started to come down before PX4
  had noticed the lost link, so something else brought it down
- the drone's clock and the computer's clock are more than 5 % apart

As long as the cut worked and the other checks hold, a broken limit stays a
`FAIL`, whatever brought the drone down. That is why the third flight is not
`INVALID`.

The judge never takes the drone's position from the link that is being broken.
It reads where the drone really was from PX4's flight log, which holds the
simulator's own position.

```
                  the lab cuts here
                          │
  simulated drone ◄──► relay ◄──► bridge ──► gateway ──► map in the browser
        │                 │
        │ true position   │ every datagram, passed or dropped
        ▼                 ▼
      ┌──────────────────────┐
      │        judge         │──► PASS, FAIL or INVALID
      └──────────────────────┘
```

**Known limits.** A hard impact is only tested with recordings I made by hand,
because PX4 stops its log about 1 s after it disarms, and in the third
flight that was still in the air. After PX4 has
noticed the lost link, the judge cannot tell a planned landing from one with
another cause. The drone's clock ran 3.4 to 3.6 % slow in these three flights
and I do not know why yet. The limit stays at 5 %.

Run the lab's tests from the repository root with Python 3.12 or newer.
The tests run without a simulator.

```sh
python3 -m venv lab/.venv
lab/.venv/bin/python -m pip install -r lab/requirements.txt
lab/.venv/bin/python -m unittest discover -s lab/tests -t lab
```

## The system under test

The lab needs something to break. That is SkyRelay, the part I built first: a
C++20 bridge that turns the MAVLink messages of several drones into typed DDS
topics, a gateway that streams them to the browser, and a web station with an
offline map. The lab uses it only from outside, through its programs and their
documented messages.

![The live station: four simulated PX4 vehicles on the offline map, all connected](docs/demo/live-station.png)

*Four simulated PX4 drones on one machine, captured from the running
[quickstart](#quickstart).*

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

- **Typed data.** Five telemetry topics, defined once in
  [IDL](idl/skyrelay/v1/types.idl). The JSON converters, the TypeScript types
  and the [field table](docs/contract/v1-fields.md) are generated from it.
- **Latency.** The bridge and DDS together add 0.260 ms at p99 (4658 samples, one
  60 s run, four simulated drones, one machine). The drone, the link, the
  gateway and the browser are not in that number.
  [Report](docs/benchmarks/2026-11-23-m1-clean.md)
- **Tested with** PX4 only, over UDP. TCP and serial links are on `main`, tested
  without a vehicle. The code for flight commands and missions is there too, but
  the bridge does not use it yet. Towards a drone it sends only its heartbeat,
  message-rate requests and a request for the autopilot's version.

## Security

**This is an insecure preview. Run it only on a machine and network you trust.**
There is no DDS-Security, no MAVLink signing, and no TLS or login at the
gateway. The gateway listens on loopback only and refuses foreign `Host` and
`Origin` headers. Two other things are open wider:

- DDS sends only on loopback, but Cyclone DDS binds its receive sockets to every
  interface. Another host that can reach UDP 17910–18039 (domain 42) could
  inject DDS traffic, such as a fake pose or link state.
- The bridge's MAVLink ports, UDP 14540–14543, listen on every interface so that
  the simulation containers can reach them, and MAVLink is unsigned.

Block those ports to other hosts with a firewall. The option
`--insecure-allow-network` opens DDS to every interface, still without any
security. None of the missing protection has a date yet.

## Quickstart

This starts SkyRelay with four simulated drones on a map. It is not the lab.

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

<details>
<summary>No drone shows up, or you want DDS on the network</summary>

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

</details>

<details>
<summary>See the station without a simulator</summary>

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

</details>

<details>
<summary>Measure the latency yourself</summary>

Stop the quickstart first, because the benchmark starts its own simulation and
bridge on the same UDP ports. It needs Docker and the build from step 2.

```sh
bench/run.sh m1-clean
```

It records `pose` for 60 s, writes the report to `bench/results/`, tears
everything down, and exits non-zero if the p99 is over 100 ms. CI runs the same
scenario every night. See [docs/benchmarks](docs/benchmarks/README.md).

</details>

## What comes next

| Step | Delivers |
|---|---|
| **1. First verdict** (now) | The runner, then repeated flights of both lost-link experiments |
| 2. Late data | Slowly delayed data and a run with no fault, then a fix with a before and an after |
| 3. A second ground station | The same late-data test on a station that is not mine |
| 4. More drones | One of four is broken, and the other three must not be affected |
| 5. Bridge crash and a second sender | The bridge is killed in flight, and a stranger fakes a drone's position |
| 6. SkyRelay flies | Take off, land and return home from the browser, then attacks on those commands |

Step 2 starts from a weakness in my own code. With positions 5 s old, the
station was still told `CONNECTED` and an age under 1 ms, because SkyRelay
counts the age from the moment the bridge reads a message and not from the
moment the drone sent it.

Parked, with no date: ArduPilot, DDS-Security, MAVLink signing, gateway TLS and
login, recording and replay, video, and a signed offline release.

## Read more

- [Chaos lab design](docs/design/2026-12-24-chaos-lab-design.md): the whole
  plan, what I checked before building, and related work by others
- [Data contract](docs/contract.md), [field table](docs/contract/v1-fields.md)
  and [gateway protocol](docs/gateway-protocol.md)
- [Decision records](docs/adr/) and [changelog](CHANGELOG.md)
- [Simulation](sim/README.md), [benchmarks](docs/benchmarks/README.md) and
  [code generation](tools/codegen/README.md)
- [Landscape research, November 2026](docs/research/landscape-2026-11.md), from
  when this was only a bridge

Everything here is simulation. The lab is for my own simulated drones, not for a
real vehicle or for anyone else's.

## Licence

[Apache-2.0](LICENSE). Everything linked into the SkyRelay binaries is under a
permissive licence: the C++ dependencies installed through vcpkg, and the
vendored MAVLink C headers (MIT, see `third_party/mavlink/NOTICE`). CI fails if
any port installed through vcpkg is under the GPL or AGPL
(`tools/check_licenses.py`). The vendored headers and the web station's npm
packages are not part of that check.
