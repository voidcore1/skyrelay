# 0011. Mission transfers: timeouts, progress and the late-reply hold

- Status: Accepted
- Date: 2026-11-25

## Context

ADR-0010 covers commands. A mission upload or clear is a different kind of
exchange, and the bridge has to run it the same way: deterministic, no I/O,
and exactly one terminal `command_status` per request.

- An upload is pulled by the vehicle. The bridge sends `MISSION_COUNT`, the
  vehicle asks for items with `MISSION_REQUEST_INT` (older firmware uses
  `MISSION_REQUEST`), the bridge answers each with `MISSION_ITEM_INT`, and the
  vehicle ends it with `MISSION_ACK`. Requests can repeat or arrive out of
  order, and any message can be lost in either direction.
- A `MISSION_ACK` names neither the transfer nor the request it answers.
- Autopilots differ. ArduPilot keeps the home position as item 0, writes
  items into the mission as they arrive (so a failed upload can leave a mix of
  old and new), and ignores `MISSION_ACK` type 15. PX4 does none of these.
- A `command_status` detail is a 128-byte string.

## Decision

- **One transfer at a time, per vehicle.** `MissionClient` holds at most one
  upload or clear. A second request while one is active is `REJECTED_BUSY`
  (`a mission transfer is in progress`), never queued. Messages that arrive
  while no transfer is active are ignored; `MISSION_CURRENT` still updates the
  mission state.
- **Each wait has its own timeout.** After `MISSION_COUNT` and after
  `MISSION_CLEAR_ALL` the bridge waits 1500 ms for the first request or the
  ack. After an item it waits 250 ms for the next request, because the
  vehicle asks again quickly if it is going to. Once every distinct item has
  been sent it waits 1500 ms for the `MISSION_ACK`, since the vehicle may
  check the whole mission before it answers. "Every item has been sent" is
  counted by distinct items, not by the last sequence number, so an upload
  that is still missing item 1 keeps waiting for requests. A wait that runs
  out resends the last message, up to 5 times, and then the transfer is
  `TIMED_OUT` with `no MISSION_REQUEST_INT within 250 ms after 5 retries` (or
  `MISSION_ACK`). A request from the vehicle starts a new wait with a fresh
  retry count, because the vehicle is clearly alive.
- **Any request is answered.** A request for a sequence below the count gets
  that item, so a repeated request resends it. A request at or above the count
  is ignored and counted in `protocol_errors()`. Requests and acks for another
  `target_system` (the bridge's own id and 0 pass) or for another mission type
  are ignored, as are acks after the transfer ended.
- **Progress is items sent.** `IN_PROGRESS` is published each time
  `floor(10 * distinct items sent / count)` increases, with
  `progress_pct = 100 * distinct / count`. That is at most ten samples per
  upload however long it is, and a re-request publishes nothing. The count
  includes home placeholders.
- **The ack decides the state.** Type 0 is `ACCEPTED`, but only if every item
  was sent; a vehicle that accepts early gets `FAILED` with
  `vehicle accepted after 1 of 3 items`. Type 1 is `FAILED`, 15 is
  `CANCELLED`, and everything else is `DENIED`. `mission_result` carries the
  type.
- **Quirks are set by the adapter.** `home_items` (ArduPilot 1) puts
  placeholder items at the front of the upload, which the autopilot replaces
  with its home position, and hides them again in `mission_state`
  (`current_item`, and `item_count` when `total_includes_home`). With
  `atomic_upload == false` the detail of every non-accepted upload ends with
  `; non-atomic upload: a partial mission may remain`, so the operator knows
  to look. That suffix is short on purpose: with it, the longest detail the
  client produces is under 128 bytes. `cancel_supported == false` (ArduPilot)
  stops the bridge sending `MISSION_ACK` type 15 when an upload times out or
  is cancelled, since it would do nothing. A clear has nothing to cancel, so
  it never sends one.
- **Some transfers hold the next one back.** `MISSION_ACK` cannot be told
  from the next transfer's, so the bridge refuses a new transfer for `quiet`
  (700 ms, the same bound as the command quarantine in ADR-0010) in two cases:
  - An upload or clear timed out, or the bridge cancelled it. The vehicle may
    still answer. A new transfer is `REJECTED_BUSY` with
    `a mission transfer ended without an ack; waiting 700 ms for late replies`.
  - The transfer ended with its ack, but its last message had gone out more
    than once: the last item was resent (a timeout of the final wait, or a
    repeated request after every item was out), or `CLEAR_ALL` was resent. The
    vehicle answers every copy, so a second ack can follow the one that ended
    the transfer, and it would settle the next transfer early: a clear
    reported `ACCEPTED` before the vehicle has processed it, or an upload
    `FAILED` with `vehicle accepted after 0 of N items`. The detail is
    `a mission transfer was retried; waiting 700 ms for late replies`.

  Acks in that time are dropped as stale. A transfer that ended with its ack
  and sent nothing twice after the last item has no hold. Resends of
  `MISSION_COUNT` or of an earlier item do not count, since the vehicle's next
  request or its ack does not depend on them.
- **`mission_state` carries a hash, not the items.** The hash is FNV-1a 64
  over the waypoints as sent: latitude and longitude as `int32` degrees times
  1e7, altitude, hold and radius as `float32`, all little-endian, every NaN
  as `0x7FC00000`. A reader who has the plan can compare hashes to see whether
  the vehicle holds it. Putting the items in the topic would mean a sample of
  up to 500 waypoints on every change, and most autopilots cannot report their
  items back without a download the bridge does not do in M2. The hash is set
  when an upload is accepted and dropped when a clear is accepted. A mission
  the vehicle holds from before the bridge connected has none.
- **State from `MISSION_CURRENT`.** `current_item` is the sequence minus
  `home_items`, floored at 0. `item_count` is `total` (minus `home_items` if
  the autopilot counts home), 0 for 65535, and left as it was for 0: firmware
  without the field sends 0 always, and the count from an accepted upload
  must survive that without republishing the topic.
  `run_state` is `mission_state` 1 to 5, unset for 0. `mission_id` is taken
  when non-zero. `progress_pct` is `100 * current / count` while active or
  paused, 100 when complete, 0 when not started and NaN otherwise.
  `mission_state_changed` is set only when something in the state differs, so
  the 1 Hz message an autopilot repeats does not republish the topic.

## Consequences

A lost request or item is resent within a quarter of a second while the
vehicle is asking for items. A dead link ends the transfer after the first
send plus five resends: 9 s if it was waiting for the first request or an ack
(6 x 1500 ms), 1.5 s if it was waiting for the next item (6 x 250 ms).

The cost of the hold is that a retry within 700 ms of a timeout is refused and
the sender has to try again. A late ack older than that can still be taken for
the next transfer's; the bound is the same one ADR-0010 accepts for commands.

On ArduPilot a failed upload may leave a mix of old and new items and the
bridge cannot cancel it. The detail says so, and the fix is another upload or
a clear. A `cancel` detail longer than fits is cut so the status never
exceeds 128 bytes.
