#include "skyrelay/mav/packer.hpp"

#include "skyrelay/vehicle/command_types.hpp"

namespace skyrelay::mav {

Packer::Packer(Channel ch, uint8_t sysid, uint8_t compid)
    : ch_(ch), sysid_(sysid), compid_(compid) {}

mavlink_message_t Packer::gcs_heartbeat() {
  mavlink_message_t msg{};
  mavlink_msg_heartbeat_pack_chan(sysid_, compid_, ch_, &msg, MAV_TYPE_GCS,
                                  MAV_AUTOPILOT_INVALID, 0, 0,
                                  MAV_STATE_ACTIVE);
  return msg;
}

mavlink_message_t Packer::command_long(uint8_t target_sys, uint8_t target_comp,
                                       uint16_t command,
                                       const std::array<float, 7>& p,
                                       uint8_t confirmation) {
  mavlink_message_t msg{};
  mavlink_msg_command_long_pack_chan(sysid_, compid_, ch_, &msg, target_sys,
                                     target_comp, command, confirmation, p[0],
                                     p[1], p[2], p[3], p[4], p[5], p[6]);
  return msg;
}

mavlink_message_t Packer::command(const SendRequest& req) {
  const CommandSpec& s = req.spec;
  if (s.encoding == CommandEncoding::Long) {
    return command_long(s.target_sys, s.target_comp, s.command, s.params,
                        req.confirmation);
  }
  const auto& p = s.params;
  mavlink_message_t msg{};
  mavlink_msg_command_int_pack_chan(sysid_, compid_, ch_, &msg, s.target_sys,
                                    s.target_comp, s.frame, s.command,
                                    /*current=*/0, /*autocontinue=*/0, p[0],
                                    p[1], p[2], p[3], s.x, s.y, p[6]);
  return msg;
}

mavlink_message_t Packer::mission(const vehicle::MissionSend& m) {
  using Type = vehicle::MissionSend::Type;
  mavlink_message_t msg{};
  switch (m.type) {
    case Type::Count:
      mavlink_msg_mission_count_pack_chan(sysid_, compid_, ch_, &msg,
                                          m.target_sys, m.target_comp, m.count,
                                          MAV_MISSION_TYPE_MISSION, 0);
      break;
    case Type::Item: {
      mavlink_mission_item_int_t item = m.item;
      item.target_system = m.target_sys;
      item.target_component = m.target_comp;
      item.mission_type = MAV_MISSION_TYPE_MISSION;
      mavlink_msg_mission_item_int_encode_chan(sysid_, compid_, ch_, &msg,
                                               &item);
      break;
    }
    case Type::ClearAll:
      mavlink_msg_mission_clear_all_pack_chan(sysid_, compid_, ch_, &msg,
                                              m.target_sys, m.target_comp,
                                              MAV_MISSION_TYPE_MISSION);
      break;
    case Type::CancelAck:
      mavlink_msg_mission_ack_pack_chan(
          sysid_, compid_, ch_, &msg, m.target_sys, m.target_comp,
          MAV_MISSION_OPERATION_CANCELLED, MAV_MISSION_TYPE_MISSION, 0);
      break;
  }
  return msg;
}

std::vector<uint8_t> Packer::serialize(const mavlink_message_t& msg) {
  std::vector<uint8_t> buf(MAVLINK_MAX_PACKET_LEN);
  const uint16_t n = mavlink_msg_to_send_buffer(buf.data(), &msg);
  buf.resize(n);
  return buf;
}

}  // namespace skyrelay::mav
