#include "skyrelay/vehicle/mission_client.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <cmath>
#include <format>
#include <limits>
#include <stdexcept>
#include <utility>

namespace skyrelay::vehicle {

namespace {

constexpr uint64_t kFnvOffset = 0xcbf29ce484222325ull;
constexpr uint64_t kFnvPrime = 0x100000001b3ull;
constexpr uint32_t kCanonicalNaN = 0x7FC00000u;
constexpr std::string_view kPartialSuffix =
    "; non-atomic upload: a partial mission may remain";
constexpr std::size_t kMaxItems = std::numeric_limits<uint16_t>::max();

int32_t e7(double deg) {
  if (std::isnan(deg)) return 0;
  return static_cast<int32_t>(std::llround(deg * 1e7));
}

float zero_if_nan(float v) { return std::isnan(v) ? 0.f : v; }

void fnv_u32(uint64_t& h, uint32_t v) {
  for (int i = 0; i < 4; ++i) {
    h ^= static_cast<uint8_t>(v >> (8 * i));
    h *= kFnvPrime;
  }
}

void fnv_f32(uint64_t& h, float v) {
  fnv_u32(h, std::isnan(v) ? kCanonicalNaN : std::bit_cast<uint32_t>(v));
}

uint8_t saturate(unsigned n) {
  return static_cast<uint8_t>(
      std::min<unsigned>(n, std::numeric_limits<uint8_t>::max()));
}

}  // namespace

uint64_t mission_hash(std::span<const Waypoint> waypoints) {
  uint64_t h = kFnvOffset;
  for (const auto& w : waypoints) {
    fnv_u32(h, static_cast<uint32_t>(e7(w.lat_deg)));
    fnv_u32(h, static_cast<uint32_t>(e7(w.lon_deg)));
    fnv_f32(h, w.alt_rel_home_m);
    fnv_f32(h, w.hold_s);
    fnv_f32(h, w.acceptance_radius_m);
  }
  return h;
}

MissionClient::MissionClient(MissionTiming timing) : timing_(timing) {
  if (timing.timeout.count() <= 0 || timing.item_timeout.count() <= 0 ||
      timing.quiet.count() <= 0 || timing.retries < 0) {
    throw std::invalid_argument(
        "mission timing values must be positive and retries not negative");
  }
}

bool MissionClient::refuse(const CommandRequestData& req, MonoTime now,
                           uint64_t rt_ns, Outbox& out) const {
  if (active_) {
    reject(req,
           {CommandState::RejectedBusy, "a mission transfer is in progress"},
           rt_ns, out);
    return true;
  }
  if (quiet_until_ && now < *quiet_until_) {
    reject(req,
           {CommandState::RejectedBusy,
            std::format("a mission transfer {}; waiting {} ms for late replies",
                        quiet_why_ == Hold::NoAck ? "ended without an ack"
                                                  : "was retried",
                        timing_.quiet.count())},
           rt_ns, out);
    return true;
  }
  return false;
}

void MissionClient::start_upload(const CommandRequestData& req,
                                 uint8_t target_sys, uint8_t target_comp,
                                 MonoTime now, uint64_t rt_ns, Outbox& out) {
  if (refuse(req, now, rt_ns, out)) return;
  const std::size_t total = req.waypoints.size() + quirks_.home_items;
  if (req.waypoints.empty()) {
    reject(req,
           {CommandState::RejectedInvalid,
            "a mission needs at least one waypoint"},
           rt_ns, out);
    return;
  }
  if (total > kMaxItems) {
    reject(req,
           {CommandState::RejectedInvalid,
            std::format("a mission of {} items does not fit in MISSION_COUNT",
                        total)},
           rt_ns, out);
    return;
  }

  Transfer t;
  t.key = req.key;
  t.kind = req.kind;
  t.op = MissionOp::Upload;
  t.waypoints = req.waypoints;
  t.target_sys = target_sys;
  t.target_comp = target_comp;
  t.home_items = quirks_.home_items;
  t.total = static_cast<uint16_t>(total);
  t.sent.assign(total, false);
  t.t_received_ns = rt_ns;
  t.t_sent_ns = rt_ns;

  MissionSend first;
  first.type = MissionSend::Type::Count;
  first.target_sys = target_sys;
  first.target_comp = target_comp;
  first.count = t.total;
  begin(std::move(t), first, "MISSION_REQUEST_INT", timing_.timeout, now, out);
}

void MissionClient::start_clear(const CommandRequestData& req,
                                uint8_t target_sys, uint8_t target_comp,
                                MonoTime now, uint64_t rt_ns, Outbox& out) {
  if (refuse(req, now, rt_ns, out)) return;

  Transfer t;
  t.key = req.key;
  t.kind = req.kind;
  t.op = MissionOp::Clear;
  t.target_sys = target_sys;
  t.target_comp = target_comp;
  t.t_received_ns = rt_ns;
  t.t_sent_ns = rt_ns;

  MissionSend first;
  first.type = MissionSend::Type::ClearAll;
  first.target_sys = target_sys;
  first.target_comp = target_comp;
  begin(std::move(t), first, "MISSION_ACK", timing_.timeout, now, out);
}

void MissionClient::begin(Transfer t, const MissionSend& first,
                          std::string_view expecting,
                          std::chrono::milliseconds wait, MonoTime now,
                          Outbox& out) {
  active_ = std::move(t);
  out.statuses.push_back(status(CommandState::Received));
  send(first, expecting, wait, now, out);
  out.statuses.push_back(status(CommandState::Sent));
}

void MissionClient::send(const MissionSend& m, std::string_view expecting,
                         std::chrono::milliseconds wait, MonoTime now,
                         Outbox& out) {
  Transfer& t = *active_;
  t.last = m;
  t.expecting = expecting;
  t.wait = wait;
  t.wait_since = now;
  t.retries_used = 0;
  ++t.sends;
  out.mission.push_back(m);
}

mavlink_mission_item_int_t MissionClient::item_for(const Transfer& t,
                                                   uint16_t seq) const {
  mavlink_mission_item_int_t it{};
  it.seq = seq;
  it.command = MAV_CMD_NAV_WAYPOINT;
  it.current = 0;
  it.autocontinue = 1;
  if (seq < t.home_items) {
    // The autopilot overwrites its home position with this; the first
    // waypoint's place is as good as any.
    const Waypoint& w = t.waypoints.front();
    it.frame = MAV_FRAME_GLOBAL;
    it.x = e7(w.lat_deg);
    it.y = e7(w.lon_deg);
    return it;
  }
  const Waypoint& w = t.waypoints[seq - t.home_items];
  it.frame = MAV_FRAME_GLOBAL_RELATIVE_ALT;
  it.param1 = zero_if_nan(w.hold_s);
  it.param2 = zero_if_nan(w.acceptance_radius_m);
  it.param3 = 0.f;
  it.param4 = std::numeric_limits<float>::quiet_NaN();
  it.x = e7(w.lat_deg);
  it.y = e7(w.lon_deg);
  it.z = w.alt_rel_home_m;
  return it;
}

void MissionClient::on_message(const mavlink_message_t& msg, uint8_t own_sysid,
                               MonoTime now, uint64_t rt_ns, Outbox& out) {
  const MissionStateData before = state_;
  const auto for_us = [&](uint8_t target, uint8_t mission_type) {
    return (target == own_sysid || target == 0) && mission_type == 0;
  };
  switch (msg.msgid) {
    case MAVLINK_MSG_ID_MISSION_REQUEST_INT: {
      mavlink_mission_request_int_t r;
      mavlink_msg_mission_request_int_decode(&msg, &r);
      if (for_us(r.target_system, r.mission_type)) {
        on_request(r.seq, now, rt_ns, out);
      }
      break;
    }
    case MAVLINK_MSG_ID_MISSION_REQUEST: {
      mavlink_mission_request_t r;
      mavlink_msg_mission_request_decode(&msg, &r);
      if (for_us(r.target_system, r.mission_type)) {
        on_request(r.seq, now, rt_ns, out);
      }
      break;
    }
    case MAVLINK_MSG_ID_MISSION_ACK: {
      mavlink_mission_ack_t a;
      mavlink_msg_mission_ack_decode(&msg, &a);
      if (active_ && for_us(a.target_system, a.mission_type)) {
        on_ack(a, now, rt_ns, out);
      }
      break;
    }
    case MAVLINK_MSG_ID_MISSION_CURRENT: {
      mavlink_mission_current_t c;
      mavlink_msg_mission_current_decode(&msg, &c);
      on_current(c);
      break;
    }
    default: break;
  }
  update_state(before, out);
}

void MissionClient::on_request(uint16_t seq, MonoTime now, uint64_t rt_ns,
                               Outbox& out) {
  if (!active_ || active_->op != MissionOp::Upload) return;
  Transfer& t = *active_;
  if (seq >= t.total) {
    ++protocol_errors_;
    return;
  }

  MissionSend m;
  m.type = MissionSend::Type::Item;
  m.target_sys = t.target_sys;
  m.target_comp = t.target_comp;
  m.item = item_for(t, seq);
  const bool already_sent = t.sent[seq];
  if (!already_sent) {
    t.sent[seq] = true;
    ++t.distinct_sent;
  }
  const bool all_out = t.distinct_sent == t.total;
  if (all_out && already_sent) t.resent_final = true;
  if (all_out) {
    send(m, "MISSION_ACK", timing_.timeout, now, out);
  } else {
    send(m, "MISSION_REQUEST_INT", timing_.item_timeout, now, out);
  }

  const unsigned decile = t.distinct_sent * 10u / t.total;
  if (decile > t.decile_published) {
    t.decile_published = decile;
    if (!t.t_in_progress_ns) t.t_in_progress_ns = rt_ns;
    auto s = status(CommandState::InProgress);
    s.progress_pct = static_cast<float>(100.0 * t.distinct_sent / t.total);
    out.statuses.push_back(std::move(s));
  }
}

void MissionClient::on_ack(const mavlink_mission_ack_t& ack, MonoTime now,
                           uint64_t rt_ns, Outbox& out) {
  const bool retried = active_->resent_final;
  const Transfer& t = *active_;
  const bool upload = t.op == MissionOp::Upload;

  const auto end = [&](CommandState st, std::string detail) {
    finish(st, ack.type, std::move(detail), rt_ns, out);
    if (retried) hold(now, Hold::Retried);
  };
  if (ack.type == MAV_MISSION_ACCEPTED) {
    if (!upload) {
      state_.item_count = 0;
      state_.current_item.reset();
      state_.mission_hash.reset();
      end(CommandState::Accepted, {});
      return;
    }
    if (t.distinct_sent != t.total) {
      // The vehicle claims a mission it never received in full.
      end(CommandState::Failed,
          std::format("vehicle accepted after {} of {} items", t.distinct_sent,
                      t.total));
      return;
    }
    state_.item_count = static_cast<uint16_t>(t.waypoints.size());
    state_.mission_hash = mission_hash(t.waypoints);
    if (ack.opaque_id != 0) state_.mission_id = ack.opaque_id;
    end(CommandState::Accepted, {});
    return;
  }

  CommandState s = CommandState::Denied;
  if (ack.type == MAV_MISSION_ERROR) s = CommandState::Failed;
  if (ack.type == MAV_MISSION_OPERATION_CANCELLED) s = CommandState::Cancelled;
  end(s, std::format("vehicle answered MISSION_ACK type {}", ack.type));
}

void MissionClient::on_current(const mavlink_mission_current_t& cur) {
  const uint16_t home = quirks_.home_items;
  state_.current_item =
      static_cast<uint16_t>(cur.seq > home ? cur.seq - home : 0);

  if (cur.total == 0) {
    // Firmware without the field: keep what an upload told us.
  } else if (cur.total == std::numeric_limits<uint16_t>::max()) {
    state_.item_count = 0;
  } else {
    const uint16_t skip = quirks_.total_includes_home ? home : 0;
    state_.item_count =
        static_cast<uint16_t>(cur.total > skip ? cur.total - skip : 0);
  }

  if (cur.mission_state >= 1 && cur.mission_state <= 5) {
    state_.run_state = static_cast<MissionRunState>(cur.mission_state);
  } else {
    state_.run_state.reset();
  }
  if (cur.mission_id != 0) state_.mission_id = cur.mission_id;

  state_.progress_pct = kNaNf;
  if (state_.run_state) {
    switch (*state_.run_state) {
      case MissionRunState::Active:
      case MissionRunState::Paused:
        if (state_.item_count && *state_.item_count > 0) {
          const double pct =
              100.0 * *state_.current_item / *state_.item_count;
          state_.progress_pct = static_cast<float>(std::min(pct, 100.0));
        }
        break;
      case MissionRunState::Complete: state_.progress_pct = 100.f; break;
      case MissionRunState::NotStarted: state_.progress_pct = 0.f; break;
      default: break;
    }
  }
}

void MissionClient::poll(MonoTime now, uint64_t rt_ns, Outbox& out) {
  if (!active_) return;
  Transfer& t = *active_;
  if (now - t.wait_since < t.wait) return;

  if (t.retries_used < timing_.retries) {
    ++t.retries_used;
    ++t.sends;
    if (t.op == MissionOp::Clear || t.distinct_sent == t.total) {
      t.resent_final = true;
    }
    t.wait_since = now;
    out.mission.push_back(t.last);
    return;
  }

  const MissionStateData before = state_;
  if (t.op == MissionOp::Upload && quirks_.cancel_supported) {
    out.mission.push_back(cancel_ack(t));
  }
  finish(CommandState::TimedOut, std::nullopt,
         std::format("no {} within {} ms after {} retries", t.expecting,
                     t.wait.count(), timing_.retries),
         rt_ns, out);
  hold(now, Hold::NoAck);
  update_state(before, out);
}

void MissionClient::cancel(std::string_view detail, MonoTime now,
                           uint64_t rt_ns, Outbox& out) {
  if (!active_) return;
  const MissionStateData before = state_;
  const Transfer& t = *active_;
  if (t.op == MissionOp::Upload && quirks_.cancel_supported) {
    out.mission.push_back(cancel_ack(t));
  }
  // The status detail is 128 bytes, and the suffix has to fit after it.
  std::size_t room = 128;
  if (t.op == MissionOp::Upload && !quirks_.atomic_upload) {
    room -= kPartialSuffix.size();
  }
  std::size_t n = std::min(detail.size(), room);
  // Do not cut a UTF-8 sequence in half.
  while (n > 0 && n < detail.size() &&
         (static_cast<uint8_t>(detail[n]) & 0xC0) == 0x80) {
    --n;
  }
  finish(CommandState::Cancelled, std::nullopt, std::string(detail.substr(0, n)),
         rt_ns, out);
  hold(now, Hold::NoAck);
  update_state(before, out);
}

MissionSend MissionClient::cancel_ack(const Transfer& t) {
  MissionSend m;
  m.type = MissionSend::Type::CancelAck;
  m.target_sys = t.target_sys;
  m.target_comp = t.target_comp;
  return m;
}

void MissionClient::hold(MonoTime now, Hold why) {
  quiet_until_ = now + timing_.quiet;
  quiet_why_ = why;
}

void MissionClient::finish(CommandState state, std::optional<uint8_t> result,
                           std::string detail, uint64_t rt_ns, Outbox& out) {
  const Transfer& t = *active_;
  const bool upload = t.op == MissionOp::Upload;
  if (upload && state != CommandState::Accepted && !quirks_.atomic_upload) {
    if (detail.empty()) {
      detail = kPartialSuffix.substr(2);
    } else {
      detail += kPartialSuffix;
    }
  }
  auto s = status(state);
  s.mission_result = result;
  s.detail = std::move(detail);
  s.t_terminal_ns = rt_ns;
  out.statuses.push_back(std::move(s));

  if (upload) {
    state_.last_upload_state = state;
    state_.last_upload_command_id = t.key.command_id;
  }
  active_.reset();
}

CommandStatusData MissionClient::status(CommandState state) const {
  const Transfer& t = *active_;
  CommandStatusData s;
  s.key = t.key;
  s.kind = t.kind;
  s.state = state;
  s.t_received_ns = t.t_received_ns;
  if (state != CommandState::Received) s.t_sent_ns = t.t_sent_ns;
  s.t_in_progress_ns = t.t_in_progress_ns;
  s.attempts = saturate(t.sends);
  return s;
}

void MissionClient::update_state(const MissionStateData& before,
                                 Outbox& out) const {
  if (!(state_ == before)) out.mission_state_changed = true;
}

}  // namespace skyrelay::vehicle
