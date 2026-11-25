#include <gtest/gtest.h>

#include <bit>
#include <cmath>
#include <cstring>
#include <limits>
#include <optional>
#include <stdexcept>
#include <string>
#include <vector>

#include "skyrelay/vehicle/mission_client.hpp"

using namespace skyrelay;
using namespace skyrelay::vehicle;
using std::chrono::milliseconds;

namespace {

constexpr uint8_t kGcs = 245;
constexpr uint8_t kSys = 1;
constexpr uint8_t kComp = 1;

const MonoTime t0{};
MonoTime at(int ms) { return t0 + milliseconds{ms}; }
uint64_t rt(int ms) {
  return 1'700'000'000'000'000'000ull + static_cast<uint64_t>(ms) * 1'000'000;
}

using S = CommandState;
using T = MissionSend::Type;

std::vector<Waypoint> waypoints(int n) {
  std::vector<Waypoint> w;
  for (int i = 0; i < n; ++i) {
    Waypoint p;
    p.lat_deg = 47.397742 + 0.001 * i;
    p.lon_deg = 8.546934 - 0.002 * i;
    p.alt_rel_home_m = 10.f + static_cast<float>(i);
    w.push_back(p);
  }
  return w;
}

CommandRequestData request(uint64_t id, int n,
                           CommandKind kind = CommandKind::MissionUpload) {
  CommandRequestData r;
  r.key = {2, 1, id};
  r.kind = kind;
  r.waypoints = waypoints(n);
  return r;
}

mavlink_message_t request_int(uint16_t seq, uint8_t target = kGcs,
                              uint8_t mission_type = 0) {
  mavlink_message_t m{};
  mavlink_msg_mission_request_int_pack(kSys, kComp, &m, target, 190, seq,
                                       mission_type);
  return m;
}

mavlink_message_t request_legacy(uint16_t seq) {
  mavlink_message_t m{};
  mavlink_msg_mission_request_pack(kSys, kComp, &m, kGcs, 190, seq, 0);
  return m;
}

mavlink_message_t mission_ack(uint8_t type, uint8_t target = kGcs,
                              uint8_t mission_type = 0, uint32_t opaque = 0) {
  mavlink_message_t m{};
  mavlink_msg_mission_ack_pack(kSys, kComp, &m, target, 190, type, mission_type,
                               opaque);
  return m;
}

mavlink_message_t current(uint16_t seq, uint16_t total, uint8_t state,
                          uint32_t id = 0) {
  mavlink_message_t m{};
  mavlink_msg_mission_current_pack(kSys, kComp, &m, seq, total, state, 0, id, 0,
                                   0);
  return m;
}

std::vector<S> states(const Outbox& out) {
  std::vector<S> s;
  for (const auto& st : out.statuses) s.push_back(st.state);
  return s;
}

struct Fixture {
  MissionClient c;
  Outbox out;

  explicit Fixture(MissionQuirks q = {}) { c.set_quirks(q); }

  void upload(int n, int ms = 0, uint64_t id = 7) {
    out = {};
    c.start_upload(request(id, n), kSys, kComp, at(ms), rt(ms), out);
  }
  void msg(const mavlink_message_t& m, int ms) {
    out = {};
    c.on_message(m, kGcs, at(ms), rt(ms), out);
  }
  void poll(int ms) {
    out = {};
    c.poll(at(ms), rt(ms), out);
  }
};

}  // namespace

TEST(MissionClient, UploadHappyPath) {
  Fixture f;
  const auto wps = waypoints(3);
  f.upload(3);

  ASSERT_EQ(states(f.out), (std::vector<S>{S::Received, S::Sent}));
  EXPECT_EQ(f.out.statuses[0].key, (CommandKey{2, 1, 7}));
  EXPECT_EQ(f.out.statuses[0].kind, CommandKind::MissionUpload);
  EXPECT_EQ(f.out.statuses[0].t_received_ns, rt(0));
  EXPECT_EQ(f.out.statuses[1].t_sent_ns, rt(0));
  EXPECT_EQ(f.out.statuses[1].attempts, 1);
  ASSERT_EQ(f.out.mission.size(), 1u);
  EXPECT_EQ(f.out.mission[0].type, T::Count);
  EXPECT_EQ(f.out.mission[0].count, 3);
  EXPECT_EQ(f.out.mission[0].target_sys, kSys);
  EXPECT_EQ(f.out.mission[0].target_comp, kComp);
  EXPECT_TRUE(f.c.busy());
  EXPECT_FALSE(f.out.mission_state_changed);

  const float expected_pct[] = {100.f / 3, 200.f / 3, 100.f};
  for (uint16_t i = 0; i < 3; ++i) {
    f.msg(request_int(i), 10 + 10 * i);
    ASSERT_EQ(f.out.mission.size(), 1u);
    const auto& it = f.out.mission[0];
    EXPECT_EQ(it.type, T::Item);
    EXPECT_EQ(it.item.seq, i);
    EXPECT_EQ(it.item.frame, MAV_FRAME_GLOBAL_RELATIVE_ALT);
    EXPECT_EQ(it.item.command, MAV_CMD_NAV_WAYPOINT);
    EXPECT_EQ(it.item.current, 0);
    EXPECT_EQ(it.item.autocontinue, 1);
    EXPECT_EQ(it.item.x, std::lround(wps[i].lat_deg * 1e7));
    EXPECT_EQ(it.item.y, std::lround(wps[i].lon_deg * 1e7));
    EXPECT_FLOAT_EQ(it.item.z, wps[i].alt_rel_home_m);
    EXPECT_EQ(it.item.param1, 0.f);
    EXPECT_EQ(it.item.param2, 0.f);
    EXPECT_EQ(it.item.param3, 0.f);
    EXPECT_TRUE(std::isnan(it.item.param4));
    ASSERT_EQ(states(f.out), std::vector<S>{S::InProgress});
    EXPECT_FLOAT_EQ(f.out.statuses[0].progress_pct, expected_pct[i]);
    EXPECT_EQ(f.out.statuses[0].t_in_progress_ns, rt(10));
    EXPECT_EQ(f.out.statuses[0].attempts, i + 2);
  }

  f.msg(mission_ack(0), 100);
  ASSERT_EQ(states(f.out), std::vector<S>{S::Accepted});
  EXPECT_EQ(f.out.statuses[0].mission_result, std::optional<uint8_t>{0});
  EXPECT_EQ(f.out.statuses[0].t_terminal_ns, rt(100));
  EXPECT_FALSE(f.out.statuses[0].mav_result);
  EXPECT_TRUE(f.out.mission_state_changed);
  EXPECT_FALSE(f.c.busy());

  const auto& s = f.c.state();
  EXPECT_EQ(s.item_count, std::optional<uint16_t>{3});
  EXPECT_EQ(s.mission_hash, std::optional<uint64_t>{mission_hash(wps)});
  EXPECT_EQ(s.last_upload_state, std::optional<CommandState>{S::Accepted});
  EXPECT_EQ(s.last_upload_command_id, std::optional<uint64_t>{7});
  EXPECT_FALSE(s.mission_id);
}

TEST(MissionClient, HoldAndRadiusGoIntoTheItem) {
  Fixture f;
  auto req = request(7, 1);
  req.waypoints[0].hold_s = 4.f;
  req.waypoints[0].acceptance_radius_m = 2.5f;
  f.out = {};
  f.c.start_upload(req, kSys, kComp, at(0), rt(0), f.out);
  f.msg(request_int(0), 5);
  EXPECT_EQ(f.out.mission[0].item.param1, 4.f);
  EXPECT_EQ(f.out.mission[0].item.param2, 2.5f);
}

TEST(MissionClient, AcceptedUploadTakesMissionIdFromTheAck) {
  Fixture f;
  f.upload(1);
  f.msg(request_int(0), 5);
  f.msg(mission_ack(0, kGcs, 0, 4242), 10);
  EXPECT_EQ(f.c.state().mission_id, std::optional<uint32_t>{4242});
}

TEST(MissionClient, ProgressStepsEveryTenPercent) {
  Fixture f;
  f.upload(25);
  std::vector<float> pct;
  for (uint16_t i = 0; i < 25; ++i) {
    f.msg(request_int(i), 10 + i);
    for (const auto& s : f.out.statuses) {
      EXPECT_EQ(s.state, S::InProgress);
      pct.push_back(s.progress_pct);
    }
  }
  // 10 % steps of 25 items: distinct counts 3, 5, 8, 10, 13, 15, 18, 20, 23, 25.
  const std::vector<float> want = {12.f, 20.f, 32.f, 40.f, 52.f,
                                   60.f, 72.f, 80.f, 92.f, 100.f};
  ASSERT_EQ(pct.size(), want.size());
  for (size_t i = 0; i < want.size(); ++i) EXPECT_FLOAT_EQ(pct[i], want[i]);
}

TEST(MissionClient, RerequestPublishesNoProgress) {
  Fixture f;
  f.upload(3);
  f.msg(request_int(0), 5);
  EXPECT_EQ(states(f.out), std::vector<S>{S::InProgress});
  f.msg(request_int(0), 10);
  EXPECT_TRUE(f.out.statuses.empty());
  EXPECT_EQ(f.out.mission.size(), 1u);
}

TEST(MissionClient, CountRetriedThenTimesOut) {
  Fixture f;
  f.upload(3);
  f.poll(1499);
  EXPECT_TRUE(f.out.mission.empty());
  for (int i = 1; i <= 5; ++i) {
    f.poll(1500 * i);
    ASSERT_EQ(f.out.mission.size(), 1u) << i;
    EXPECT_EQ(f.out.mission[0].type, T::Count);
    EXPECT_EQ(f.out.mission[0].count, 3);
    EXPECT_TRUE(f.out.statuses.empty());
  }
  f.poll(8999);
  EXPECT_TRUE(f.out.mission.empty());
  EXPECT_TRUE(f.out.statuses.empty());

  f.poll(9000);
  ASSERT_EQ(states(f.out), std::vector<S>{S::TimedOut});
  EXPECT_EQ(f.out.statuses[0].detail,
            "no MISSION_REQUEST_INT within 1500 ms after 5 retries");
  EXPECT_EQ(f.out.statuses[0].attempts, 6);
  EXPECT_EQ(f.out.statuses[0].t_terminal_ns, rt(9000));
  EXPECT_FALSE(f.out.statuses[0].mission_result);
  ASSERT_EQ(f.out.mission.size(), 1u);
  EXPECT_EQ(f.out.mission[0].type, T::CancelAck);
  EXPECT_FALSE(f.c.busy());
  EXPECT_EQ(f.c.state().last_upload_state,
            std::optional<CommandState>{S::TimedOut});
  EXPECT_TRUE(f.out.mission_state_changed);
}

TEST(MissionClient, TimeoutSendsNoCancelWhereUnsupported) {
  Fixture f(MissionQuirks{0, false, true, false});
  f.upload(1);
  for (int i = 1; i <= 6; ++i) f.poll(1500 * i);
  EXPECT_EQ(states(f.out), std::vector<S>{S::TimedOut});
  EXPECT_TRUE(f.out.mission.empty());
}

TEST(MissionClient, ItemResentAfter250ms) {
  Fixture f;
  f.upload(3);
  f.msg(request_int(0), 100);
  f.msg(request_int(1), 200);  // item 1 sent at T = 200
  f.poll(449);
  EXPECT_TRUE(f.out.mission.empty());
  for (int i = 1; i <= 5; ++i) {
    f.poll(200 + 250 * i);
    ASSERT_EQ(f.out.mission.size(), 1u) << i;
    EXPECT_EQ(f.out.mission[0].type, T::Item);
    EXPECT_EQ(f.out.mission[0].item.seq, 1);
  }
  f.poll(200 + 1499);
  EXPECT_TRUE(f.out.statuses.empty());
  f.poll(200 + 1500);
  ASSERT_EQ(states(f.out), std::vector<S>{S::TimedOut});
  EXPECT_EQ(f.out.statuses[0].detail,
            "no MISSION_REQUEST_INT within 250 ms after 5 retries");
}

TEST(MissionClient, AckWaitAfterTheLastItemUsesTheLongTimeout) {
  Fixture f;
  f.upload(2);
  f.msg(request_int(0), 0);
  f.msg(request_int(1), 10);  // every item sent
  f.poll(10 + 250);
  EXPECT_TRUE(f.out.mission.empty());
  f.poll(10 + 1500);
  ASSERT_EQ(f.out.mission.size(), 1u);
  EXPECT_EQ(f.out.mission[0].item.seq, 1);
  for (int i = 2; i <= 5; ++i) f.poll(10 + 1500 * i);
  f.poll(10 + 1500 * 6);
  ASSERT_EQ(states(f.out), std::vector<S>{S::TimedOut});
  EXPECT_EQ(f.out.statuses[0].detail,
            "no MISSION_ACK within 1500 ms after 5 retries");
}

TEST(MissionClient, RetriesStartOverAfterAProgressingRequest) {
  Fixture f;
  f.upload(3);
  for (int i = 1; i <= 5; ++i) f.poll(1500 * i);
  f.msg(request_int(0), 7600);
  f.poll(7600 + 250);
  EXPECT_EQ(f.out.mission.size(), 1u);
  EXPECT_TRUE(f.out.statuses.empty());
}

TEST(MissionClient, OutOfOrderAndDuplicateRequests) {
  Fixture f;
  f.upload(3);
  const uint16_t order[] = {0, 0, 2, 1, 2};
  int t = 10;
  for (uint16_t seq : order) {
    f.msg(request_int(seq), t += 10);
    ASSERT_EQ(f.out.mission.size(), 1u);
    EXPECT_EQ(f.out.mission[0].type, T::Item);
    EXPECT_EQ(f.out.mission[0].item.seq, seq);
  }
  EXPECT_EQ(f.c.protocol_errors(), 0u);

  f.msg(request_int(7), 100);
  EXPECT_TRUE(f.out.mission.empty());
  EXPECT_TRUE(f.out.statuses.empty());
  EXPECT_EQ(f.c.protocol_errors(), 1u);
  EXPECT_TRUE(f.c.busy());

  f.msg(request_legacy(1), 110);
  ASSERT_EQ(f.out.mission.size(), 1u);
  EXPECT_EQ(f.out.mission[0].item.seq, 1);

  f.msg(mission_ack(0), 120);
  ASSERT_EQ(states(f.out), std::vector<S>{S::Accepted});
  EXPECT_EQ(f.out.statuses[0].attempts, 7);
}

TEST(MissionClient, EarlyAcceptIsFailure) {
  Fixture f;
  f.upload(3);
  f.msg(request_int(0), 10);
  f.msg(mission_ack(0), 20);
  ASSERT_EQ(states(f.out), std::vector<S>{S::Failed});
  EXPECT_EQ(f.out.statuses[0].detail, "vehicle accepted after 1 of 3 items");
  EXPECT_EQ(f.out.statuses[0].mission_result, std::optional<uint8_t>{0});
  EXPECT_FALSE(f.c.state().mission_hash);
  EXPECT_EQ(f.c.state().last_upload_state,
            std::optional<CommandState>{S::Failed});
  EXPECT_FALSE(f.c.busy());
}

TEST(MissionClient, AckTypesMapToStates) {
  struct Case {
    uint8_t type;
    CommandState state;
  };
  const Case cases[] = {{4, S::Denied},
                        {1, S::Failed},
                        {15, S::Cancelled},
                        {14, S::Denied},
                        {13, S::Denied}};
  for (const auto& tc : cases) {
    Fixture f;
    f.upload(3);
    f.msg(request_int(0), 10);
    f.msg(mission_ack(tc.type), 20);
    ASSERT_EQ(states(f.out), std::vector<S>{tc.state}) << int(tc.type);
    EXPECT_EQ(f.out.statuses[0].mission_result,
              std::optional<uint8_t>{tc.type});
    EXPECT_EQ(f.out.statuses[0].detail,
              "vehicle answered MISSION_ACK type " + std::to_string(tc.type));
    EXPECT_EQ(f.c.state().last_upload_state,
              std::optional<CommandState>{tc.state});
    EXPECT_FALSE(f.c.state().mission_hash);
    EXPECT_FALSE(f.c.busy());
  }
}

TEST(MissionClient, IgnoresOtherMissionTypesAndSystems) {
  Fixture f;
  f.upload(3);
  f.msg(mission_ack(0, kGcs, 1), 10);
  EXPECT_TRUE(f.out.statuses.empty());
  f.msg(mission_ack(0, 200), 20);
  EXPECT_TRUE(f.out.statuses.empty());
  f.msg(request_int(0, 200), 30);
  EXPECT_TRUE(f.out.mission.empty());
  f.msg(request_int(0, kGcs, 1), 40);
  EXPECT_TRUE(f.out.mission.empty());
  EXPECT_TRUE(f.c.busy());
  EXPECT_EQ(f.c.protocol_errors(), 0u);

  // Target 0 is a broadcast.
  f.msg(mission_ack(1, 0), 50);
  EXPECT_EQ(states(f.out), std::vector<S>{S::Failed});
}

TEST(MissionClient, HomeItemQuirk) {
  Fixture f(MissionQuirks{1, false, true, true});
  const auto wps = waypoints(3);
  f.upload(3);
  ASSERT_EQ(f.out.mission.size(), 1u);
  EXPECT_EQ(f.out.mission[0].count, 4);

  f.msg(request_int(0), 10);
  const auto& home = f.out.mission[0].item;
  EXPECT_EQ(home.seq, 0);
  EXPECT_EQ(home.frame, MAV_FRAME_GLOBAL);
  EXPECT_EQ(home.command, MAV_CMD_NAV_WAYPOINT);
  EXPECT_EQ(home.x, std::lround(wps[0].lat_deg * 1e7));
  EXPECT_EQ(home.y, std::lround(wps[0].lon_deg * 1e7));
  EXPECT_EQ(home.z, 0.f);
  EXPECT_EQ(home.param1, 0.f);
  EXPECT_EQ(home.param2, 0.f);
  EXPECT_EQ(home.param3, 0.f);
  EXPECT_EQ(home.param4, 0.f);
  // 1 of 4 items is 25 %.
  EXPECT_FLOAT_EQ(f.out.statuses[0].progress_pct, 25.f);

  f.msg(request_int(1), 20);
  const auto& first = f.out.mission[0].item;
  EXPECT_EQ(first.seq, 1);
  EXPECT_EQ(first.frame, MAV_FRAME_GLOBAL_RELATIVE_ALT);
  EXPECT_EQ(first.x, std::lround(wps[0].lat_deg * 1e7));
  EXPECT_FLOAT_EQ(first.z, wps[0].alt_rel_home_m);

  f.msg(request_int(4), 30);
  EXPECT_TRUE(f.out.mission.empty());
  EXPECT_EQ(f.c.protocol_errors(), 1u);

  f.msg(request_int(2), 40);
  f.msg(request_int(3), 50);
  f.msg(mission_ack(0), 60);
  EXPECT_EQ(states(f.out), std::vector<S>{S::Accepted});
  EXPECT_EQ(f.c.state().item_count, std::optional<uint16_t>{3});
}

TEST(MissionClient, NonAtomicFailureSaysPartial) {
  const std::string suffix = "; non-atomic upload: a partial mission may remain";
  {
    Fixture f(MissionQuirks{0, false, false, true});
    f.upload(4);
    f.msg(request_int(0), 10);
    f.msg(request_int(1), 20);
    f.msg(mission_ack(4), 30);
    ASSERT_EQ(states(f.out), std::vector<S>{S::Denied});
    const auto& d = f.out.statuses[0].detail;
    ASSERT_GT(d.size(), suffix.size());
    EXPECT_EQ(d.substr(d.size() - suffix.size()), suffix);
  }
  {
    Fixture f;
    f.upload(4);
    f.msg(request_int(0), 10);
    f.msg(request_int(1), 20);
    f.msg(mission_ack(4), 30);
    EXPECT_EQ(f.out.statuses[0].detail.find("non-atomic"), std::string::npos);
  }
  {
    Fixture f(MissionQuirks{0, false, false, true});
    f.upload(2);
    f.msg(request_int(0), 10);
    f.msg(request_int(1), 20);
    f.msg(mission_ack(0), 30);
    EXPECT_EQ(f.out.statuses[0].detail, "");
  }
}

TEST(MissionClient, NonAtomicTimeoutAndCancelSaySo) {
  Fixture f(MissionQuirks{0, false, false, true});
  f.upload(2);
  for (int i = 1; i <= 6; ++i) f.poll(1500 * i);
  EXPECT_EQ(f.out.statuses[0].detail,
            "no MISSION_REQUEST_INT within 1500 ms after 5 retries; "
            "non-atomic upload: a partial mission may remain");

  f.upload(2, 20000);
  f.out = {};
  f.c.cancel("link lost", at(20100), rt(20100), f.out);
  EXPECT_EQ(f.out.statuses[0].detail,
            "link lost; non-atomic upload: a partial mission may remain");
}

TEST(MissionClient, LongestDetailsFitTheStatusField) {
  const std::string suffix = "; non-atomic upload: a partial mission may remain";
  MissionTiming slow;
  slow.timeout = milliseconds{99999};
  MissionClient c(slow);
  c.set_quirks(MissionQuirks{0, false, false, true});
  Outbox out;
  c.start_upload(request(1, 1), kSys, kComp, at(0), rt(0), out);
  for (int i = 1; i <= 6; ++i) {
    out = {};
    c.poll(at(99999 * i), rt(99999 * i), out);
  }
  ASSERT_EQ(states(out), std::vector<S>{S::TimedOut});
  EXPECT_LE(out.statuses[0].detail.size(), 128u);

  // An early accept with 5-digit counts.
  MissionClient d;
  d.set_quirks(MissionQuirks{0, false, false, true});
  out = {};
  auto big = request(2, 0);
  big.waypoints.assign(10000, waypoints(1)[0]);
  d.start_upload(big, kSys, kComp, at(0), rt(0), out);
  out = {};
  d.on_message(request_int(0), kGcs, at(1), rt(1), out);
  out = {};
  d.on_message(mission_ack(0), kGcs, at(2), rt(2), out);
  ASSERT_EQ(states(out), std::vector<S>{S::Failed});
  EXPECT_EQ(out.statuses[0].detail,
            "vehicle accepted after 1 of 10000 items" + suffix);
  EXPECT_LE(out.statuses[0].detail.size(), 128u);

  MissionClient e;
  e.set_quirks(MissionQuirks{0, false, false, true});
  big.waypoints.assign(65000, waypoints(1)[0]);
  out = {};
  e.start_upload(big, kSys, kComp, at(0), rt(0), out);
  out = {};
  e.on_message(request_int(0), kGcs, at(1), rt(1), out);
  out = {};
  e.on_message(mission_ack(0), kGcs, at(2), rt(2), out);
  EXPECT_LE(out.statuses[0].detail.size(), 128u);
  EXPECT_NE(out.statuses[0].detail.find("1 of 65000"), std::string::npos);
}

TEST(MissionClient, ClearAll) {
  Fixture f;
  // Give the state something to drop.
  f.upload(2);
  f.msg(request_int(0), 10);
  f.msg(request_int(1), 20);
  f.msg(mission_ack(0), 30);
  f.msg(current(1, 2, 3, 9), 40);
  ASSERT_TRUE(f.c.state().mission_hash);
  ASSERT_TRUE(f.c.state().current_item);

  f.out = {};
  f.c.start_clear(request(8, 0, CommandKind::MissionClear), kSys, kComp,
                  at(100), rt(100), f.out);
  ASSERT_EQ(states(f.out), (std::vector<S>{S::Received, S::Sent}));
  EXPECT_EQ(f.out.statuses[0].kind, CommandKind::MissionClear);
  ASSERT_EQ(f.out.mission.size(), 1u);
  EXPECT_EQ(f.out.mission[0].type, T::ClearAll);
  EXPECT_EQ(f.out.mission[0].target_sys, kSys);

  f.poll(100 + 1500);
  ASSERT_EQ(f.out.mission.size(), 1u);
  EXPECT_EQ(f.out.mission[0].type, T::ClearAll);

  // Requests mean nothing during a clear.
  f.msg(request_int(0), 1700);
  EXPECT_TRUE(f.out.mission.empty());
  EXPECT_EQ(f.c.protocol_errors(), 0u);

  f.msg(mission_ack(0), 1800);
  ASSERT_EQ(states(f.out), std::vector<S>{S::Accepted});
  EXPECT_EQ(f.out.statuses[0].mission_result, std::optional<uint8_t>{0});
  EXPECT_TRUE(f.out.mission_state_changed);
  const auto& s = f.c.state();
  EXPECT_EQ(s.item_count, std::optional<uint16_t>{0});
  EXPECT_FALSE(s.current_item);
  EXPECT_FALSE(s.mission_hash);
  // A clear is not an upload.
  EXPECT_EQ(s.last_upload_command_id, std::optional<uint64_t>{7});
}

TEST(MissionClient, ClearTimeoutNamesTheAck) {
  Fixture f;
  f.out = {};
  f.c.start_clear(request(8, 0, CommandKind::MissionClear), kSys, kComp,
                  at(0), rt(0), f.out);
  for (int i = 1; i <= 6; ++i) f.poll(1500 * i);
  ASSERT_EQ(states(f.out), std::vector<S>{S::TimedOut});
  EXPECT_EQ(f.out.statuses[0].detail,
            "no MISSION_ACK within 1500 ms after 5 retries");
  EXPECT_TRUE(f.out.mission.empty());  // there is no upload to cancel
  EXPECT_FALSE(f.c.state().last_upload_state);
}

TEST(MissionClient, MissionCurrentUpdatesState) {
  Fixture f;
  f.msg(current(2, 5, 3, 77), 0);
  auto s = f.c.state();
  EXPECT_EQ(s.current_item, std::optional<uint16_t>{2});
  EXPECT_EQ(s.item_count, std::optional<uint16_t>{5});
  EXPECT_EQ(s.run_state, std::optional<MissionRunState>{MissionRunState::Active});
  EXPECT_FLOAT_EQ(s.progress_pct, 40.f);
  EXPECT_EQ(s.mission_id, std::optional<uint32_t>{77});
  EXPECT_TRUE(f.out.mission_state_changed);
  EXPECT_TRUE(f.out.statuses.empty());

  f.msg(current(2, 5, 3, 77), 10);
  EXPECT_FALSE(f.out.mission_state_changed);

  f.msg(current(3, 5, 4), 20);
  EXPECT_EQ(f.c.state().run_state,
            std::optional<MissionRunState>{MissionRunState::Paused});
  EXPECT_FLOAT_EQ(f.c.state().progress_pct, 60.f);
  EXPECT_EQ(f.c.state().mission_id, std::optional<uint32_t>{77});

  f.msg(current(5, 5, 5), 30);
  EXPECT_EQ(f.c.state().run_state,
            std::optional<MissionRunState>{MissionRunState::Complete});
  EXPECT_FLOAT_EQ(f.c.state().progress_pct, 100.f);

  f.msg(current(0, 5, 2), 40);
  EXPECT_EQ(f.c.state().run_state,
            std::optional<MissionRunState>{MissionRunState::NotStarted});
  EXPECT_FLOAT_EQ(f.c.state().progress_pct, 0.f);

  // total 0 means the firmware does not say; the count is kept.
  f.msg(current(0, 0, 1), 50);
  EXPECT_EQ(f.c.state().run_state,
            std::optional<MissionRunState>{MissionRunState::None});
  EXPECT_TRUE(std::isnan(f.c.state().progress_pct));
  EXPECT_EQ(f.c.state().item_count, std::optional<uint16_t>{5});

  f.msg(current(0, 4, 0), 60);
  EXPECT_EQ(f.c.state().item_count, std::optional<uint16_t>{4});
  EXPECT_FALSE(f.c.state().run_state);
  EXPECT_TRUE(std::isnan(f.c.state().progress_pct));

  f.msg(current(0, std::numeric_limits<uint16_t>::max(), 3), 70);
  EXPECT_EQ(f.c.state().item_count, std::optional<uint16_t>{0});
  EXPECT_TRUE(std::isnan(f.c.state().progress_pct));
}

TEST(MissionClient, MissionCurrentHonoursHomeQuirks) {
  Fixture f(MissionQuirks{1, true, true, true});
  f.msg(current(3, 5, 3), 0);
  EXPECT_EQ(f.c.state().current_item, std::optional<uint16_t>{2});
  EXPECT_EQ(f.c.state().item_count, std::optional<uint16_t>{4});
  EXPECT_FLOAT_EQ(f.c.state().progress_pct, 50.f);

  f.msg(current(0, 5, 2), 10);
  EXPECT_EQ(f.c.state().current_item, std::optional<uint16_t>{0});

  Fixture g(MissionQuirks{1, false, true, true});
  g.msg(current(3, 5, 3), 0);
  EXPECT_EQ(g.c.state().item_count, std::optional<uint16_t>{5});
}

TEST(MissionClient, CancelSendsAckOnlyWhereSupported) {
  for (bool supported : {true, false}) {
    Fixture f(MissionQuirks{0, false, true, supported});
    f.upload(3);
    f.out = {};
    f.c.cancel("bridge shutting down", at(50), rt(50), f.out);
    ASSERT_EQ(states(f.out), std::vector<S>{S::Cancelled});
    EXPECT_EQ(f.out.statuses[0].detail, "bridge shutting down");
    EXPECT_EQ(f.out.statuses[0].t_terminal_ns, rt(50));
    EXPECT_FALSE(f.out.statuses[0].mission_result);
    ASSERT_EQ(f.out.mission.size(), supported ? 1u : 0u);
    if (supported) {
      EXPECT_EQ(f.out.mission[0].type, T::CancelAck);
    }
    EXPECT_FALSE(f.c.busy());
    EXPECT_EQ(f.c.state().last_upload_state,
              std::optional<CommandState>{S::Cancelled});
  }
}

TEST(MissionClient, CancelWithNothingActiveDoesNothing) {
  Fixture f;
  f.out = {};
  f.c.cancel("x", at(0), rt(0), f.out);
  EXPECT_TRUE(f.out.statuses.empty());
  EXPECT_TRUE(f.out.mission.empty());
}

TEST(MissionClient, SecondStartDuringATransferIsBusy) {
  Fixture f;
  f.upload(3);
  f.out = {};
  f.c.start_upload(request(8, 2), kSys, kComp, at(10), rt(10), f.out);
  ASSERT_EQ(states(f.out), (std::vector<S>{S::Received, S::RejectedBusy}));
  EXPECT_EQ(f.out.statuses[1].detail, "a mission transfer is in progress");
  EXPECT_EQ(f.out.statuses[1].key.command_id, 8u);
  EXPECT_TRUE(f.out.mission.empty());

  f.out = {};
  f.c.start_clear(request(9, 0, CommandKind::MissionClear), kSys, kComp,
                  at(20), rt(20), f.out);
  EXPECT_EQ(states(f.out), (std::vector<S>{S::Received, S::RejectedBusy}));

  // The first transfer carries on undisturbed.
  f.msg(request_int(0), 30);
  EXPECT_EQ(f.out.mission[0].item.seq, 0);
}

TEST(MissionClient, QuietPeriodAfterATimeout) {
  Fixture f;
  f.upload(2);
  for (int i = 1; i <= 6; ++i) f.poll(1500 * i);
  ASSERT_EQ(states(f.out), std::vector<S>{S::TimedOut});
  EXPECT_FALSE(f.c.busy());

  f.upload(2, 9000 + 699, 8);
  ASSERT_EQ(states(f.out), (std::vector<S>{S::Received, S::RejectedBusy}));
  EXPECT_EQ(f.out.statuses[1].detail,
            "a mission transfer ended without an ack; waiting 700 ms for late "
            "replies");
  EXPECT_TRUE(f.out.mission.empty());
  EXPECT_FALSE(f.c.busy());

  f.out = {};
  f.c.start_clear(request(9, 0, CommandKind::MissionClear), kSys, kComp,
                  at(9500), rt(9500), f.out);
  EXPECT_EQ(f.out.statuses[1].state, S::RejectedBusy);

  f.upload(2, 9000 + 700, 10);
  EXPECT_EQ(states(f.out), (std::vector<S>{S::Received, S::Sent}));
  EXPECT_TRUE(f.c.busy());
}

TEST(MissionClient, QuietPeriodAfterACancel) {
  Fixture f;
  f.upload(2);
  f.out = {};
  f.c.cancel("stop", at(100), rt(100), f.out);
  f.upload(2, 799, 8);
  EXPECT_EQ(f.out.statuses[1].state, S::RejectedBusy);
  f.upload(2, 800, 9);
  EXPECT_EQ(states(f.out), (std::vector<S>{S::Received, S::Sent}));
}

TEST(MissionClient, QuietPeriodFollowsTheTiming) {
  MissionTiming t;
  t.quiet = milliseconds{300};
  MissionClient c(t);
  Outbox out;
  c.start_clear(request(1, 0, CommandKind::MissionClear), kSys, kComp, at(0),
                rt(0), out);
  for (int i = 1; i <= 6; ++i) {
    out = {};
    c.poll(at(1500 * i), rt(1500 * i), out);
  }
  out = {};
  c.start_clear(request(2, 0, CommandKind::MissionClear), kSys, kComp,
                at(9100), rt(9100), out);
  ASSERT_EQ(out.statuses.size(), 2u);
  EXPECT_EQ(out.statuses[1].detail,
            "a mission transfer ended without an ack; waiting 300 ms for late "
            "replies");
  out = {};
  c.start_clear(request(3, 0, CommandKind::MissionClear), kSys, kComp,
                at(9300), rt(9300), out);
  EXPECT_EQ(states(out), (std::vector<S>{S::Received, S::Sent}));
}

TEST(MissionClient, StaleAckDuringTheQuietPeriodChangesNothing) {
  Fixture f;
  f.upload(2);
  for (int i = 1; i <= 6; ++i) f.poll(1500 * i);
  const MissionStateData before = f.c.state();

  f.msg(mission_ack(0), 9100);
  EXPECT_TRUE(f.out.statuses.empty());
  EXPECT_TRUE(f.out.mission.empty());
  EXPECT_FALSE(f.out.mission_state_changed);
  EXPECT_EQ(f.c.state(), before);

  f.msg(request_int(0), 9200);
  EXPECT_TRUE(f.out.mission.empty());
  EXPECT_EQ(f.c.protocol_errors(), 0u);
}

TEST(MissionClient, NoQuietPeriodAfterAnAck) {
  for (uint8_t type : {uint8_t{0}, uint8_t{4}, uint8_t{1}, uint8_t{15}}) {
    Fixture f;
    f.upload(1);
    f.msg(request_int(0), 10);
    f.msg(mission_ack(type), 20);
    ASSERT_EQ(f.out.statuses.size(), 1u);
    f.upload(1, 21, 8);
    EXPECT_EQ(states(f.out), (std::vector<S>{S::Received, S::Sent}))
        << int(type);
  }
}

TEST(MissionClient, MessagesWhileIdleAreIgnored) {
  Fixture f;
  const mavlink_message_t msgs[] = {mission_ack(0), request_int(0),
                                    request_legacy(0)};
  int t = 0;
  for (const auto& m : msgs) {
    f.msg(m, t += 10);
    EXPECT_TRUE(f.out.statuses.empty());
    EXPECT_TRUE(f.out.mission.empty());
    EXPECT_FALSE(f.out.mission_state_changed);
    EXPECT_EQ(f.c.protocol_errors(), 0u);
  }
  f.poll(5000);
  EXPECT_TRUE(f.out.statuses.empty());
}

TEST(MissionClient, MissionCurrentWithoutTotalKeepsAnUploadsCount) {
  Fixture f;
  f.upload(2);
  f.msg(request_int(0), 10);
  f.msg(request_int(1), 20);
  f.msg(mission_ack(0), 30);
  f.msg(current(0, 0, 0), 40);
  EXPECT_EQ(f.c.state().item_count, std::optional<uint16_t>{2});
  f.msg(current(0, 0, 0), 50);
  EXPECT_FALSE(f.out.mission_state_changed);
  EXPECT_EQ(f.c.state().item_count, std::optional<uint16_t>{2});
}

TEST(MissionClient, MissionCurrentDuringATransferStillUpdatesState) {
  Fixture f;
  f.upload(2);
  f.msg(current(1, 3, 3), 10);
  EXPECT_TRUE(f.out.mission_state_changed);
  EXPECT_EQ(f.c.state().item_count, std::optional<uint16_t>{3});
  EXPECT_TRUE(f.c.busy());
}

TEST(MissionClient, EmptyMissionIsInvalid) {
  Fixture f;
  f.upload(0);
  ASSERT_EQ(states(f.out), (std::vector<S>{S::Received, S::RejectedInvalid}));
  EXPECT_FALSE(f.c.busy());
  EXPECT_TRUE(f.out.mission.empty());
}

TEST(MissionClient, TooLongAMissionIsInvalid) {
  Fixture f(MissionQuirks{1, false, true, true});
  auto req = request(1, 0);
  req.waypoints.assign(65535, waypoints(1)[0]);
  f.out = {};
  f.c.start_upload(req, kSys, kComp, at(0), rt(0), f.out);
  EXPECT_EQ(f.out.statuses[1].state, S::RejectedInvalid);
}

TEST(MissionClient, TimingIsValidated) {
  const auto bad = [](auto edit) {
    MissionTiming t;
    edit(t);
    return t;
  };
  EXPECT_THROW(MissionClient(bad([](auto& t) { t.timeout = milliseconds{0}; })),
               std::invalid_argument);
  EXPECT_THROW(
      MissionClient(bad([](auto& t) { t.item_timeout = milliseconds{-1}; })),
      std::invalid_argument);
  EXPECT_THROW(MissionClient(bad([](auto& t) { t.quiet = milliseconds{0}; })),
               std::invalid_argument);
  EXPECT_THROW(MissionClient(bad([](auto& t) { t.retries = -1; })),
               std::invalid_argument);
  EXPECT_NO_THROW(MissionClient(bad([](auto& t) { t.retries = 0; })));
}

TEST(MissionClient, ZeroRetriesTimesOutAtOnce) {
  MissionTiming t;
  t.retries = 0;
  MissionClient c(t);
  Outbox out;
  c.start_clear(request(1, 0, CommandKind::MissionClear), kSys, kComp, at(0),
                rt(0), out);
  out = {};
  c.poll(at(1500), rt(1500), out);
  ASSERT_EQ(states(out), std::vector<S>{S::TimedOut});
  EXPECT_EQ(out.statuses[0].detail,
            "no MISSION_ACK within 1500 ms after 0 retries");
}

TEST(MissionClient, StateEqualityTreatsNaNProgressAsEqual) {
  MissionStateData a, b;
  EXPECT_EQ(a, b);
  b.progress_pct = 1.f;
  EXPECT_FALSE(a == b);
  a.progress_pct = 1.f;
  EXPECT_EQ(a, b);
  a.mission_id = 3;
  EXPECT_FALSE(a == b);
}

TEST(MissionHash, EmptyAndNaNCanonical) {
  EXPECT_EQ(mission_hash({}), 0xcbf29ce484222325ull);

  auto a = waypoints(1);
  auto b = a;
  a[0].hold_s = std::bit_cast<float>(uint32_t{0x7FC00000});
  b[0].hold_s = std::bit_cast<float>(uint32_t{0x7FC12345});
  ASSERT_TRUE(std::isnan(b[0].hold_s));
  EXPECT_EQ(mission_hash(a), mission_hash(b));
  EXPECT_NE(mission_hash(a), 0xcbf29ce484222325ull);

  auto c = waypoints(1);
  auto d = waypoints(1);
  c[0].alt_rel_home_m = 10.f;
  d[0].alt_rel_home_m = 11.f;
  EXPECT_NE(mission_hash(c), mission_hash(d));
}

TEST(MissionHash, MatchesTheSpecifiedBytes) {
  Waypoint w;
  w.lat_deg = 1.0;
  w.lon_deg = -2.0;
  w.alt_rel_home_m = 3.f;
  w.hold_s = kNaNf;
  w.acceptance_radius_m = 0.f;
  // lat 10000000, lon -20000000, alt 3.0f, NaN, 0.0f, little endian.
  const uint8_t bytes[] = {0x80, 0x96, 0x98, 0x00, 0x00, 0xD3, 0xCE, 0xFE,
                           0x00, 0x00, 0x40, 0x40, 0x00, 0x00, 0xC0, 0x7F,
                           0x00, 0x00, 0x00, 0x00};
  uint64_t h = 0xcbf29ce484222325ull;
  for (uint8_t b : bytes) {
    h ^= b;
    h *= 0x100000001b3ull;
  }
  EXPECT_EQ(mission_hash(std::span<const Waypoint>(&w, 1)), h);
}

TEST(MissionHash, OrderMatters) {
  auto a = waypoints(2);
  auto b = a;
  std::swap(b[0], b[1]);
  EXPECT_NE(mission_hash(a), mission_hash(b));
}

TEST(MissionClient, RetriedFinalItemHoldsTheNextTransfer) {
  Fixture f;
  f.upload(2);
  f.msg(request_int(0), 10);
  f.msg(request_int(1), 20);  // every item out
  f.poll(20 + 1500);          // the last item goes out again
  ASSERT_EQ(f.out.mission.size(), 1u);
  EXPECT_EQ(f.out.mission[0].item.seq, 1);
  f.msg(mission_ack(0), 1600);
  ASSERT_EQ(states(f.out), std::vector<S>{S::Accepted});

  // The vehicle acks the second copy as well.
  f.out = {};
  f.c.start_clear(request(8, 0, CommandKind::MissionClear), kSys, kComp,
                  at(1600 + 699), rt(1600 + 699), f.out);
  ASSERT_EQ(states(f.out), (std::vector<S>{S::Received, S::RejectedBusy}));
  EXPECT_EQ(f.out.statuses[1].detail,
            "a mission transfer was retried; waiting 700 ms for late replies");

  const MissionStateData before = f.c.state();
  f.msg(mission_ack(0), 1600 + 400);
  EXPECT_TRUE(f.out.statuses.empty());
  EXPECT_FALSE(f.out.mission_state_changed);
  EXPECT_EQ(f.c.state(), before);

  f.out = {};
  f.c.start_clear(request(9, 0, CommandKind::MissionClear), kSys, kComp,
                  at(1600 + 700), rt(1600 + 700), f.out);
  EXPECT_EQ(states(f.out), (std::vector<S>{S::Received, S::Sent}));
}

TEST(MissionClient, RetriedClearAllHoldsTheNextTransfer) {
  Fixture f;
  f.out = {};
  f.c.start_clear(request(8, 0, CommandKind::MissionClear), kSys, kComp,
                  at(0), rt(0), f.out);
  f.poll(1500);  // CLEAR_ALL goes out again
  ASSERT_EQ(f.out.mission.size(), 1u);
  f.msg(mission_ack(0), 1600);
  ASSERT_EQ(states(f.out), std::vector<S>{S::Accepted});

  f.upload(2, 1600 + 699, 9);
  ASSERT_EQ(states(f.out), (std::vector<S>{S::Received, S::RejectedBusy}));
  EXPECT_EQ(f.out.statuses[1].detail,
            "a mission transfer was retried; waiting 700 ms for late replies");

  // The second ack must not fail the next upload.
  f.msg(mission_ack(0), 1600 + 650);
  EXPECT_TRUE(f.out.statuses.empty());

  f.upload(2, 1600 + 700, 10);
  EXPECT_EQ(states(f.out), (std::vector<S>{S::Received, S::Sent}));
  f.msg(request_int(0), 2400);
  f.msg(request_int(1), 2410);
  f.msg(mission_ack(0), 2420);
  EXPECT_EQ(states(f.out), std::vector<S>{S::Accepted});
}

TEST(MissionClient, ResendBeforeTheFinalWaitDoesNotHold) {
  Fixture f;
  f.upload(2);
  f.poll(1500);  // MISSION_COUNT again; no item is out yet
  f.msg(request_int(0), 1600);
  f.poll(1850);  // item 0 again; item 1 still missing
  f.msg(request_int(1), 1900);
  f.msg(mission_ack(0), 1950);
  ASSERT_EQ(states(f.out), std::vector<S>{S::Accepted});
  f.upload(2, 1951, 8);
  EXPECT_EQ(states(f.out), (std::vector<S>{S::Received, S::Sent}));
}

TEST(MissionClient, RepeatedRequestAfterAllItemsAreOutHolds) {
  Fixture f;
  f.upload(1);
  f.msg(request_int(0), 10);
  f.msg(request_int(0), 20);  // answered again, so two copies are out
  f.msg(mission_ack(0), 30);
  f.upload(1, 40, 8);
  EXPECT_EQ(f.out.statuses[1].state, S::RejectedBusy);
}

TEST(MissionClient, CancelDetailIsTruncatedToFit) {
  const std::string suffix = "; non-atomic upload: a partial mission may remain";
  const std::string caller(200, 'x');
  {
    Fixture f(MissionQuirks{0, false, false, true});
    f.upload(2);
    f.out = {};
    f.c.cancel(caller, at(10), rt(10), f.out);
    EXPECT_EQ(f.out.statuses[0].detail,
              std::string(128 - suffix.size(), 'x') + suffix);
    EXPECT_EQ(f.out.statuses[0].detail.size(), 128u);
  }
  {
    Fixture f;
    f.upload(2);
    f.out = {};
    f.c.cancel(caller, at(10), rt(10), f.out);
    EXPECT_EQ(f.out.statuses[0].detail, std::string(128, 'x'));
  }
  {
    // A multi-byte character is not cut in half.
    Fixture f;
    f.upload(2);
    f.out = {};
    f.c.cancel(std::string(127, 'x') + "\xC3\xA9", at(10), rt(10), f.out);
    EXPECT_EQ(f.out.statuses[0].detail, std::string(127, 'x'));
  }
}
