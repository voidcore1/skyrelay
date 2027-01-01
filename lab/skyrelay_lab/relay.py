"""Sits between one simulated drone and the bridge, passes their UDP datagrams on, and can cut the link.

    python -m skyrelay_lab.relay --listen 172.17.0.1:14540 --drone-ip 172.17.0.2 \\
        --bridge 127.0.0.1:15540 --csv relay.csv

Orders come in on stdin and answers go out on stdout, one JSON object per line:

    {"fault":"link_loss"}   drop everything, both ways    {"active":"link_loss","t_ns":...}
    {"fault":null}          pass everything on again      {"active":null,"t_ns":...}

It says {"ready":true} first and ends when stdin closes, so it cannot outlive whoever started it.
The CSV gets one row per datagram that it reads from the drone or the bridge. Every time is
CLOCK_MONOTONIC in nanoseconds, a clock that all processes on this machine share.

Exit codes: 0 told to end, 1 broke while running, 2 bad arguments or an order it did not understand.
"""
import argparse
import ipaddress
import json
import os
import re
import selectors
import signal
import socket
import struct
import sys
import time
from collections import Counter
from contextlib import contextmanager

from skyrelay_lab.mavframe import frames

STDIN, STDOUT, STDERR = 0, 1, 2
HEADER = b"t_in_ns,t_out_ns,direction,action,bytes,messages,pose_boot_ms\n"
GLOBAL_POSITION_INT, POSITION_SIZE = 33, 28
LARGEST_DATAGRAM = 65_535
LONGEST_ORDER = 4096

# This machine and the private networks Docker uses. A relay for simulated drones has no
# business with any other address.
LOCAL_NETWORKS = [
    ipaddress.ip_network(network) for network in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
]


class BadOrder(Exception):
    """Whoever gives the orders is broken, so passing datagrams on would only hide that."""


class Relay:
    def __init__(self, selector, wakeup, drone_side, drone_ip, bridge_side, bridge, csv):
        self.selector = selector
        self.wakeup = wakeup
        self.drone_side = drone_side
        self.drone_ip = drone_ip
        self.drone = None  # address and port it last sent from, which is where it listens
        self.bridge_side = bridge_side
        self.bridge = bridge
        self.csv = csv
        self.fault = None
        self.since_ns = None  # when the current fault, or the time without one, began
        self.half_order = b""
        self.counts = Counter()

    def run(self):
        write_all(self.csv, HEADER)
        self.since_ns = time.monotonic_ns()
        answer({"ready": True})
        try:
            self.relay_until_told_to_end()
        finally:
            for what, count in self.counts.items():
                say(f"{what}: {count} in all")

    def relay_until_told_to_end(self):
        while True:
            ready = {key.fileobj for key, _ in self.selector.select()}
            if self.wakeup in ready:
                return
            # Orders go first, and each socket gets one datagram per round. So a cut waits for
            # two datagrams at most, however many are queued.
            if STDIN in ready and not self.read_orders():
                return
            for side in (self.drone_side, self.bridge_side):
                if side in ready:
                    self.take_one(side)

    # Orders

    def read_orders(self):
        """Obeys every whole line that has come in. False when there will be no more."""
        # Not sys.stdin: it could keep a second line in its own buffer, where the selector
        # does not see it.
        new = os.read(STDIN, LONGEST_ORDER)
        if not new:
            if self.half_order:
                say(f"the input ended after half a line, which is not obeyed: {self.half_order[:80]!r}")
            return False
        *orders, self.half_order = (self.half_order + new).split(b"\n")
        for order in orders:
            self.obey(order)
        if len(self.half_order) >= LONGEST_ORDER:
            raise BadOrder(f"{LONGEST_ORDER} bytes of an order and no end of the line")
        return True

    def obey(self, line):
        fault = parse_order(line)
        # The same order again changes nothing, so its answer is the time it began.
        if fault != self.fault:
            # One thread does everything, so no datagram is halfway through at this moment.
            # Those still waiting in a socket are read later and fall under the new order.
            self.fault, self.since_ns = fault, time.monotonic_ns()
        answer({"active": self.fault, "t_ns": self.since_ns})

    # Datagrams

    def take_one(self, side):
        try:
            datagram, sender = side.recvfrom(LARGEST_DATAGRAM)
        except BlockingIOError:
            return  # Linux can announce a datagram and then throw it away for a bad checksum
        # Read here, t_in_ns leaves out how long the datagram waited in the socket.
        t_in_ns = time.monotonic_ns()
        if side is self.drone_side:
            if sender[0] != self.drone_ip:
                self.count("ignored on --listen, not from the drone")
                return
            self.drone = sender
            self.forward(t_in_ns, datagram, "to_ground", self.bridge_side, self.bridge)
        else:
            if sender != self.bridge:
                self.count("ignored, not from the bridge")
                return
            self.forward(t_in_ns, datagram, "to_drone", self.drone_side, self.drone)

    def forward(self, t_in_ns, datagram, direction, out, receiver):
        t_out_ns = ""
        if self.fault is None and receiver is not None:
            try:
                out.sendto(datagram, receiver)
                t_out_ns = time.monotonic_ns()
            except OSError as problem:  # a full buffer or no route must not end the run
                self.count(f"could not be sent {direction} ({problem.strerror})")
        messages, pose_boot_ms = 0, ""
        for msgid, payload in frames(datagram):
            messages += 1
            if msgid == GLOBAL_POSITION_INT:
                # MAVLink 2 leaves out the zero bytes at the end, so a short payload is a position too.
                [pose_boot_ms] = struct.unpack_from("<I", payload.ljust(POSITION_SIZE, b"\0"))
        # "passed" means handed to the system. Nobody can tell from here whether it was received.
        action = "dropped" if t_out_ns == "" else "passed"
        row = f"{t_in_ns},{t_out_ns},{direction},{action},{len(datagram)},{messages},{pose_boot_ms}\n"
        write_all(self.csv, row.encode())

    def count(self, what):
        """Says so at 1, 2, 4, 8 and so on, because a line for each one could flood the log."""
        self.counts[what] += 1
        if self.counts[what].bit_count() == 1:
            say(f"{what}: {self.counts[what]}")


def parse_order(line):
    """The fault that the line asks for, or None for no fault."""
    try:
        # Pairs instead of a dict, which would keep only the last of two equal keys.
        order = json.loads(line, object_pairs_hook=list) if len(line) < LONGEST_ORDER else line
    except (ValueError, RecursionError):
        order = line
    if order == [("fault", "link_loss")]:
        return "link_loss"
    if order == [("fault", None)]:
        return None
    raise BadOrder(f"not an order I know: {line[:80]!r}")


def answer(message):
    write_all(STDOUT, json.dumps(message, separators=(",", ":")).encode() + b"\n")


def write_all(fd, data):
    """Straight to the system, so nothing is left in a buffer when the relay ends or is killed."""
    while data:
        data = data[os.write(fd, data) :]


def say(text):
    try:
        write_all(STDERR, f"relay: {text}\n".encode(errors="backslashreplace"))
    except OSError:
        pass  # nobody is left to read it, and that is no reason to end differently


# Starting


def local_ip(text):
    try:
        ip = ipaddress.IPv4Address(text)
    except ValueError:
        ip = None
    if ip is None or not any(ip in network for network in LOCAL_NETWORKS):
        raise argparse.ArgumentTypeError(f"{text!r} is not an IPv4 address on this machine or in a private network")
    return text


def local_address(text):
    ip, _, port = text.rpartition(":")
    if not re.fullmatch("[1-9][0-9]{0,4}", port) or int(port) > 65_535:
        raise argparse.ArgumentTypeError(f"{text!r} must end in a colon and a port from 1 to 65535")
    return local_ip(ip), int(port)


def bridge_address(text):
    ip, port = local_address(text)
    if ip != "127.0.0.1":
        raise argparse.ArgumentTypeError(f"must be on 127.0.0.1, not {ip}")
    return ip, port


def read_arguments():
    parser = argparse.ArgumentParser(prog="relay", allow_abbrev=False)
    parser.add_argument("--listen", required=True, type=local_address, help="where the drone sends to, as IP:PORT")
    parser.add_argument("--drone-ip", required=True, type=local_ip, help="the only address the drone may have")
    parser.add_argument("--bridge", required=True, type=bridge_address, help="127.0.0.1:PORT")
    parser.add_argument("--csv", required=True, help="a new file for the record")
    arguments = parser.parse_args()
    if arguments.listen == arguments.bridge:
        parser.error("--listen and --bridge must be different")
    return arguments


def open_socket(address):
    """A UDP socket that is only bound.

    Without SO_REUSEADDR, because with it Linux lets two relays hold the same port. Not connected
    either: a connected socket reports that nobody is there, and loses the next datagram to it.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    sock.bind(address)
    return sock


def wake_on_signals():
    """A socket that becomes readable on SIGTERM or SIGINT.

    The handler itself does nothing, so a signal never stops a datagram or a row halfway.
    """
    wakeup, signalled = socket.socketpair()
    signalled.setblocking(False)
    signal.set_wakeup_fd(signalled.detach())  # detached, or Python would close it on return
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: None)
    return wakeup


@contextmanager
def or_refuse(what):
    try:
        yield
    except OSError as problem:
        say(f"{what}: {problem.strerror}")
        sys.exit(2)


def main():
    arguments = read_arguments()
    selector = selectors.DefaultSelector()
    with or_refuse("the input must be a pipe, a socket or a terminal"):
        selector.register(STDIN, selectors.EVENT_READ)
    with or_refuse("--listen {}:{}".format(*arguments.listen)):
        drone_side = open_socket(arguments.listen)
    with or_refuse("the socket towards the bridge"):
        bridge_side = open_socket(("127.0.0.1", 0))
    wakeup = wake_on_signals()
    for side in (drone_side, bridge_side, wakeup):
        selector.register(side, selectors.EVENT_READ)
    with or_refuse(f"--csv {arguments.csv}"):
        # Never over an old file: that one may be the only evidence of its run.
        csv = os.open(arguments.csv, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        Relay(selector, wakeup, drone_side, arguments.drone_ip, bridge_side, arguments.bridge, csv).run()
    except BadOrder as problem:
        say(str(problem))
        sys.exit(2)
    except OSError as problem:  # the record cannot be written, or nobody reads the answers
        say(f"stopped: {problem}")
        sys.exit(1)


if __name__ == "__main__":
    main()
