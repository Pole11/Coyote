'''
Everything is still IPv4, not IPv6

Unfortunately in HACC I have no sudo permission, so I cannot write raw sockets. 
Instead, I use unconnected UDP sockets, which the kernel will fill with Ethernet/IP/UDP headers for me. 
The kernel will also compute the UDP checksum, but it will not compute the RoCEv2 ICRC, so I have to do that myself.

The kernel now has to resolve FPGA_MAC itself because of this. 
If the FPGA doesn't answer ARP, nothing gets sent, and adding a static neighbor entry needs sudo once. 
IFACE, MY_MAC and FPGA_MAC in config.py are no longer used.
'''

import time
import zlib
import sys
import socket
import threading
import ctypes, os, struct

class iovec(ctypes.Structure):
    _fields_ = [("base", ctypes.c_char_p), ("len", ctypes.c_size_t)]
class msghdr(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char_p), ("namelen", ctypes.c_uint), ("iov", ctypes.POINTER(iovec)), ("iovlen", ctypes.c_size_t),
                ("control", ctypes.c_void_p), ("controllen", ctypes.c_size_t), ("flags", ctypes.c_int)]
class mmsghdr(ctypes.Structure):
    _fields_ = [("hdr", msghdr), ("sent", ctypes.c_uint)]
libc = ctypes.CDLL(None, use_errno=True)

import config
from mrc import *

# values that change at every start of ./test, given as NAME=value (./test prints the command)
for arg in sys.argv[1:]:
    name, value = arg.split("=")
    setattr(config, name, int(value, 0))

N_QPS = getattr(config, "N_QPS", 1)  # QPs set up by ./test (its -n option), as it prints it (N_QPS=...)
VFPGA = getattr(config, "VFPGA", 0)  # vFPGA of the QPs, as ./test prints it (VFPGA=...)
RECVS = getattr(config, "RECVS", 32)  # receive WQEs ./test posts per QP at each reset (its -r), as it prints it (RECVS=...)
# names as in main.cpp: vFPGA id + two letters, V0_AA, V0_AB, ..., V0_AZ, V0_BA, ...
QP_NAMES = [f"V{VFPGA}_{chr(ord('A') + i // 26)}{chr(ord('A') + i % 26)}" for i in range(N_QPS)]


def qp_value(name, i):
    # config value of QP i, as ./test prints them: FIRST_PSN_V0_AA, FIRST_PSN_V0_AB, ...
    return getattr(config, f"{name}_{QP_NAMES[i]}")


missing = [f"{name}_{qp}" for qp in QP_NAMES for name in ("FPGA_QPN", "FIRST_PSN", "VADDR_BASE", "R_KEY")
           if not hasattr(config, f"{name}_{qp}")]
if missing:
    sys.exit(f"missing {', '.join(missing)}: run the command printed by ./test (N_QPS = {N_QPS} must match -n of ./test)")

FPGA_QPN   = [qp_value("FPGA_QPN", i) for i in range(N_QPS)]
FIRST_PSN  = [qp_value("FIRST_PSN", i) for i in range(N_QPS)]
VADDR_BASE = [qp_value("VADDR_BASE", i) for i in range(N_QPS)]
R_KEY      = [qp_value("R_KEY", i) for i in range(N_QPS)]
REMOTE_QPN = [0x100 + i for i in range(N_QPS)]  # remote.qpn of each FPGA QP in main.cpp: dest_qp of its replies


def qp_name(qpn, qpns):
    # name of the QP whose QPN (in qpns) is qpn, "-" for a QPN no QP has (packets sent to invalid QPs)
    return QP_NAMES[qpns.index(qpn)] if qpn in qpns else "-"


expected_ctrl_pkts = []
unexpected_ctrl_pkts = []  # replies no step expects: a reply where the FPGA must stay silent
tx_log = []  # (time, UDP payload bytes) of every packet sent to the FPGA
rx_log = []  # (time, UDP payload bytes) of every packet received from the FPGA

def to_bytes(value, size):
    return value.to_bytes(size, "big")


def from_bytes(data):
    return int.from_bytes(data, "big")


def build_bth(opcode, psn, dest_qp, p_key, ar, rtx, ts, pad_count):
    flags = (ar << 7) | (rtx << 5) | (ts << 4)
    return (to_bytes(opcode, 1) + to_bytes(pad_count << 4, 1) + to_bytes(p_key, 2)
            + to_bytes(0, 1) + to_bytes(dest_qp, 3) + to_bytes(flags, 1) + to_bytes(psn % 2**24, 3))


def build_meth(rqmsn, msn):
    return to_bytes(rqmsn, 2) + to_bytes(msn, 2)


def build_tseth(tx_timestamp, tsr, ftype):
    return to_bytes(tx_timestamp, 2) + to_bytes((tsr << 15) | ftype, 2)


def build_reth(va, r_key, dma_len):
    return to_bytes(va, 8) + to_bytes(r_key, 4) + to_bytes(dma_len, 4)


def build_immdt(imm):
    return to_bytes(imm, 4)


def build_payload(length, seed=0):
    return bytes((seed + i) & 0xFF for i in range(length))


'''
This computes the RoCEv2 Invariant CRC (ICRC), the 4-byte trailer at the end of every RoCEv2 packet. 
The NIC uses it to check that the parts of the packet that should never change in transit actually arrived unchanged.

1. It masks the fields that routers are allowed to change
2. It prepends 8 bytes of 0xFF, which is the "RoCEv2 ICRC seed"
3. It computes the CRC32 of the result, and returns it in little-endian order
'''
def build_icrc(ip_bytes):
    masked = bytearray(ip_bytes)
    masked[1] = 0xFF
    masked[8] = 0xFF
    masked[10:12] = b"\xff\xff"
    masked[26:28] = b"\xff\xff"
    masked[32] = 0xFF
    crc = zlib.crc32(b"\xff" * 8 + bytes(masked))
    return crc.to_bytes(4, "little")


# Linux sets IP ID = 0 for DF packets sent on an unconnected UDP socket, so the
# header we rebuild here matches what the kernel actually puts on the wire.
IP_FLAGS_DF = 0x4000
IP_PMTUDISC_DO = 2
# older Pythons don't export these Linux constants
IP_MTU_DISCOVER = getattr(socket, "IP_MTU_DISCOVER", 10)
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)


def build_frame(roce_bytes, src_port, dscp, ecn):
    """Returns (udp_payload, src_port, tos): the kernel adds Ethernet/IP/UDP headers."""
    udp_len = 8 + len(roce_bytes) + 4
    ip_hdr = (bytes([0x45, 0]) + to_bytes(20 + udp_len, 2) + to_bytes(0, 2)
              + to_bytes(IP_FLAGS_DF, 2) + bytes([0, 17]) + to_bytes(0, 2)
              + socket.inet_aton(config.MY_IP) + socket.inet_aton(config.FPGA_IP))
    udp_hdr = to_bytes(src_port, 2) + to_bytes(config.DST_PORT, 2) + to_bytes(udp_len, 2) + to_bytes(0, 2)
    icrc = build_icrc(ip_hdr + udp_hdr + roce_bytes)
    return {"payload": roce_bytes + icrc, "src_port": src_port, "tos": (dscp << 2) | ecn}


def make_write(psn, opcode=WRITE_ONLY, payload=None, payload_len=64, seed=0,
               dest_qp=None, p_key=None, ar=True, rtx=False, ts=False,
               rqmsn=0, msn=0, tx_timestamp=0, tsr=0, ftype=1,
               va=None, r_key=None, dma_len=None, imm=0,
               pad_count=None, src_port=None, dscp=0, ecn=0, qp=0):
    # use default values for any fields that were not specified: QPN, R_Key and memory region of QP qp (0 = A, 1 = B, ...),
    # va from its FIRST_PSN
    if payload is None:
        payload = build_payload(payload_len, seed)
    if dest_qp is None:
        dest_qp = FPGA_QPN[qp]
    if p_key is None:
        p_key = config.P_KEY
    if va is None:
        va = VADDR_BASE[qp] + ((psn - FIRST_PSN[qp]) % 2**24) * len(payload)
    if r_key is None:
        r_key = R_KEY[qp]
    if dma_len is None:
        dma_len = len(payload)
    if pad_count is None:
        pad_count = (4 - len(payload) % 4) % 4
    if src_port is None:
        src_port = config.SRC_PORT

    roce = build_bth(opcode, psn, dest_qp, p_key, ar, rtx, ts, pad_count)
    roce += build_meth(rqmsn, msn)
    if ts:
        roce += build_tseth(tx_timestamp, tsr, ftype)
    roce += build_reth(va, r_key, dma_len)
    if opcode in (WRITE_LAST_IMM, WRITE_ONLY_IMM):
        roce += build_immdt(imm)
    roce += payload + b"\x00" * pad_count
    frame = build_frame(roce, src_port, dscp, ecn)
    frame["write"] = {"psn": psn % 2**24, "opcode": opcode, "dest_qp": dest_qp, "va": va, "data": payload}
    return frame


def expect_ack(psn, **fields):
    return {"type": "ACK", "psn": psn % 2**24, **fields}


def expect_nak(code, **fields):
    return {"type": "NAK", "nak_code": code, **fields}


def expect_sack(cack_psn, **fields):
    return {"type": "SACK", "cack_psn": cack_psn % 2**24, **fields}


def expect_nack(psn, reason, **fields):
    psn = psn % 2**24
    return {"type": "NACK", "psn": psn, "nack_psn": psn, "reason": reason, **fields}


def step(packet, *expected, wait=0, burst=False):
    # every reply of a QP carries its remote QPN (dest_qp): an expectation only matches a reply of the QP it was sent to
    # burst = True: sent in the same sendmmsg as the next step whatever BURST is, so both reach the FPGA back to back
    # (the next step must have the same src_port and tos, and this one wait = 0)
    dest_qp = packet["write"]["dest_qp"]
    if dest_qp in FPGA_QPN:
        for e in expected:
            e.setdefault("dest_qp", REMOTE_QPN[FPGA_QPN.index(dest_qp)])
    return {"send": packet, "expect": list(expected), "wait": wait, "burst": burst}


def signed16(value):
    return value - 0x10000 if value & 0x8000 else value


def parse_bth(data):
    return {
        "opcode": data[0],
        "p_key": from_bytes(data[2:4]),
        "dest_qp": from_bytes(data[5:8]),
        "ar": data[8] >> 7,
        "rtx": (data[8] >> 5) & 1,
        "psn": from_bytes(data[9:12]),
    }


def parse_aeth(data):
    syndrome = data[0]
    fields = {"type": "ACK", "syndrome": syndrome, "msn": from_bytes(data[1:4])}
    if syndrome >> 5 == 3:
        fields["type"] = "NAK"
        fields["nak_code"] = syndrome & 0x1F
    return fields


def parse_seth(data):
    return {
        "type": "SACK",
        "m": (from_bytes(data[0:2]) >> 5) & 0x3,
        "pr": (from_bytes(data[0:2]) >> 1) & 0x1,
        "ack_psn_offset": signed16(from_bytes(data[2:4])),
        "entropy": from_bytes(data[4:8]),
        "spdcid": from_bytes(data[8:10]),
        "dpdcid": from_bytes(data[10:12]),
        "cack_psn": from_bytes(data[13:16]),
        "cc_type": data[16] >> 4,
        "mpr": data[17],
        "sack_offset": signed16(from_bytes(data[18:20])),
        "sack_bitmap": from_bytes(data[20:28]),
        "tx_timestamp": from_bytes(data[28:30]),
        "ooo_count": from_bytes(data[30:32]) & 0x7FFF,
        "rcvd_bytes": from_bytes(data[33:36]),
    }


def parse_neth(data):
    return {
        "type": "NACK",
        "reason": data[2],
        "entropy": from_bytes(data[4:8]),
        "spdcid": from_bytes(data[8:10]),
        "dpdcid": from_bytes(data[10:12]),
        "nack_psn": from_bytes(data[13:16]),
        "tx_timestamp": from_bytes(data[18:20]),
    }


def parse_ctrl(roce_bytes):
    fields = parse_bth(roce_bytes)
    header = roce_bytes[12:]
    if fields["opcode"] == ACK:
        fields.update(parse_aeth(header))
    elif fields["opcode"] == SACK:
        fields.update(parse_seth(header))
    elif fields["opcode"] == NACK:
        fields.update(parse_neth(header))
    else:
        fields["type"] = hex(fields["opcode"])
    return fields


def is_match(expected, received):
    for name, value in expected.items():
        if received.get(name) != value:
            return False
    return True


def find_expected(received):
    for expected in expected_ctrl_pkts:
        if is_match(expected, received):
            expected_ctrl_pkts.remove(expected)
            return expected
    return None


def show(fields):
    return ", ".join(f"{k}={hex(v) if isinstance(v, int) else v}" for k, v in fields.items())


def on_packet(roce_bytes):
    received = parse_ctrl(roce_bytes)
    qp = qp_name(received["dest_qp"], REMOTE_QPN)
    if find_expected(received):
        print(f"\033[32m[RX EXPECTED]\033[0m   QP {qp}: {show(received)}")
    else:
        unexpected_ctrl_pkts.append(received)
        print(f"\033[33m[RX UNEXPECTED]\033[0m QP {qp}: {show(received)}")

tx_sockets = {}


def bind_to_iface(sock):
    # unprivileged since Linux 5.7, as long as the socket isn't already bound to a device
    sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, config.IFACE.encode())


def tx_socket(src_port):
    # one socket per source port; unconnected so the kernel uses IP ID 0
    if src_port not in tx_sockets:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IP, IP_MTU_DISCOVER, IP_PMTUDISC_DO)
        bind_to_iface(sock)
        sock.bind((config.MY_IP, src_port))
        tx_sockets[src_port] = sock
    return tx_sockets[src_port]


def send_slow(frame):
    sock = tx_socket(frame["src_port"])
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, frame["tos"])
    sock.sendto(frame["payload"], (config.FPGA_IP, config.DST_PORT))
    tx_log.append((time.perf_counter(), len(frame["payload"])))


def send_burst(frames):
    # one syscall for all the frames: they must have the same src_port and tos
    sock = tx_socket(frames[0]["src_port"])
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, frames[0]["tos"])
    addr = struct.pack("=H", socket.AF_INET) + struct.pack("!H", config.DST_PORT) + socket.inet_aton(config.FPGA_IP) + bytes(8)
    n = len(frames)
    iovs = (iovec * n)(*[iovec(f["payload"], len(f["payload"])) for f in frames])
    msgs = (mmsghdr * n)()
    for i in range(n):
        msgs[i].hdr = msghdr(addr, len(addr), ctypes.pointer(iovs[i]), 1, None, 0, 0)
    done = 0
    while done < n:
        r = libc.sendmmsg(sock.fileno(), ctypes.byref(msgs, done * ctypes.sizeof(mmsghdr)), n - done, 0)
        if r < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        now = time.perf_counter()  # one sendmmsg call: its r frames share the time it returned
        tx_log.extend((now, len(f["payload"])) for f in frames[done:done + r])
        done += r
        

def receive_loop(sock, stop):
    while not stop.is_set():
        try:
            data, (addr, _) = sock.recvfrom(65535)
        except socket.timeout:
            continue
        if addr == config.FPGA_IP:
            rx_log.append((time.perf_counter(), len(data)))
            on_packet(data)


def udp_in_errors():
    with open("/proc/net/snmp") as f:
        rows = [l.split() for l in f if l.startswith("Udp:")]
    return int(rows[1][rows[0].index("InErrors")])


def speed(log, gap=0.5):
    pairs = [(b[0] - a[0], b[1]) for a, b in zip(log, log[1:]) if b[0] - a[0] < gap]
    active = sum(dt for dt, _ in pairs)
    if active == 0:
        return "not enough packets to measure"
    return f"{len(pairs) / active:.0f} packets/s, {8 * sum(size for _, size in pairs) / active / 1e6:.2f} Mbit/s"


def run(steps):
    udp_err_before = udp_in_errors()
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    bind_to_iface(rx)
    rx.bind((config.MY_IP, config.DST_PORT))
    rx.settimeout(0.1)
    stop = threading.Event()
    receiver = threading.Thread(target=receive_loop, args=(rx, stop), daemon=True)
    receiver.start()

    max_burst = getattr(config, "BURST", 1)
    i = 0
    while i < len(steps):
        group = [steps[i]]
        while ((len(group) < max_burst or group[-1]["burst"]) and i + len(group) < len(steps) and group[-1]["wait"] == 0
            and all(steps[i + len(group)]["send"][k] == group[0]["send"][k] for k in ("src_port", "tos"))):
            group.append(steps[i + len(group)])
        for s in group:
            expected_ctrl_pkts.extend(s["expect"])
        send_burst([s["send"] for s in group])
        for s in group:
            bth = parse_bth(s["send"]["payload"])
            print(f"[TX]            QP {qp_name(bth['dest_qp'], FPGA_QPN)}: {show(bth)}")
        time.sleep(group[-1]["wait"])
        i += len(group)

    time.sleep(config.RX_TIMEOUT)
    stop.set()
    receiver.join()
    rx.close()

    for expected in expected_ctrl_pkts:
        print(f"\033[35m[MISSING]\033[0m       QP {qp_name(expected.get('dest_qp'), REMOTE_QPN)}: {show(expected)}")
    if expected_ctrl_pkts or unexpected_ctrl_pkts:
        print(f"\033[31mFAIL\033[0m: {len(expected_ctrl_pkts)} expected packet(s) did not arrive, {len(unexpected_ctrl_pkts)} unexpected")
    else:
        print(f"\033[32mPASS\033[0m: every expected packet arrived")

    print(f"Sent to the FPGA:       {len(tx_log)} packets, {speed(tx_log)}")
    print(f"Received from the FPGA: {len(rx_log)} packets, {speed(rx_log)}")

    udp_err_delta = udp_in_errors() - udp_err_before
    print(f"Udp InErrors during the run: {udp_err_delta}" + (" (these might be NACKs with a length mismatch, as the MRC spec asks, dropped by the kernel)" if udp_err_delta else ""))


PA = FIRST_PSN[0]  # first PSN of QP A; FIRST_PSN[i] for the others
PMTU = 4096         # PMTU_BYTES of the Coyote build
MEM_SIZE = 1 << 20  # -X of ./test
NEW_QP = 4          # seconds without packets: more than IDLE_MS of ./test, which then sets the QP up again

steps = [
    # QP 1: in order, out of order, duplicates, window
    step(make_write(PA, seed=0x01), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 2, seed=0x03), expect_sack(PA, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x5, ooo_count=1)),
    step(make_write(PA + 1, seed=0x02), expect_ack(PA + 2, msn=3), expect_sack(PA + 2, ack_psn_offset=-1, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 2, seed=0x03), expect_ack(PA + 2, msn=3), expect_sack(PA + 2, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 3, ecn=3), expect_ack(PA + 3, msn=4), expect_sack(PA + 3, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0, m=1)),
    step(make_write(PA + 1000), expect_nack(PA + 1000, reason=0x0b)),

    # behind the window is a duplicate (ACK + SACK with the current cack); d = 0x800000 is still ahead: NACK
    step(make_write(PA - 1), expect_ack(PA + 3, msn=4), expect_sack(PA + 3, ack_psn_offset=-4, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # older than anything received
    step(make_write(PA + 0x800004), expect_nack(PA + 0x800004, reason=0x0b)),  # d = 0x800000 from the expected PSN PA + 4
    step(make_write(PA + 0x800005), expect_ack(PA + 3, msn=4), expect_sack(PA + 3, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # d = 0x800001: behind, duplicate

    # AR = 0: written, no ACK and no SACK; the next AR packet is ACKed with the MSN of both
    step(make_write(PA + 4, ar=False)),
    step(make_write(PA + 5), expect_ack(PA + 5, msn=6), expect_sack(PA + 5, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),

    # only ECN = CE (0b11) triggers a SACK, with m = SKIP; ECT(1) / ECT(0) do not
    step(make_write(PA + 6, ar=False, ecn=1)),
    step(make_write(PA + 7, ar=False, ecn=2)),
    step(make_write(PA + 8, ar=False, ecn=3), expect_sack(PA + 8, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0, m=1)),

    # rtx alone triggers a SACK, with rtx reflected in its BTH
    step(make_write(PA + 9, ar=False, rtx=True), expect_sack(PA + 9, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0, rtx=1)),

    # TSETH: tx_timestamp reflected in the SACK; UDP source port reflected as entropy
    step(make_write(PA + 10, ts=True, tx_timestamp=0xbeef), expect_ack(PA + 10, msn=11), expect_sack(PA + 10, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0, tx_timestamp=0xbeef)),
    step(make_write(PA + 11, src_port=0xc0de), expect_ack(PA + 11, msn=12), expect_sack(PA + 11, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0, entropy=0xc0de)),

    # AR ahead of a hole: SACK only; the packet that closes the hole (AR = 0) sends the pending ACK
    step(make_write(PA + 13), expect_sack(PA + 11, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x5, ooo_count=1)),
    step(make_write(PA + 12, ar=False), expect_ack(PA + 13, msn=14), expect_sack(PA + 13, ack_psn_offset=-1, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),

    # pending AR is answered only when cack reaches max_rcv_psn, not when the hole of the AR packet closes
    step(make_write(PA + 17, ar=False)),
    step(make_write(PA + 15), expect_sack(PA + 13, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x15, ooo_count=2)),
    step(make_write(PA + 14, ar=False)),  # cack = PA + 15, max_rcv_psn = PA + 17: no ACK yet
    step(make_write(PA + 16, ar=False), expect_ack(PA + 17, msn=18), expect_sack(PA + 17, ack_psn_offset=-1, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),

    # trimmed packets (DSCP 10 / 11): NACK TRIMMED / TRIMMED_LASTHOP, bitmap untouched, the full packet is still accepted
    step(make_write(PA + 18, dscp=10), expect_nack(PA + 18, reason=0x01)),
    step(make_write(PA + 18), expect_ack(PA + 18, msn=19), expect_sack(PA + 18, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 19, dscp=11), expect_nack(PA + 19, reason=0x02)),
    step(make_write(PA + 19), expect_ack(PA + 19, msn=20), expect_sack(PA + 19, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 18, dscp=10), expect_ack(PA + 19, msn=20), expect_sack(PA + 19, ack_psn_offset=-1, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # trimmed duplicate: a duplicate (ACK + SACK)

    # duplicates are ACKed whatever AR, length and opcode; an unsupported opcode on an old PSN is dropped silently
    step(make_write(PA + 19, ar=False), expect_ack(PA + 19, msn=20), expect_sack(PA + 19, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 5, payload_len=50, dma_len=45), expect_ack(PA + 19, msn=20), expect_sack(PA + 19, ack_psn_offset=-14, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # bad length on a duplicate: still a duplicate, QP stays in RTS
    step(make_write(PA + 3, opcode=0xc4)),  # no reply

    # zero-length ONLY: ACKed; it accesses no memory, so a wrong R_Key is not checked
    step(make_write(PA + 20, payload_len=0), expect_ack(PA + 20, msn=21), expect_sack(PA + 20, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 21, payload_len=0, r_key=R_KEY[0] ^ 0xFFFF), expect_ack(PA + 21, msn=22), expect_sack(PA + 21, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),

    # padding: 1..3 pad bytes are not written (memory rows of ./test), sizes around a 4-byte boundary
    step(make_write(PA + 22, payload_len=1, seed=0x10, va=VADDR_BASE[0] + 22 * 64), expect_ack(PA + 22, msn=23), expect_sack(PA + 22, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 23, payload_len=2, seed=0x20, va=VADDR_BASE[0] + 23 * 64), expect_ack(PA + 23, msn=24), expect_sack(PA + 23, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 24, payload_len=3, seed=0x30, va=VADDR_BASE[0] + 24 * 64), expect_ack(PA + 24, msn=25), expect_sack(PA + 24, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 25, payload_len=63, seed=0x40, va=VADDR_BASE[0] + 25 * 64), expect_ack(PA + 25, msn=26), expect_sack(PA + 25, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 26, payload_len=45, seed=0x50, ts=True, va=VADDR_BASE[0] + 26 * 64), expect_ack(PA + 26, msn=27), expect_sack(PA + 26, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),

    # Write with Immediate (./test prints the ImmDt): RQMSN starts at 1. Two WriteIMMs ahead of a hole are completed
    # together by the packet that closes it, in RQMSN order: 0x22222222, 0x33333333, 0x44444444
    step(make_write(PA + 27, opcode=WRITE_ONLY_IMM, rqmsn=1, imm=0xcafebabe), expect_ack(PA + 27, msn=28), expect_sack(PA + 27, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 29, opcode=WRITE_ONLY_IMM, rqmsn=3, imm=0x33333333), expect_sack(PA + 27, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x5, ooo_count=1)),
    step(make_write(PA + 30, opcode=WRITE_ONLY_IMM, ar=False, rqmsn=4, imm=0x44444444)),
    step(make_write(PA + 28, opcode=WRITE_ONLY_IMM, rqmsn=2, imm=0x22222222), expect_ack(PA + 30, msn=31), expect_sack(PA + 30, ack_psn_offset=-2, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 29, opcode=WRITE_ONLY_IMM, rqmsn=3, imm=0x33333333), expect_ack(PA + 30, msn=31), expect_sack(PA + 30, ack_psn_offset=-1, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # duplicate: no second completion

    # SACK trigger (7.5.2): with AR = 0 a SACK every > 16 KB, a 64-byte Write counts as 1 KB: the 17th sends it
    step(make_write(PA + 31, ar=False)),
    step(make_write(PA + 32, ar=False)),
    step(make_write(PA + 33, ar=False)),
    step(make_write(PA + 34, ar=False)),
    step(make_write(PA + 35, ar=False)),
    step(make_write(PA + 36, ar=False)),
    step(make_write(PA + 37, ar=False)),
    step(make_write(PA + 38, ar=False)),
    step(make_write(PA + 39, ar=False)),
    step(make_write(PA + 40, ar=False)),
    step(make_write(PA + 41, ar=False)),
    step(make_write(PA + 42, ar=False)),
    step(make_write(PA + 43, ar=False)),
    step(make_write(PA + 44, ar=False)),
    step(make_write(PA + 45, ar=False)),
    step(make_write(PA + 46, ar=False)),
    step(make_write(PA + 47, ar=False), expect_sack(PA + 47, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),

    # not this QP: QPN >= MAX_QPS (would alias the QP on 8 or 16 bits) and a non-MRC opcode are dropped silently
    step(make_write(PA + 48, dest_qp=FPGA_QPN[0] + 0x100)),
    step(make_write(PA + 48, dest_qp=FPGA_QPN[0] | 0x010000)),
    step(make_write(PA + 48, opcode=0xa)),  # RC WRITE ONLY
    step(make_write(PA + 48), expect_ack(PA + 48, msn=49), expect_sack(PA + 48, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # still a new PSN: none of the three above touched the QP

    # window edge (expected PA + 49): + 127 accepted, + 128 NACK; a packet beyond a hole does not move the window
    step(make_write(PA + 177), expect_nack(PA + 177, reason=0x0b)),
    step(make_write(PA + 176), expect_sack(PA + 48, ack_psn_offset=128, sack_offset=64, sack_bitmap=0x0, ooo_count=1)),  # bitmap = max_rcv_psn - 64 .. - 1 (7.5.2.2): PA + 176 is in ack_psn_offset only
    step(make_write(PA + 177), expect_nack(PA + 177, reason=0x0b)),
    step(make_write(PA + 300, dma_len=65), expect_nack(PA + 300, reason=0x0b)),  # bad length out of window: NACK, not NAK
    step(make_write(PA + 300, dscp=10), expect_nack(PA + 300, reason=0x0b)),  # trimmed out of window: NACK PSN_OOR_WINDOW, not TRIMMED
    step(make_write(PA + 300, opcode=0xc4)),  # unsupported opcode out of window: no reply
    step(make_write(PA + 49), expect_ack(PA + 49, msn=50), expect_sack(PA + 49, ack_psn_offset=0, sack_offset=63, sack_bitmap=0x0, ooo_count=1), wait=NEW_QP),

    # each QP below ends in ERROR: NEW_QP lets ./test set the QP up again (IDLE_MS)

    # unsupported opcode (0xC4) on a new PSN: NAK Invalid Request with its PSN and the MSN before it, QP to ERROR
    step(make_write(PA), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 2, ar=False)),
    step(make_write(PA + 1, opcode=0xc4), expect_nak(1, psn=(PA + 1) % 2**24, msn=1)),
    step(make_write(PA + 3), wait=NEW_QP),  # QP in ERROR: no reply

    # length errors (Table 6-14): NAK Invalid Request, no SACK even with CE and AR, QP to ERROR
    step(make_write(PA, dma_len=100, ecn=3), expect_nak(1, psn=PA % 2**24, msn=0)),  # ONLY shorter than its DMA length
    step(make_write(PA + 1), wait=NEW_QP),  # QP in ERROR: no reply
    step(make_write(PA, payload_len=100, dma_len=64), expect_nak(1, psn=PA % 2**24, msn=0), wait=NEW_QP),  # ONLY longer than its DMA length
    step(make_write(PA, opcode=WRITE_ONLY_IMM, payload_len=60, rqmsn=1, dma_len=64, imm=0xbad0000b), expect_nak(1, psn=PA % 2**24, msn=0), wait=NEW_QP),  # ONLY_IMM shorter than its DMA length
    step(make_write(PA, opcode=WRITE_FIRST, dma_len=2 * PMTU), expect_nak(1, psn=PA % 2**24, msn=0), wait=NEW_QP),  # FIRST shorter than PMTU
    step(make_write(PA, opcode=WRITE_MIDDLE, dma_len=3 * PMTU), expect_nak(1, psn=PA % 2**24, msn=0), wait=NEW_QP),  # MIDDLE shorter than PMTU
    step(make_write(PA, opcode=WRITE_LAST, payload_len=0, dma_len=PMTU + 8), expect_nak(1, psn=PA % 2**24, msn=0), wait=NEW_QP),  # LAST with no payload
    step(make_write(PA, opcode=WRITE_LAST, payload_len=200, dma_len=PMTU + 100), expect_nak(1, psn=PA % 2**24, msn=0), wait=NEW_QP),  # LAST longer than the remainder (100)
    step(make_write(PA, opcode=WRITE_LAST, payload_len=50, dma_len=2 * PMTU + 100), expect_nak(1, psn=PA % 2**24, msn=0), wait=NEW_QP),  # LAST shorter than the remainder (100)

    # a length error that closes a hole: NAK with its own PSN and the MSN before it; the packet ahead is not completed
    step(make_write(PA), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 2, ar=False)),
    step(make_write(PA + 1, dma_len=65, ecn=3), expect_nak(1, psn=(PA + 1) % 2**24, msn=1)),
    step(make_write(PA + 3), wait=NEW_QP),  # QP in ERROR: no reply

    # R_Key violation (Table 6-14): NAK Remote Access Error, QP to ERROR. ERROR is sticky: every packet after it is dropped
    # silently (no ACK, SACK, NACK or second NAK), nothing is written and no ImmDt is released, until ./test sets the QP up again
    step(make_write(PA, seed=0x0E), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 1, r_key=R_KEY[0] ^ 0xFFFF), expect_nak(2, psn=(PA + 1) % 2**24, msn=1)),
    step(make_write(PA + 1)),                                                  # same PSN, right key
    step(make_write(PA + 2)),                                                  # next in order
    step(make_write(PA)),                                                      # duplicate: re-ACKed if the QP were in RTS
    step(make_write(PA + 1000)),                                               # out of window: NACK 0x0B in RTS
    step(make_write(PA + 3, dscp=10)),                                         # trimmed: NACK 0x01 in RTS
    step(make_write(PA + 4, ecn=3, rtx=True)),                                 # CE + rtx: SACK in RTS
    step(make_write(PA + 5, opcode=WRITE_ONLY_IMM, rqmsn=1, imm=0xdead0001)),  # ./test must not print ImmDt 0xdead0001
    step(make_write(PA + 6, r_key=R_KEY[0] ^ 0xFFFF), wait=NEW_QP),            # a second error: no second NAK

    # memory region bounds: the last 64 bytes are accepted, a Write across the end or below the start is not
    step(make_write(PA, va=VADDR_BASE[0] + MEM_SIZE - 64), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 1, va=VADDR_BASE[0] + MEM_SIZE - 32), expect_nak(2, psn=(PA + 1) % 2**24, msn=1), wait=NEW_QP),
    step(make_write(PA, va=VADDR_BASE[0] - 64), expect_nak(2, psn=PA % 2**24, msn=0), wait=NEW_QP),

    # max_wimm_inflight = 32: after RQMSN 1 the head is 2, RQMSN 33 still fits, RQMSN 34 does not: NAK Invalid Request
    step(make_write(PA, ar=False)),
    step(make_write(PA + 1, opcode=WRITE_ONLY_IMM, rqmsn=1, imm=0xb0000001), expect_ack(PA + 1, msn=2), expect_sack(PA + 1, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 3, opcode=WRITE_ONLY_IMM, rqmsn=33, imm=0xb0000021), expect_sack(PA + 1, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x5, ooo_count=1)),
    step(make_write(PA + 4, opcode=WRITE_ONLY_IMM, rqmsn=34, imm=0xb0000022), expect_nak(1, psn=(PA + 4) % 2**24, msn=2)),
    step(make_write(PA + 2), wait=NEW_QP),  # QP in ERROR: no reply, the ImmDt of RQMSN 33 is never released

    # multi-packet messages: FIRST / MIDDLE carry exactly PMTU bytes, the interface needs an MTU of at least 4200
    step(make_write(PA, opcode=WRITE_FIRST, payload_len=PMTU, seed=0xa1, va=VADDR_BASE[0] + 0x10000, dma_len=2 * PMTU + 100), expect_ack(PA, msn=0), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 1, opcode=WRITE_MIDDLE, payload_len=PMTU, seed=0xa2, va=VADDR_BASE[0] + 0x10000 + PMTU, dma_len=2 * PMTU + 100), expect_ack(PA + 1, msn=0), expect_sack(PA + 1, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 2, opcode=WRITE_LAST, payload_len=100, seed=0xa3, va=VADDR_BASE[0] + 0x10000 + 2 * PMTU, dma_len=2 * PMTU + 100), expect_ack(PA + 2, msn=1), expect_sack(PA + 2, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),

    # TSETH on every packet, message ending with LAST_IMM (ImmDt 0x5A5A5A5A)
    step(make_write(PA + 3, opcode=WRITE_FIRST, payload_len=PMTU, ts=True, tx_timestamp=0x1111, rqmsn=1, va=VADDR_BASE[0] + 0x14000, dma_len=PMTU + 50), expect_ack(PA + 3, msn=1), expect_sack(PA + 3, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0, tx_timestamp=0x1111)),
    step(make_write(PA + 4, opcode=WRITE_LAST_IMM, payload_len=50, ts=True, tx_timestamp=0x2222, rqmsn=1, va=VADDR_BASE[0] + 0x14000 + PMTU, dma_len=PMTU + 50, imm=0x5a5a5a5a), expect_ack(PA + 4, msn=2), expect_sack(PA + 4, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0, tx_timestamp=0x2222)),

    # two messages out of order: A = PA + 5..8, B = PA + 9..11 (testbench rows 15a-h)
    step(make_write(PA + 10, opcode=WRITE_MIDDLE, payload_len=PMTU, ar=False, va=VADDR_BASE[0] + 0x30000 + PMTU, dma_len=2 * PMTU + 50)),
    step(make_write(PA + 7, opcode=WRITE_MIDDLE, payload_len=PMTU, ar=False, va=VADDR_BASE[0] + 0x20000 + 2 * PMTU, dma_len=3 * PMTU + 100)),
    step(make_write(PA + 11, opcode=WRITE_LAST, payload_len=50, va=VADDR_BASE[0] + 0x30000 + 2 * PMTU, dma_len=2 * PMTU + 50), expect_sack(PA + 4, ack_psn_offset=7, sack_offset=0, sack_bitmap=0xc9, ooo_count=3)),
    step(make_write(PA + 5, opcode=WRITE_FIRST, payload_len=PMTU, ar=False, va=VADDR_BASE[0] + 0x20000, dma_len=3 * PMTU + 100)),
    step(make_write(PA + 8, opcode=WRITE_LAST, payload_len=100, va=VADDR_BASE[0] + 0x20000 + 3 * PMTU, dma_len=3 * PMTU + 100), expect_sack(PA + 5, ack_psn_offset=3, sack_offset=0, sack_bitmap=0x6d, ooo_count=4)),
    step(make_write(PA + 9, opcode=WRITE_FIRST, payload_len=PMTU, ar=False, va=VADDR_BASE[0] + 0x30000, dma_len=2 * PMTU + 50)),
    step(make_write(PA + 10, opcode=WRITE_MIDDLE, payload_len=PMTU, va=VADDR_BASE[0] + 0x30000 + PMTU, dma_len=2 * PMTU + 50), expect_ack(PA + 5, msn=2), expect_sack(PA + 5, ack_psn_offset=5, sack_offset=0, sack_bitmap=0x7d, ooo_count=5)),  # duplicate
    step(make_write(PA + 6, opcode=WRITE_MIDDLE, payload_len=PMTU, ar=False, va=VADDR_BASE[0] + 0x20000 + PMTU, dma_len=3 * PMTU + 100), expect_ack(PA + 11, msn=4), expect_sack(PA + 11, ack_psn_offset=-5, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # closes the hole: both messages complete

    # a full-PMTU LAST with AR = 0 completes its message without an ACK; its retransmission (rtx) is a duplicate
    step(make_write(PA + 12, opcode=WRITE_FIRST, payload_len=PMTU, va=VADDR_BASE[0] + 0x40000, dma_len=2 * PMTU), expect_ack(PA + 12, msn=4), expect_sack(PA + 12, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 13, opcode=WRITE_LAST, payload_len=PMTU, ar=False, va=VADDR_BASE[0] + 0x40000 + PMTU, dma_len=2 * PMTU)),
    step(make_write(PA + 13, opcode=WRITE_LAST, payload_len=PMTU, rtx=True, va=VADDR_BASE[0] + 0x40000 + PMTU, dma_len=2 * PMTU), expect_ack(PA + 13, msn=5), expect_sack(PA + 13, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0, rtx=1)),

    # ONLY longer than PMTU: NAK Invalid Request, QP to ERROR
    step(make_write(PA + 14, payload_len=PMTU + 4), expect_nak(1, psn=(PA + 14) % 2**24, msn=5), wait=NEW_QP),
    
    # zero-length Writes and WriteIMMs. ./test must print the ImmDt 0xe0000001 .. 0xe0000006
    # in this order, and the memory rows +0x040 (11..), +0x0c0 (31..), +0x100 (51..), +0x200 (81..)
    step(make_write(PA, opcode=WRITE_ONLY_IMM, payload_len=0, rqmsn=1, imm=0xe0000001), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # zero-length ONLY_IMM in order: released at once, nodata
    step(make_write(PA + 1, seed=0x11), expect_ack(PA + 1, msn=2), expect_sack(PA + 1, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # row +0x040: the data path still works after it
    step(make_write(PA + 3, opcode=WRITE_ONLY_IMM, seed=0x31, rqmsn=2, imm=0xe0000002), expect_sack(PA + 1, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x5, ooo_count=1)),  # WriteIMM ahead of a hole: row +0x0c0 written now, ImmDt held
    step(make_write(PA + 2, payload_len=0), expect_ack(PA + 3, msn=4), expect_sack(PA + 3, ack_psn_offset=-1, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # zero-length ONLY closes the hole: releases 0xe0000002, nodata
    step(make_write(PA + 5, opcode=WRITE_ONLY_IMM, payload_len=0, rqmsn=3, imm=0xe0000003), expect_sack(PA + 3, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x5, ooo_count=1)),  # zero-length ONLY_IMM ahead of a hole: held
    step(make_write(PA + 4, seed=0x51), expect_ack(PA + 5, msn=6), expect_sack(PA + 5, ack_psn_offset=-1, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # row +0x100: a Write with data closes the hole, 0xe0000003 waits for its write completion
    step(make_write(PA + 6, opcode=WRITE_ONLY_IMM, payload_len=0, rqmsn=4, imm=0xe0000004), expect_ack(PA + 6, msn=7), expect_sack(PA + 6, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # two zero-length ONLY_IMM back to back
    step(make_write(PA + 7, opcode=WRITE_ONLY_IMM, payload_len=0, rqmsn=5, imm=0xe0000005), expect_ack(PA + 7, msn=8), expect_sack(PA + 7, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    step(make_write(PA + 8, opcode=WRITE_ONLY_IMM, seed=0x81, rqmsn=6, imm=0xe0000006), expect_ack(PA + 8, msn=9), expect_sack(PA + 8, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0), wait=NEW_QP),  # row +0x200: a WriteIMM with data after them still needs its own completion

    # more zero-length WriteIMMs: ./test must print 0xf0000001, 0xf0000002, 0xf0000003 once each, memory untouched
    step(make_write(PA, opcode=WRITE_ONLY_IMM, payload_len=0, rqmsn=1, imm=0xf0000001, r_key=R_KEY[0] ^ 0xFFFF), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # wrong R_Key: not checked
    step(make_write(PA, opcode=WRITE_ONLY_IMM, payload_len=0, rqmsn=1, imm=0xf0000001), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # duplicate: no second ImmDt
    step(make_write(PA + 2, opcode=WRITE_ONLY_IMM, payload_len=0, rqmsn=2, imm=0xf0000002), expect_sack(PA, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x5, ooo_count=1)),  # held
    step(make_write(PA + 3, opcode=WRITE_ONLY_IMM, payload_len=0, rqmsn=3, imm=0xf0000003), expect_sack(PA, ack_psn_offset=3, sack_offset=0, sack_bitmap=0xd, ooo_count=2)),  # held
    step(make_write(PA + 1, payload_len=0), expect_ack(PA + 3, msn=4), expect_sack(PA + 3, ack_psn_offset=-2, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # releases both at once
    step(make_write(PA + 4, opcode=WRITE_LAST_IMM, payload_len=0, dma_len=PMTU + 50, rqmsn=4, imm=0xf0000004), expect_nak(1, psn=(PA + 4) % 2**24, msn=4), wait=NEW_QP),  # zero-length LAST_IMM is illegal: NAK, no ImmDt
]

# no receive WQE (Table 6-15): RECVS + 1 WriteIMMs held behind a hole at PA are released together by the packet that closes it.
# NAK Remote Operational Error with the PSN of the first WriteIMM without a WQE (the last one) and the MSN before it, QP to ERROR.
# Their data is already written (memory rows +0x040 ..), no ImmDt 0xd00000xx is released. Needs RECVS + 1 <= max_wimm_inflight (32)
if RECVS < 32:
    steps += [step(make_write(PA + i, opcode=WRITE_ONLY_IMM, ar=False, seed=i, rqmsn=i, imm=0xd0000000 | i)) for i in range(1, RECVS + 2)]
    steps += [
        step(make_write(PA), expect_nak(3, psn=(PA + RECVS + 1) % 2**24, msn=0)),
        step(make_write(PA + RECVS + 2), wait=NEW_QP),  # QP in ERROR: no reply
    ]
else:
    print(f"RECVS = {RECVS}: the no receive WQE scenario needs RECVS < 32 (./test -r), skipped")

# isolation between QP A and QP B: B's PSN space starts at PB
if N_QPS >= 2:
    PB = FIRST_PSN[1]
    steps += [
        # isolation between QP A and QP B (needs N_QPS >= 2). ./test must print ImmDt 0xa0000001 with QPN of A and
        # 0xb0000001 with QPN of B; memory A rows +0x000..+0x0c0 (seeds a1, a2, a3, a4), memory B rows +0x000..+0x0c0 (b1..b4)
        step(make_write(PA, seed=0xa1), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # A in order
        step(make_write(PB, qp=1, seed=0xb1), expect_ack(PB, msn=1), expect_sack(PB, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # B in order: its own PSN space and MSN
        step(make_write(PA + 2, seed=0xa3), expect_sack(PA, ack_psn_offset=2, sack_offset=0, sack_bitmap=0x5, ooo_count=1)),  # hole on A: SACK only
        step(make_write(PB + 1, qp=1, seed=0xb2), expect_ack(PB + 1, msn=2), expect_sack(PB + 1, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # B not affected by the hole on A
        step(make_write(PA + 1, seed=0xa2), expect_ack(PA + 2, msn=3), expect_sack(PA + 2, ack_psn_offset=-1, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # A closes its hole
        step(make_write(PA + 3, opcode=WRITE_ONLY_IMM, seed=0xa4, rqmsn=1, imm=0xa0000001), expect_ack(PA + 3, msn=4), expect_sack(PA + 3, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # WriteIMM on A: RQMSN starts at 1
        step(make_write(PB + 2, qp=1, opcode=WRITE_ONLY_IMM, seed=0xb3, rqmsn=1, imm=0xb0000001), expect_ack(PB + 2, msn=3), expect_sack(PB + 2, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # WriteIMM on B: RQMSN also starts at 1
        step(make_write(PA + 4, r_key=R_KEY[1]), expect_nak(2, psn=(PA + 4) % 2**24, msn=4)),  # R_Key of B on A: NAK Remote Access, A to ERROR
        step(make_write(PA + 5)),  # A in ERROR: no reply
        step(make_write(PB + 3, qp=1, seed=0xb4), expect_ack(PB + 3, msn=4), expect_sack(PB + 3, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # B still works
        step(make_write(PB + 4, qp=1, va=VADDR_BASE[0]), expect_nak(2, psn=(PB + 4) % 2**24, msn=4), wait=NEW_QP),  # address in A's region with B's R_Key: NAK Remote Access on B
    ]

# every QP in turn, 3 rounds (needs N_QPS >= 2): each keeps its own PSN space and MSN, and in the last round its own
# RQMSN (WriteIMM with RQMSN 1). ./test must print one ImmDt 0xc0000i02 per QP, with QPN of QP i, and memory rows
# +0x000, +0x040, +0x080 of each QP with seeds 0xi0, 0xi1, 0xi2 (i = 1 for A, 2 for B, ...)
if N_QPS >= 2:
    for k in range(3):
        for i in range(N_QPS):
            last_round = k == 2
            steps.append(step(
                make_write(FIRST_PSN[i] + k, qp=i, seed=((i + 1) << 4) | k,
                           opcode=WRITE_ONLY_IMM if last_round else WRITE_ONLY,
                           rqmsn=1 if last_round else 0, imm=0xc0000000 | ((i + 1) << 8) | k if last_round else 0),
                expect_ack(FIRST_PSN[i] + k, msn=k + 1),
                expect_sack(FIRST_PSN[i] + k, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0),
                wait=NEW_QP if (last_round and i == N_QPS - 1) else 0))

# duplicate ACK MSN under back-to-back traffic (testbench scenario S8): a duplicate's ACK carries the MSN of its cack_psn,
# whatever is right behind or in front of it. Each pair is one sendmmsg (burst=True). A DUT that reads the MSN when the ACK
# leaves (before the fix) can answer the first duplicate with MSN 1 (the original's update not done yet) and the second
# with MSN 4 (the new Write's update already done)
steps += [
    step(make_write(PA, seed=0x61), expect_ack(PA, msn=1), expect_sack(PA, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    # a Write and, right behind it, its duplicate: both ACKed with MSN 2
    step(make_write(PA + 1, seed=0x62), expect_ack(PA + 1, msn=2), expect_sack(PA + 1, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0), burst=True),
    step(make_write(PA + 1, seed=0x62), expect_ack(PA + 1, msn=2), expect_sack(PA + 1, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),  # duplicate
    step(make_write(PA + 2, seed=0x63), expect_ack(PA + 2, msn=3), expect_sack(PA + 2, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0)),
    # a duplicate of an older PSN and, right behind it, a new Write: the duplicate is ACKed with MSN 3 (cack PA + 2), the new one with 4
    step(make_write(PA + 1, seed=0x62), expect_ack(PA + 2, msn=3), expect_sack(PA + 2, ack_psn_offset=-1, sack_offset=0, sack_bitmap=0x1, ooo_count=0), burst=True),  # duplicate
    step(make_write(PA + 3, seed=0x64), expect_ack(PA + 3, msn=4), expect_sack(PA + 3, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0), wait=NEW_QP),
]

CANARY = 0xEE  # CANARY of ./test


def expected_memory(steps, qp=0):
    """Memory of QP qp of ./test (0 = A, 1 = B, ...) at the end of each QP run (a run ends with a step that waits NEW_QP,
    then ./test refills the memory). A packet is written when its QP is not in ERROR, no NAK / NACK is expected for it,
    its opcode is an MRC Write, its QPN is this QP's and its PSN is new (not a duplicate, not behind the window).
    Only packets sent to this QP change its state: a NAK on another QP does not put this one in ERROR."""
    qpn, vaddr_base, first_psn = FPGA_QPN[qp], VADDR_BASE[qp], FIRST_PSN[qp]
    runs, errors = [], []  # errors[run]: this QP ends the run in ERROR
    mem = bytearray([CANARY]) * MEM_SIZE
    received = set()
    cack = first_psn % 2**24  # next PSN in order
    error = False
    for s in steps:
        w = s["send"]["write"]
        mine = w["dest_qp"] == qpn
        nak = any(e["type"] in ("NAK", "NACK") for e in s["expect"])
        behind = (w["psn"] - cack) % 2**24 > 0x800000
        if (mine and not error and not nak and not behind and w["opcode"] in range(WRITE_FIRST, WRITE_ONLY_IMM + 1)
                and w["psn"] not in received):
            received.add(w["psn"])
            off = w["va"] - vaddr_base
            mem[off:off + len(w["data"])] = w["data"]
            while cack in received:
                cack = (cack + 1) % 2**24
        if mine and any(e["type"] == "NAK" for e in s["expect"]):
            error = True
        if s["wait"] >= NEW_QP or s is steps[-1]:
            runs.append(bytes(mem))
            errors.append(error)
            mem = bytearray([CANARY]) * MEM_SIZE
            received = set()
            cack = first_psn % 2**24
            error = False
    return runs, errors


def dump_memory(mem, path, qp=0):
    """Rows that are not all canary, in the format of ./test"""
    with open(path, "w") as f:
        for row in range(0, len(mem), 16):
            chunk = mem[row:row + 16]
            if chunk.count(CANARY) == len(chunk):
                continue
            f.write(f"mem +0x{row:06x} (vaddr 0x{VADDR_BASE[qp] + row:x}): {' '.join(f'{b:02x}' for b in chunk)}\n")


def print_expected_memory(steps):
    print(f"\nExpected memory ({MEM_SIZE} bytes, CRC32 as printed by ./test at each QP reset):")
    mems, errs = zip(*[expected_memory(steps, qp) for qp in range(N_QPS)])  # mems[qp][run], errs[qp][run]
    for run_i in range(len(mems[0])):
        crcs, paths = [], []
        for qp in range(N_QPS):
            path = f"expected_mem_{QP_NAMES[qp]}_run{run_i + 1}.txt"
            dump_memory(mems[qp][run_i], path, qp)
            crcs.append(f"{QP_NAMES[qp]} CRC32 0x{zlib.crc32(mems[qp][run_i]):08x}")
            #paths.append(path)
        #print(f"  run {run_i + 1:2d}:  {'  '.join(crcs)}  ({', '.join(paths)})")
        in_error = "".join(f" {QP_NAMES[qp]}" for qp in range(N_QPS) if errs[qp][run_i])
        print(f"  run {run_i + 1:2d}:  {'  '.join(crcs)}  QPs in ERROR:{in_error or ' none'}")


def capture_steps(n, length):
    # n in-order WRITE ONLY of length bytes on QP A, one burst: every packet is accepted and written to memory
    out, cnt = [], 0
    for i in range(n):
        last = i == n - 1
        cnt += max(length, 1024)  # sack_trigger_cnt of rx_rsp_check (7.5.2)
        expected = [expect_ack(PA + i, msn=n)] if last else []
        if last or cnt > 16384:   # MRC_SACK_GEN_THRESHOLD
            expected.append(expect_sack(PA + i, ack_psn_offset=0, sack_offset=0, sack_bitmap=0x1, ooo_count=0))
            cnt = 0
        out.append(step(make_write(PA + i, payload_len=length, seed=i, ar=last), *expected))
    return out


if __name__ == "__main__":
    if hasattr(config, "CAPTURE"):
        steps = capture_steps(config.CAPTURE, getattr(config, "CAPTURE_LEN", PMTU))
    run(steps)
    print_expected_memory(steps)
