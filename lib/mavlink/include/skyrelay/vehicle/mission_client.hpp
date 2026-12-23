#pragma once

#include <chrono>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <vector>

#include "skyrelay/common/clock.hpp"
#include "skyrelay/mav/mavlink.hpp"
#include "skyrelay/vehicle/command_types.hpp"

namespace skyrelay::vehicle {

// FNV-1a 64 over what an upload sends, so a reader of mission_state can tell
// whether the vehicle holds a plan this bridge uploaded. Per waypoint, in
// order: int32 LE lat * 1e7, int32 LE lon * 1e7, then float32 LE altitude,
// hold and acceptance radius, with every NaN written as 0x7FC00000.
uint64_t mission_hash(std::span<const Waypoint> waypoints);

// Every value must be positive and retries not negative; MissionClient
// refuses anything else.
struct MissionTiming {
  // How long to wait for the first request after MISSION_COUNT, for the ack
  // after MISSION_CLEAR_ALL, and for the ack once every item has been sent.
  std::chrono::milliseconds timeout{1500};
  // How long to wait for the next request after an item.
  std::chrono::milliseconds item_timeout{250};
  // Resends of the last message per wait before the transfer times out.
  int retries = 5;
  // How long a new transfer is refused after one ended without an ack of its
  // own, so a late MISSION_ACK is not taken for the next transfer's.
  std::chrono::milliseconds quiet{700};
};

// What differs between autopilots; set once the autopilot is known.
struct MissionQuirks {
  // Items the autopilot reserves at the front of the mission (ArduPilot: 1,
  // the home position). They are sent as placeholders and hidden from
  // mission_state.
  uint16_t home_items = 0;
  // MISSION_CURRENT.total counts the home items.
  bool total_includes_home = false;
  // False if a failed upload may leave part of the new mission behind.
  bool atomic_upload = true;
  // False if MISSION_ACK type 15 does nothing.
  bool cancel_supported = true;
};

// The mission transfer of one vehicle: upload or clear, and the mission state
// the vehicle reports. Like CommandClient it has no clock and does no I/O.
//
// - One transfer at a time. start_upload() and start_clear() publish RECEIVED
//   and SENT and send MISSION_COUNT or MISSION_CLEAR_ALL. While a transfer is
//   active, or for `quiet` after one that timed out or was cancelled, a new
//   one is REJECTED_BUSY. So is it for `quiet` after a transfer that ended
//   with a MISSION_ACK but had resent its last message (every item out, or
//   CLEAR_ALL), since the vehicle answers each copy. Any other transfer that
//   ends with a MISSION_ACK has no quiet period.
// - The vehicle pulls the items: any request below the count is answered with
//   that item, so a re-request resends it. Each wait resends the last
//   message up to `retries` times, then the transfer is TIMED_OUT. Once every
//   item has been sent the wait is for the MISSION_ACK, with `timeout`.
// - IN_PROGRESS is published each time the share of distinct items sent
//   crosses another multiple of 10 %.
// - Every transfer ends in exactly one terminal status.
// - The caller passes only messages from the vehicle's autopilot.
class MissionClient {
 public:
  // Throws std::invalid_argument unless the timing values are valid.
  explicit MissionClient(MissionTiming timing = {});

  void set_quirks(MissionQuirks q) { quirks_ = q; }

  // True while a transfer is active.
  bool busy() const { return active_.has_value(); }

  // req.waypoints is the mission. An empty one, or one too long for a
  // MISSION_COUNT, is REJECTED_INVALID.
  void start_upload(const CommandRequestData& req, uint8_t target_sys,
                    uint8_t target_comp, MonoTime now, uint64_t rt_ns,
                    Outbox& out);
  void start_clear(const CommandRequestData& req, uint8_t target_sys,
                   uint8_t target_comp, MonoTime now, uint64_t rt_ns,
                   Outbox& out);

  // MISSION_REQUEST_INT, MISSION_REQUEST (the legacy form), MISSION_ACK and
  // MISSION_CURRENT; anything else is ignored. So is a request or ack for
  // another system (own_sysid and 0 pass) or for another mission type, and
  // any request or ack while no transfer is active.
  void on_message(const mavlink_message_t& msg, uint8_t own_sysid, MonoTime now,
                  uint64_t rt_ns, Outbox& out);
  // Resends and timeouts. Call it at least every few tens of milliseconds.
  void poll(MonoTime now, uint64_t rt_ns, Outbox& out);
  // Ends the active transfer, if any, as CANCELLED with this detail.
  void cancel(std::string_view detail, MonoTime now, uint64_t rt_ns,
              Outbox& out);

  const MissionStateData& state() const { return state_; }
  // Requests for an item the upload does not have.
  uint64_t protocol_errors() const { return protocol_errors_; }

 private:
  struct Transfer {
    CommandKey key;
    CommandKind kind = CommandKind::Unknown;
    MissionOp op = MissionOp::Upload;
    std::vector<Waypoint> waypoints;
    uint8_t target_sys = 0;
    uint8_t target_comp = 0;
    uint16_t home_items = 0;
    // Items on the wire, home placeholders included.
    uint16_t total = 0;
    std::vector<bool> sent;
    uint16_t distinct_sent = 0;
    unsigned decile_published = 0;
    MissionSend last;
    MonoTime wait_since{};
    std::chrono::milliseconds wait{0};
    std::string_view expecting;
    int retries_used = 0;
    // Something went out again after every item was out (or, for a clear,
    // after CLEAR_ALL), so the vehicle may answer it more than once.
    bool resent_final = false;
    unsigned sends = 0;
    uint64_t t_received_ns = 0;
    uint64_t t_sent_ns = 0;
    std::optional<uint64_t> t_in_progress_ns;
  };

  enum class Hold : uint8_t { NoAck, Retried };

  bool refuse(const CommandRequestData& req, MonoTime now, uint64_t rt_ns,
              Outbox& out) const;
  void begin(Transfer t, const MissionSend& first, std::string_view expecting,
             std::chrono::milliseconds wait, MonoTime now, Outbox& out);
  void send(const MissionSend& m, std::string_view expecting,
            std::chrono::milliseconds wait, MonoTime now, Outbox& out);
  void on_request(uint16_t seq, MonoTime now, uint64_t rt_ns, Outbox& out);
  void on_ack(const mavlink_mission_ack_t& ack, MonoTime now, uint64_t rt_ns,
              Outbox& out);
  void on_current(const mavlink_mission_current_t& cur);
  mavlink_mission_item_int_t item_for(const Transfer& t, uint16_t seq) const;
  static MissionSend cancel_ack(const Transfer& t);
  void hold(MonoTime now, Hold why);
  void finish(CommandState state, std::optional<uint8_t> result,
              std::string detail, uint64_t rt_ns, Outbox& out);
  CommandStatusData status(CommandState state) const;
  void update_state(const MissionStateData& before, Outbox& out) const;

  MissionTiming timing_;
  MissionQuirks quirks_;
  MissionStateData state_;
  std::optional<Transfer> active_;
  std::optional<MonoTime> quiet_until_;
  Hold quiet_why_ = Hold::NoAck;
  uint64_t protocol_errors_ = 0;
};

}  // namespace skyrelay::vehicle
