# SkyRelay chaos lab: design

- **Status:** Accepted, not built yet
- **Date:** 2026-12-24. Changed 2027-01-01: the lab is built before SkyRelay's own
  flying and buttons ([§13](#13-steps))
- **Replaces:** [the first SkyRelay design](archive/2026-11-23-skyrelay-design.md)
  (see [§12](#12-the-old-design-and-roadmap))

## 1. What this is and why

SkyRelay carries data from simulated drones to a map, and it can almost carry
commands back. The next question is what happens when something breaks: does the
drone do the safe thing, and does the operator's screen tell the truth?

Chaos engineering answers that by breaking things on purpose, under control, and
checking rules that should still hold. The chaos lab does this for a simulated
fleet. It flies a drone, causes one fault at a chosen moment, watches what the
drone really does, and gives a verdict without a person deciding.

It is a test lab for my own simulated drones. Nothing here is for use on a real
vehicle or on someone else's.

### Goals

1. Describe an experiment in one short file: fleet, trigger, fault, rules.
2. Judge every run from evidence the fault cannot touch.
3. Get the same verdict from the same experiment, run after run.
4. Publish what fails as openly as what passes.
5. Later, fly a simulated drone from the station, with the status coming back to
   the screen.

### Not goals

- Real drones, radio hardware, or anything that costs money.
- A general chaos framework, or a new autopilot.
- Finding every fault by automatic search. I write each experiment by hand.
- Being first. [§11](#11-related-work) lists work that came before.

### What would make it a failure even if it runs

- A broken experiment that is reported as a pass.
- A judge that trusts the same data the fault disturbs.
- A rule that passes because its situation never came up.
- Chaos code inside the bridge or the gateway.
- Quietly dropping an experiment because its result looks bad.

## 2. What I checked first

I flew throwaway PX4 v1.17.0 SIH drones on 2026-12-24, one or two flights per
row. A script sent the commands, **not** SkyRelay's own command client. From the
third row on, except the last, the drones flew through the real bridge and
gateway, with a rough version of the relay in between.

| Question | Result |
|---|---|
| Does takeoff on command work? | Yes. Arming is refused for about 3 s after the first heartbeat. After that arm and takeoff are both accepted, and the drone was at about 9 m some 12 s later |
| What does PX4 do by default when the ground goes silent? | Nothing in the 37 s I watched. It hovered. The setting `NAV_DLL_ACT` is 0 |
| And set to 2 (return home), with both directions cut? | It landed about 31 s after the cut, never faster than 1 m/s, and disarmed |
| Does late data look late? | No. With positions 5 s old, the station was told `CONNECTED` and an age under 1 ms |
| Does the kind of delay matter? | Yes. A sudden 5 s delay looks like a lost link first, and the station was warned for 12 s. A delay that grew to 5 s over 20 s never caused a warning |
| What does the station get when the bridge is killed? | Nothing at first. The gateway's `gone` notice for the link state came after 10 s, so the station depends on its own 3 s limit |
| Does the drone ride out a 5 s bridge outage? | Yes, with return home on. It heard nothing for 6.4 s, and PX4 waits 10 s |
| How steady is a healthy hover? | It drifted up to 2.5 m, and shown and true height differed by up to 2.1 m |
| Can I read the drone's true position? | Yes. `px4-listener` reads it inside the container in under 0.1 s, and PX4's flight log holds it every 20 ms |
| Does PX4's built-in failure injection work in SIH? | Not in my one try. `failure gps off` timed out waiting for an answer, and the drone held its position for the 15 s I watched. The lab does not depend on it |

So the late-data blind spot is real. The gateway counts a position's age from
the moment the *bridge* decodes it, and time lost on the link before that is
invisible. The drone's own timestamp (`t_source_us`) does reach the station and
showed the 5 s correctly, so there is a clear way to fix it.

On 2027-01-01 I checked that the lab can start a flight without SkyRelay. PX4's own
takeoff command did it, run inside the container. A script sent ground heartbeats
and stopped them above 8 m. There was no bridge and no relay. This is one flight
per setting. Two earlier ones took off the same way, but a mistake in my script
ended them at the cut.

| Question | Result |
|---|---|
| Can PX4's own command start the flight? | Yes. It was refused for the first few seconds, and the third or fourth try armed the drone. The command exits with 0 and prints nothing even when it is refused, so the lab has to read whether the drone is armed |
| `NAV_DLL_ACT` 0, heartbeats stop | PX4 noticed after about 12 s and kept hovering. It was at 10.3 m when I stopped watching, 70 s after the cut |
| `NAV_DLL_ACT` 2, heartbeats stop | PX4 noticed after about 12 s, left its hover after 17 s, and was on the ground and disarmed after 37 s |

## 3. Approaches

| | How a link fault is caused | For | Against |
|---|---|---|---|
| **A. Relay (chosen)** | A small program between drone and bridge passes messages on, and drops or holds them when told | No extra privileges. Knows exactly what it dropped and when. Can later change single messages for the security tests | One extra hop. It imitates a bad network, it is not one |
| B. Kernel tools | `tc netem` in each drone's network namespace | Closer to a real network, and well known | Extra privileges and a helper container, two directions to shape, no way to pick out one message |
| C. Switches in the bridge | The bridge pretends the link is down | Least work | Test code inside the thing being tested, and it cannot test a bridge crash |

I chose A because the lab stays outside the product, needs no privileges, and
the same relay serves the later security tests. The cost of the extra hop is
measured and printed in every report.

## 4. The parts

```
  drone container (PX4 SIH)
     │  ▲                 │ takeoff, and true position, inside the container
     ▼  │ MAVLink/UDP     └──────────────────────────────┐
  ┌──────────┐  drop, delay                              │
  │  relay   │◄───────────────┐                          ▼
  └──────────┘                │                    ┌───────────┐
     │  ▲                     └────────────────────│  runner   │
     ▼  │                       stop / start       │           │
  ┌──────────┐◄────────────────────────────────────│           │
  │  bridge  │                                     │           │
  └──────────┘                                     │           │
     │  ▲  DDS                                     │           │
     ▼  │                                          │           │
  ┌──────────┐  WebSocket: what the operator sees  │           │
  │ gateway  │────────────────────────────────────►│           │
  └──────────┘                                     └───────────┘
     │  ▲                                                │ evidence folder
     ▼  │                                                ▼
   station (browser)                                 ┌───────┐
                                                     │ judge │──► verdict
                                                     └───────┘
```

| Part | Job |
|---|---|
| **Runner** | Starts everything, makes the drone take off, waits for the trigger, causes the fault, records evidence, cleans up |
| **Relay** | One UDP pass-through per drone. Can drop or delay each direction, and logs it |
| **Truth reader** | Reads the simulator's true position inside the container, about 5 times a second |
| **Judge** | Reads a finished evidence folder and decides each rule. Starts nothing and talks to nothing |

The runner, relay, truth reader and judge are Python 3.12+, like the repo's
other tools. The bridge and gateway stay C++.

## 5. First flight: from the button to the drone and back

This is product work, not lab work, and it comes after the lab has given its
first verdicts. I first planned it the other way round. I changed the order because
the lab needs only one thing from it, a takeoff, and PX4's own command does that.
The price is that SkyRelay's command code stays unproven for longer.

**Going out**

1. I press **Take off** in the station, with a height (10 m by default).
2. The station sends one JSON message over its existing WebSocket.
3. The gateway checks it, gives it a random id, and writes a `command_request`
   on the DDS partition `<fleet>.cmd`.
4. The bridge reads it and hands it to that vehicle's session.
5. The session checks the values, turns "take off to 10 m" into the PX4 command,
   and sends it with the existing `CommandClient`, which handles retries and
   timeouts.

**Coming back**

6. PX4 answers with an acknowledgement (`COMMAND_ACK`).
7. The bridge publishes a `command_status` for each step: `RECEIVED`, `SENT`,
   then one final state such as `ACCEPTED` or `DENIED`.
8. The gateway forwards it, and the station shows it in a short command log.

`ACCEPTED` means the drone agreed, not that it has arrived. The height on the
map shows the climb.

### Commands in the first milestone

| Button | Sent to PX4 |
|---|---|
| Take off | Arm: `MAV_CMD_COMPONENT_ARM_DISARM` (400), param 1 = 1. Then `MAV_CMD_NAV_TAKEOFF` (22), param 7 = home height above sea level + chosen height, the rest NaN |
| Land | `MAV_CMD_NAV_LAND` (21) |
| Return home | `MAV_CMD_NAV_RETURN_TO_LAUNCH` (20) |

Take off arms the drone itself. PX4 disarms again about 10 s after arming if
nothing takes off, so a separate Arm button would only confuse. The command
client already supports a command made of two steps. `docs/contract.md` gets a
line that says so.

- Home height is `alt_msl_m - alt_rel_home_m` from the latest pose. PX4 sends
  the same number for both when it does not know its home, so equal values, or
  no pose, make takeoff `REJECTED_INVALID` with "home altitude unknown".
- Every other kind, and every autopilot that is not PX4, is
  `REJECTED_UNSUPPORTED`. The mission client stays an unused library.
- A command for a vehicle that has not connected yet, or whose link is `LOST`,
  is `REJECTED_BUSY` with the reason.
- If the bridge is stopped normally, commands in flight end as `CANCELLED`. If
  it is killed, nobody can say how they ended. So when no final status arrives
  within the command's deadline plus 2 s, the station shows "outcome unknown".

### Messages between station and gateway

```json
{"type":"command","ref":"c7","vehicle_id":1,"kind":"COMMAND_KIND_TAKEOFF","params":{"alt_rel_home_m":10}}
{"type":"command_issued","ref":"c7","vehicle_id":1,"issuer_id":1,"command_id":"13835058055282163712"}
{"type":"command_refused","ref":"c7","reason":"…"}
```

`ref` is the station's own label, so it can match the reply to the button press.
The gateway fills in the ids itself and refuses a message that tries to set
them. It also refuses `EMERGENCY_KILL`. `command_status` arrives as a normal
`sample`.

The gateway keeps only the newest value per topic and vehicle, which is right
for positions and wrong for commands: one command's status would replace
another's. Statuses therefore get their own slot per command. The promise is
that every command's *final* status is delivered. Steps on the way, such as
`SENT`, may be skipped. The times of those steps are fields of the final status,
so nothing is lost. A `command_status` never causes a `gone` notice.

### Commands are off unless switched on

There is still no login and no encryption, so commands need two switches:
`commands: { enabled: true }` in the bridge's configuration and
`--enable-commands` on the gateway. Only the simulation configurations in this
repo set them. The gateway tells the station in its `hello` message, and without
it the buttons are disabled. The existing loopback, Host and Origin checks stay
as they are.

Commands make two known gaps worse, because reading becomes controlling:

- **The drone's port.** Today the bridge listens on every network interface and
  answers whoever last sent a valid message. One forged message from another
  machine could redirect the commands. With commands on, drone ports are bound
  to Docker's own host address (172.17.0.1 on my machine), not to `0.0.0.0`. I
  tried this and the drone still connects.
- **DDS.** Cyclone's receive sockets listen on every interface, and it has no
  option to change that. Another machine that reaches those ports might write a
  command directly and skip the gateway. The documentation says plainly that
  commands need a host firewall or a trusted network.

Only a simulated drone is at risk, but it should be written down.

### Proving it, in this order

1. **Without the station.**
   `skyrelay-bench-probe --command TAKEOFF --vehicle 1 --alt 10` ends
   `ACCEPTED`, and the *true* height passes 8 m within 30 s.
2. **With the station.** The same flight from the buttons, with the log showing
   each status.

If step 1 fails, that gets fixed before the buttons are built.

## 6. Experiment files

One YAML file is one experiment. This is the first one:

```yaml
name: lost-link-return-home
question: Does the drone come home by itself when the ground link dies?

fleet:
  - id: 1
    px4_params: { NAV_DLL_ACT: 2 }     # on lost link: return home

flight:
  takeoff_m: 10
  started_by: lab                      # or: operator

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

expected: { verdict: pass }
```

| Part | Meaning |
|---|---|
| `fleet` | Which drones to start, and PX4 settings to change before takeoff. The lab reads each setting back and saves it |
| `flight` | How high to go and who starts it. `lab` gives PX4's own takeoff command inside the container, and reads from PX4 that the drone is armed. `operator` waits for me to press the button, and is refused until the station has one |
| `trigger` | When to cause the fault: above a height, or steady at the takeoff height for a while. Uses the true height, never the reported one |
| `fault` | One fault. `for_s` ends it early; without it the fault lasts to the end of the run |
| `watch_for_s` | How long to keep recording after the fault starts |
| `rules` | What must hold. Each rule is a named Python function with a few numbers |
| `expected` | What I think will happen, written before the first run. A `fail` also names the rule and the reason, so a crash is not mistaken for the failure I predicted. It never changes the verdict |

Unknown keys, unknown rules and values out of range are errors, and the file is
checked before anything starts. The file is loaded with YAML's safe loader. A
name may only hold `a-z`, `0-9` and `-`, and a PX4 setting only `A-Z`, `0-9` and
`_`. Programs are started with argument lists, never through a shell, so nothing
in a file can turn into a command.

**Fault kinds to begin with**

| Kind | What it does | Settings |
|---|---|---|
| `link_loss` | The relay drops everything, both directions | `for_s` |
| `link_delay` | The relay holds every message, in order. The delay can grow slowly to its full size | `delay_ms`, `ramp_s`, `direction` (`to_ground`, `to_drone`, `both`), `for_s` |
| `bridge_crash` | Kills the bridge with `SIGKILL`, then may start it again | `restart_after_s` |

## 7. The judge and its truth

### Where the truth comes from

SIH computes where the drone really is, and PX4 publishes that separately from
its own estimate, as `vehicle_local_position_groundtruth`. The lab gets it in two
ways:

- **During the flight,** with `px4-listener` through `docker exec`, about 5 times
  a second. The trigger uses this.
- **After the flight,** from PX4's flight log, every 20 ms. The judge uses this,
  because 5 readings a second are too few to measure a hard landing.

Neither path uses the MAVLink link, the relay, the bridge, DDS or the gateway,
so no fault in this design can bend it. The limits: it is the simulator's truth,
not the real world's, and if PX4 itself dies the truth stops.

### What the operator was told

Some rules are about the screen, not the drone. For those the lab records every
message the gateway sends. This is what the browser *receives*, not what it
draws. Drawing stays covered by the station's own tests.

For the age of a position the lab trusts neither SkyRelay's timestamps nor its
`age_ms`. The relay notes when each position message came in from the drone and
when it went out to the bridge. The age of what the station has is the time since
its newest position *came in* at the relay.

**The operator has been warned** when the last link state is not `CONNECTED`,
when `gone` arrived for `link_status`, or when no link state came for 3 s. The
last one is the station's own limit for showing a vehicle as stale. A `gone` for
any other topic does not count, because the station ignores it.

Silence may only count as a warning if the lab was really listening. So its
WebSocket client pings the gateway every second, and a missing answer makes the
run invalid.

### Evidence folder

`lab/results/<UTC time>-<name>/`, git-ignored:

| File | Contents |
|---|---|
| `experiment.yaml` | The exact file that ran |
| `flight.ulg` | PX4's flight log, with the true position every 20 ms |
| `truth.csv` | The readings taken during the flight, with the drone's time and the lab's time |
| `station.jsonl` | Every gateway message and ping answer, with its arrival time |
| `relay.csv` | Messages passed, dropped and held per direction, and the in and out time of every position |
| `events.jsonl` | Takeoff, trigger, fault asked for, fault active, process exits, and `run complete` as the last line |
| `setup.txt` | Git commit, image id, PX4 settings read back |
| `*.log` | Logs of every process |
| `verdict.json`, `report.md` | The result, for programs and for people |

Results copied to `docs/lab/` have home folder paths removed.

### Two clocks

The lab's files use the host's monotonic clock. The drone has its own, and it
ran about 1.7 % slow in my flights. `truth.csv` holds both times for each
reading, which ties the two together. Rules about the drone use the drone's
clock. Rules about the station use the host's. No rule may depend on less than
0.5 s.

### Three verdicts, not two

| Verdict | Meaning | Exit code |
|---|---|---|
| `PASS` | Every rule was put to the test, and held | 0 |
| `FAIL` | At least one rule was broken, or SkyRelay itself crashed | 1 |
| `INVALID` | The experiment did not work, so it says nothing | 3 |

Exit code 2 is a bad experiment file or a missing program, as in the repo's
other tools.

If the bridge or the gateway dies without being told to, or does not come back
after a planned restart, that is a `FAIL`. It is exactly what the lab is looking
for.

A run is `INVALID` when:

- the drone never reached the trigger;
- the relay's record does not show the fault, for example a "lost" link that
  still passed a message after the fault became active;
- **a rule was never put to the test.** Every rule reports for how long its
  situation really occurred, and zero is not a pass;
- the true position has a gap of more than 0.5 s, or a frozen drone clock;
- a recording does not reach the end of the run, or `run complete` is missing.
  The flight log may stop earlier only when the drone disarms;
- the drone's clock runs more than 5 % off the host's;
- the relay, a recorder or PX4 died;
- a PX4 setting does not read back as asked.

If a run is both, `INVALID` wins, except after a SkyRelay crash, which is always
reported as `FAIL`.

`lab judge <folder>` decides an old run again without a simulator. That makes
every verdict checkable, and lets me test the judge on small hand-made folders.

## 8. The first three experiments

All with one drone.

### 8.1 Lost link

The relay drops everything at 8 m, for good. The rule
`lands_safely_after_fault` holds if, by the true position, the drone:

- is on the ground within 60 s: under 0.5 m above its starting height for 2 s,
  with PX4 disarmed, so that a very low hover does not count;
- is within 5 m of where it took off;
- never came down faster than 3 m/s. Otherwise falling out of the sky would
  count as landing.

The flight log must also show that PX4 noticed the lost link before it came down.
If the drone landed safely for another reason, such as a low battery, the run is
`INVALID`. If the evidence is sound, coming down faster than the limit is a
`FAIL` whatever caused it, because a fall is not a landing.

It runs as two experiments that differ in one setting:

| File | `NAV_DLL_ACT` | Expected |
|---|---|---|
| `lost-link-px4-default` | 0 | **FAIL**, reason `never_landed`: it hovers |
| `lost-link-return-home` | 2 | **PASS**: it comes down |

A lab that has only ever said "pass" has not shown that it can catch anything.

### 8.2 Delayed data

While the drone hovers at 10 m, the relay delays everything it sends, growing to
5 s over 20 s. It is a slow change on purpose: a sudden delay is first a silence,
which the bridge already notices.

Rule `old_data_is_flagged`: whenever the newest position the station has is more
than 2 s old, for longer than 2 s, the operator must have been warned. The rule
looks at age and not at a wrong position, because a hovering drone looks right
even when the data is old.

I expect a **FAIL**, reason `not_warned`, from the check in
[§2](#2-what-i-checked-first). I publish the miss first. Then I fix it in
SkyRelay, by counting the age from the drone's own timestamp and warning when it
is too old, and the same experiment shows the before and after. That timestamp
only works if the drone's clock and the ground's agree, which holds in this
simulation and has to be said for anything else.

### 8.3 Bridge crash

With the drone hovering at 10 m and `NAV_DLL_ACT` set to 2, the bridge is killed
and started again 5 s later. PX4 waits 10 s before it calls the link lost, so the
drone should simply hover. With the setting at 0 it would hover whatever the
bridge did, and the test would prove nothing. The report prints how long the
drone really heard nothing.

- `old_data_is_flagged`, as above, while the bridge is down.
- `position_returns`: within 10 s of the restart, the station has a position
  that the drone sent after the restart.
- `holds_position`: from the crash to the end, the drone stays within 5 m of
  where it was, and does not leave its hover mode.

I expect a **PASS**. This experiment, 8.2 and `no-fault` trigger once the drone
has been within 2 m of its takeoff height for 5 s (`steady_for_s: 5`).

### A run with no fault

`no-fault` flies the same way and causes nothing. It checks `holds_position` and
`no_false_alarm`: from the trigger on, the operator is never warned. Without it,
a station that always says "lost" would do well in every other experiment. If
`no-fault` does not pass, no other verdict counts.

## 9. Where the lab lives

```
lab/
  README.md             how to run it, and what each verdict means
  requirements.txt      PyYAML and websockets, pinned
  skyrelay_lab/         runner, relay, truth reader, judge, rules
  experiments/          one YAML file each
  sim/                  compose file and bridge configuration for lab runs
  tests/                unit tests, with small hand-made evidence folders
  results/              git-ignored
docs/lab/               published results, misses included
```

**The boundary.** The lab may use only what an outsider could:

- the bridge and gateway programs, through their command line and configuration;
- the gateway's documented WebSocket messages;
- the PX4 image and the tools inside it.

It never includes, imports or links anything from `lib/`, `apps/` or `web/`, and
nothing there may mention `lab/`. A small CI check enforces both directions. To
split the lab out later, I would move the folder and point it at a released
SkyRelay.

**Side by side with normal use.** The lab runs on its own DDS domain (43) and
gateway port (8090). The relay takes the drone's usual port, 14540, and the
bridge listens behind it on 15540. So the lab and the quickstart cannot run at
the same time, and the lab checks the ports and says so before it starts.

**Simulation only.** The relay listens on Docker's host address, accepts messages
only from the address of the container the lab started, and forwards only to
`127.0.0.1`. There is no setting for another address.

**When the lab itself breaks**

- One lock file is held for the whole run, so two runs cannot start at once.
- The relay, bridge and gateway end with the runner, even if it is killed. The
  lab stops them through the process it started, never by a saved process
  number, which could belong to something else by then.
- Containers carry a label with the run's name. If one is left behind, the next
  run says so, and `lab clean` removes labelled containers and nothing else.
- Every `docker exec` has a time limit, inside the container as well.
- A full disk or a killed runner leaves a folder without `run complete`, which
  can only be judged `INVALID`.

## 10. Limits and what is left out

**Caps:** about 4 drones, 2 ground stations, 8 experiments and 8 rules. The count
now is 5 experiments (two for lost link, delayed data, bridge crash, no fault) and
5 rules. Anything past a cap has to replace something.

**Later, in this order**

1. **A second ground station,** put through the same delayed-data test as
   SkyRelay. A rule about the screen then needs a reader for each station, because
   only SkyRelay's gateway sends messages a program can read. The boundary in
   [§9](#9-where-the-lab-lives) gets wider by that one program.
2. **More drones:** break one of four and check that the other three are not
   affected.
3. **A second sender that fakes a position,** against my own simulated drones.
   It needs a rule of its own.
4. **Attacks on commands,** once SkyRelay can send any. A forged message makes the
   bridge send its commands to the wrong place. From the code I expect it to work
   today, which makes it a good miss to publish and fix. Others are a forged
   command and a replayed message. PX4's links are unsigned here. MAVLink signing
   proves who sent a message, it does not hide it. I have found it documented for
   PX4's main branch but not for v1.17, so it is something to check, not a promise.

**Parked, with no date:** ArduPilot, video and KLV, recording and replay, the
conformance checker, DDS-Security and login, the signed offline release, mission
upload from the station.

## 11. Related work

- [Avis](https://arxiv.org/abs/2106.14959) (2021) fails sensors at flight-mode
  changes and found ten new bugs in ArduPilot and PX4.
- [Aerialist](https://core.ac.uk/works/158730238) is a PX4 test bench that
  defines, runs and analyses simulated flights.
- [A requirements-driven platform for small drones](https://arxiv.org/abs/2307.00194)
  (2023) checks simulated flights against written requirements.
- [UAV Resilience Against Stealthy Attacks](https://arxiv.org/abs/2503.17298)
  (2025) protects a drone with runtime monitoring and isolated software parts.
- [SLEIGHT](https://www.usenix.org/conference/vehiclesec26/presentation/asif)
  (VehicleSec 2026) learns attacks that stay under the alarm level of four
  intrusion detectors. It is a good reason not to trust a detector only because
  it stays quiet.
- [Damn Vulnerable Drone](https://github.com/nicholasaleks/Damn-Vulnerable-Drone)
  is a deliberately weak simulated drone for learning attacks.

I make no claim to be first. What I want to show in the end is the whole
path, from the operator's button to the drone and back, judged against the
simulator's truth, with the misses published.

## 12. The old design and roadmap

One documentation change, made together with this document and before any code:

- Move the old design to `docs/design/archive/`, with a note at
  the top that says what replaced it. Its text stays as it was, apart from its
  relative links.
- Point the README's three links at this document, and replace its roadmap with
  the steps in [§13](#13-steps). The archived design keeps one link.
- Remove dates that no longer hold. "Arrives in M3" and similar appear in the
  README, the changelog header, `docs/contract.md`, `docs/gateway-protocol.md`
  and `docs/benchmarks/README.md`. They become "not built yet". Dated records
  (released changelog entries, ADRs, benchmark reports) stay as they are.

The gateway also prints "arrives in M3, v0.3" when it refuses a non-loopback
address. That text and its test change with the first change to the gateway.

The decision records stay valid. New ones cover the command wiring, the relay,
and the truth source with its three verdicts.

## 13. Steps

| Step | Delivers | Done when |
|---|---|---|
| 1. **First verdict** | Relay, truth reader, runner, judge, one rule, the two lost-link experiments | See below |
| 2. Late data | Delayed data and no fault, three more rules, and the fix in SkyRelay | Both have a published result, whatever it is, and delayed data has a before and an after |
| 3. A second ground station | The delayed-data test on it, by the same rule | It has published verdicts of its own |
| 4. More drones | One of four is broken, and a rule about the other three | Designed separately when I get there |
| 5. Bridge crash and a second sender | The bridge crash from [§8.3](#83-bridge-crash), and a sender that fakes a position | The crash has a published result. The sender is designed separately |
| 6. SkyRelay flies | First flight, then the station's buttons, as in [§5](#5-first-flight-from-the-button-to-the-drone-and-back). Then attacks on commands | Both proofs in §5 pass, land and return home work from the browser, and one lost-link run started from the button passes |

**Step 1 is the first milestone.** It is done when:

- `lost-link-return-home` gives `PASS` and `lost-link-px4-default` gives `FAIL`,
  five times in a row each;
- a run whose fault is switched off on purpose gives `INVALID`, not `PASS`;
- `lab judge` on a saved folder gives the same verdict as the live run;
- the results are written up in `docs/lab/`.

Experiments join a nightly run in CI, compared with `expected`, once they have been
stable locally, 10 in a row each.

If an expectation turns out wrong, the result is written up as it came out and
the design is corrected. The rule is not adjusted to fit.

## 14. Testing

- **Command path:** unit tests with the existing fake vehicle and fake clock,
  then an integration test from WebSocket to DDS and back.
- **Relay:** unit tests that nothing passes during `link_loss`, that order is
  kept during `link_delay`, and that it survives the bridge disappearing and
  coming back.
- **Judge:** each rule has a folder that passes, one that fails, and one that is
  invalid. On top of those come folders made to fool it: a drone that falls from
  the sky, a truth that freezes, a recording that stops early, a station that
  always says "connected", and one that always says "lost". Each must be caught by
  the rule or check it is aimed at.
- **Whole lab:** on every push, the unit tests. Once they are stable, the
  experiments every night, where CI complains about a difference from `expected`
  in either direction.

## 15. Risks

| Risk | What I do about it |
|---|---|
| SkyRelay's own command client behaves differently from my script | It is tested alone before the buttons are built on it. The lab does not depend on it |
| The drone's clock comes close to the 5 % limit | It ran about 1.7 % slow in December. With SkyRelay on a cloud machine on 2027-01-01 it ran 3.0 to 4.1 % slow. I look for the cause during step 1 and do not raise the limit |
| A drone lands by itself | It happened once and I do not know why. If it lands before PX4 noticed the lost link, the run is `INVALID`. After that the judge cannot tell, so I read the flight log of every run that differs from `expected` |
| The bridge crash comes close to PX4's 10 s limit | I measured 6.4 s of silence for a 5 s outage. The report prints it every time. If a slow restart uses up the 10 s, the drone goes home and the run fails, which is the right answer |
| Python is too slow to relay a drone's traffic | The relay is its own process, and each report prints the delay it adds with no fault. If that passes 5 ms at the 99th percentile, I rewrite only the relay |
| Runs differ on a busy machine | Rules have wide margins, the drone is timed on its own clock, and gaps or a slow clock make a run `INVALID` |
| It grows without end | The caps in [§10](#10-limits-and-what-is-left-out) |

## 16. Decided while building

Recorded in ADRs where they matter: how the runner talks to the relay, the
layout inside `skyrelay_lab/`, how the station's buttons look, the exact form of
the report, and whether the flight log is read with a library or a small reader
of my own.
