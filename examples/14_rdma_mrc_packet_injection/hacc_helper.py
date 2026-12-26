#!/usr/bin/env python3
"""Interactive checks for the Coyote + MRC test setup on HACC (example 14). README.md has the full guide.

Where: on the FPGA host (the node whose card you test). The traffic host (PEER) is reached with ssh, without a password
(ssh -o BatchMode=yes); the home folder is shared between the HACC nodes.

Setup, once, on the FPGA host:
    cp <coyote>/examples/14_rdma_mrc_packet_injection/{hacc_helper.py,ila_capture.tcl} ~
    cp <build_hw>/bitstreams/cyt_top.ltx ~/cyt_top.ltx      # probes of the loaded bitstream (menu entry p copies it)
    vivado must be in PATH (ILAs and JTAG serials)

Run:
    1. ./test with its output saved (-X 1048576: the expected memory of requestor.py is 1 MiB per QP):
           cd <coyote>/examples/14_rdma_mrc_packet_injection/sw/build_server
           ./test -p <data1 IP of the traffic host> -X 1048576 -n 1 | tee ~/test_out.txt
    2. in a second terminal:
           PEER=<traffic host name hacc-u55c-xx> SERIAL=<card JTAG serial> python3 ~/hacc_helper.py

Settings: the environment variables in S below (PEER, SERIAL, COYOTE, LTX, TCL, TEST_OUT, IFACE, SYSFS), or menu entry s.
First session: entries 1, 3 (finds SERIAL if there is one board), 4, 5, 6, then 11 (ARP warm-up) and 10 (full functional
test: requestor.py on the traffic host, its PASS/FAIL and the memory CRC32 of every run against ./test). 12 measures with
the ILAs how many packets are in the FPGA at once; h is the health check when something hangs; p reprograms the card.

The ILAs are armed through ila_capture.tcl (vivado batch, modes list / now / arrival / roce / roce_wr / sanity / capture /
stall). Captures go to the home folder: hc_now, hc_stall, hc_<mode> (.csv and .vcd).
"""
import csv, glob, os, queue, re, shlex, signal, subprocess, tempfile, threading, time, zlib

HOME = os.path.expanduser("~")
S = {   # settings: environment variable of the same name, else the default; change them with the "s" entry
    "COYOTE":   os.environ.get("COYOTE", f"{HOME}/Coyote"),
    "PEER":     os.environ.get("PEER", ""),                      # traffic host, e.g. hacc-u55c-11
    "SERIAL":   os.environ.get("SERIAL", ""),                    # JTAG serial of this card, e.g. XFL14VH3AUBQA
    "LTX":      os.environ.get("LTX", f"{HOME}/cyt_top.ltx"),
    "TCL":      os.environ.get("TCL", f"{HOME}/ila_capture.tcl"),
    "TEST_OUT": os.environ.get("TEST_OUT", f"{HOME}/test_out.txt"),
    "IFACE":    os.environ.get("IFACE", "data1"),
    "SYSFS":    os.environ.get("SYSFS", "/sys/kernel/coyote_sysfs_0"),
}
EX = lambda: f"{S['COYOTE']}/examples/14_rdma_mrc_packet_injection"
CANARY_CRC = f"0x{zlib.crc32(bytes([0xEE]) * 1048576):08x}"     # 1 MB never written (./test -X 1048576)
ANSI = re.compile(r"\x1b\[[0-9;]*m")
G, Y, R, B, X = "\033[32m", "\033[33m", "\033[31m", "\033[1m", "\033[0m"


def ok(msg):   print(f"  {G}PASS{X}  {msg}")
def warn(msg): print(f"  {Y}WARN{X}  {msg}")
def bad(msg):  print(f"  {R}FAIL{X}  {msg}")
def info(msg): print(f"        {msg}")
def title(msg): print(f"\n{B}== {msg} =={X}")


def sh(cmd, timeout=30):
    """Run a shell command here; return (exit code, output)."""
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, "timeout"

def peer(cmd, timeout=30):
    """Run a command on the traffic host."""
    if not S["PEER"]:
        return -2, "PEER not set (menu entry s)"
    return sh(f"ssh -o BatchMode=yes -o ConnectTimeout=5 {S['PEER']} {shlex.quote(cmd)}", timeout)

def vivado(mode, out="x", timeout=120, on_armed=None):
    """Run ila_capture.tcl; return (all output, True if it wrote out.csv). on_armed() runs when the ILA is armed."""
    cmd = ["vivado", "-mode", "batch", "-nojournal", "-nolog", "-source", S["TCL"],
           "-tclargs", mode, S["LTX"], S["SERIAL"], out]
    p = subprocess.Popen(cmd, cwd=HOME, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    lines, q = [], queue.Queue()
    threading.Thread(target=lambda: [q.put(l) for l in p.stdout] + [q.put(None)], daemon=True).start()
    end = time.time() + timeout
    while time.time() < end:
        try:
            line = q.get(timeout=1)
        except queue.Empty:
            continue
        if line is None:
            break
        lines.append(line.rstrip())
        if line.startswith("ARMED") and on_armed:
            on_armed()
    else:
        os.killpg(p.pid, signal.SIGKILL)   # vivado and the hw_server it started
    p.wait()
    text = "\n".join(lines)
    return text, f"WROTE {out}.csv" in text

def vivado_errors(text):
    """Explain a failed ila_capture.tcl run from its output."""
    for key, why in (("TARGETS:", "the serial matches no single JTAG target (entry 3 lists them)"),
                     ("NO ILA HAS A PROBE", "the bitstream has no ILA with the probe this mode needs (entry 4)"),
                     ("No matching hw_ilas", "Vivado sees no ILA: card reprogrammed/reset, or .ltx from another build"),
                     ("PATTERN", "a probe name pattern matched zero or several probes"),
                     ("NO TRIGGER", "no trigger within the 10 minutes of ila_capture.tcl")):
        if key in text:
            return why
    return "see the Vivado output (run ila_capture.tcl by hand)"


def sysfs(name):
    try:
        return open(f"{S['SYSFS']}/{name}").read()
    except OSError:
        return None

def kv(text):
    """'Label: 123' lines into {label: 123}."""
    return {m.group(1).strip(): int(m.group(2)) for m in re.finditer(r"^\s*([A-Za-z][A-Za-z /]*):\s*(\d+)\s*$", text or "", re.M)}

def test_out():
    try:
        return ANSI.sub("", open(S["TEST_OUT"], errors="replace").read())
    except OSError:
        return None

def last_cmd(text):
    cmds = re.findall(r"^python3 requestor\.py .*$", text or "", re.M)
    return re.sub(r" > log_requestor\.txt.*$", "", cmds[-1]) if cmds else None

def runs(text):
    """The last 'Memory CRC32 of every run so far' table of ./test, as a list of lines without 'run N:'."""
    tables = re.split(r"Memory CRC32 of every run so far.*\n", text or "")
    if len(tables) < 2:
        return []
    return [re.sub(r"\s+", " ", m.group(1)).strip() for m in re.finditer(r"^\s*run\s+\d+:(.*)$", tables[-1].split("\n\n")[0], re.M)]

def expected_runs(text):
    part = (text or "").split("Expected memory", 1)
    if len(part) < 2:
        return []
    return [re.sub(r"\s+", " ", m.group(1)).strip() for m in re.finditer(r"^\s*run\s+\d+:(.*)$", part[1], re.M)]

def read_csv(path):
    try:
        rows = list(csv.reader(open(path)))
    except OSError:
        return None, []
    return rows[0], [r for r in rows[1:] if r and r[0].strip().isdigit()]

def leaf_col(header, leaf):
    hits = [i for i, h in enumerate(header) if h.split("/")[-1].split("[")[0] == leaf]
    return hits[0] if len(hits) == 1 else None

def sub_col(header, *keys):
    hits = [i for i, h in enumerate(header) if all(k in h for k in keys)]
    return hits[0] if len(hits) == 1 else None

def wait_idle(max_s=30):
    """Wait until ./test is waiting for packets: no output for 3 s and no 'Packets:' line after its last command."""
    end = time.time() + max_s
    while time.time() < end:
        t = test_out()
        if t is not None:
            tail = t[t.rfind("python3 requestor.py"):]
            if time.time() - os.path.getmtime(S["TEST_OUT"]) > 3 and "Packets:" not in tail:
                return True
        time.sleep(1)
    return False


def c_env():
    title("Environment and settings")
    for k, v in S.items():
        info(f"{k:9s}= {v or '(empty)'}")
    for path, what in ((S["TCL"], "ila_capture.tcl"), (S["LTX"], "probe file .ltx"), (EX(), "example 14 folder"),
                       (f"{EX()}/requestor.py", "requestor.py"), (f"{EX()}/config.py", "config.py")):
        (ok if os.path.exists(path) else bad)(f"{what}: {path}")
    rc, out = sh("command -v vivado")
    (ok if rc == 0 else bad)(f"vivado in PATH: {out or 'not found'}")
    rc, out = peer("hostname && command -v python3")
    if rc == 0:
        ok(f"ssh to the traffic host works ({out.splitlines()[0]})")
    else:
        bad(f"ssh to the traffic host: {out}")

def c_board():
    title("Board and driver")
    rc, out = sh("lspci -d 10ee:")
    (ok if out else bad)(f"AMD/Xilinx PCIe functions: {len(out.splitlines()) if out else 0}")
    for l in out.splitlines():
        info(l)
    rc, out = sh("lsmod | grep -i coyote")
    (ok if out else bad)(f"Coyote driver module: {out.split()[0] if out else 'not loaded'}")
    cnfg = sysfs("cyt_attr_cnfg")
    if cnfg is None:
        bad(f"{S['SYSFS']} not readable: driver not loaded or card not programmed")
        return
    ok("Coyote sysfs readable")
    c = kv(cnfg)
    for key, want in (("enabled streams", 1), ("enabled RDMA", 1)):
        (ok if c.get(key) == want else bad)(f"{key}: {c.get(key)}")
    info(f"vFPGAs {c.get('number of vFPGAs')}, card memory {c.get('enabled memory')}, "
         f"hugepage TLB page {c.get('tlb hugepage page size')} B")

def c_serial():
    title("JTAG targets (serials)")
    tcl = tempfile.NamedTemporaryFile("w", suffix=".tcl", delete=False)
    tcl.write("open_hw_manager\nconnect_hw_server -url localhost:3121\n"
              "if {[catch {set ts [get_hw_targets]}]} {set ts {}}\nforeach t $ts {puts \"TARGET $t\"}\nexit\n")
    tcl.close()
    rc, out = sh(f"vivado -mode batch -nojournal -nolog -source {tcl.name}", timeout=120)
    os.unlink(tcl.name)
    serials = [l.split("/")[-1] for l in out.splitlines() if l.startswith("TARGET ")]
    if not serials:
        bad("no JTAG target found (no hw_server access, or no board on this node)")
        return
    for s in serials:
        (ok if s == S["SERIAL"] else info)(f"{s}" + ("   <- SERIAL" if s == S["SERIAL"] else ""))
    if not S["SERIAL"] and len(serials) == 1:
        S["SERIAL"] = serials[0]
        ok(f"SERIAL set to {serials[0]} (the only board)")
    elif S["SERIAL"] not in serials:
        bad(f"SERIAL={S['SERIAL'] or '(empty)'} is not among them: set it with entry s")

ILAS = {}
def c_ilas(force=True):
    title("ILAs in the loaded bitstream")
    if ILAS and not force:
        return ILAS
    ILAS.clear()
    text, _ = vivado("list", timeout=150)
    m = re.search(r"has (\d+) ILA core", text)
    info(f"Vivado reports {m.group(1) if m else '?'} ILA core(s)")
    for l in text.splitlines():
        p = l.split()
        if len(p) == 4 and p[0] == "PROBE":
            ILAS.setdefault(p[1], []).append((int(p[2]), p[3].split("/")[-1].replace("\\", "")))
    if not ILAS:
        bad(f"no probes listed: {vivado_errors(text)}")
        return ILAS
    names = {n for probes in ILAS.values() for _, n in probes}
    for ila, probes in ILAS.items():
        info(f"{ila}: {len(probes)} probes")
    vf = any("rq_wr" in n for n in names)
    rc = {"inflight", "wr_inflight", "inflight_max", "wr_inflight_max", "ooo_arrival"} <= {n.split("[")[0] for n in names}
    (ok if vf else warn)("vFPGA ILA (rq_wr, sq_wr, payload): modes sanity / capture / stall")
    (ok if rc else warn)("roce_stack ILA (inflight, wr_inflight, ooo_arrival): modes now / arrival / roce / roce_wr")
    return ILAS

def c_test():
    title("./test (responder program)")
    rc, out = sh("pgrep -af '[.]/test|build_server/[t]est'")
    (ok if out else bad)(f"./test process: {out or 'not running'}")
    p_ip = re.search(r"-p\s+(\S+)", out or "")
    t = test_out()
    if t is None:
        bad(f"{S['TEST_OUT']} missing: start ./test with '| tee {S['TEST_OUT']}'")
        return
    age = time.time() - os.path.getmtime(S["TEST_OUT"])
    info(f"{S['TEST_OUT']}: last written {age:.0f} s ago")
    cmd = last_cmd(t)
    (ok if cmd else bad)("a requestor command was printed" if cmd else "no requestor command printed yet")
    if p_ip:
        info(f"./test replies to -p {p_ip.group(1)}")
    if "No activity for" in t[t.rfind("python3 requestor.py"):]:
        bad("./test stopped itself after 120 s without packets: restart it")
    if "still in ERROR after the reset" in t:
        bad("a QP stayed in ERROR after a reset: reprogram the card")
    table = runs(t)
    if table:
        info(f"{len(table)} run(s) so far, last: {table[-1]}")
        untouched = [r for r in table[-3:] if r.count(CANARY_CRC) == r.count("CRC32")]
        (warn if len(untouched) == 3 else ok)("memory written in the last runs" if len(untouched) < 3 else
              f"the last 3 runs left memory untouched ({CANARY_CRC}): write path stuck? (entry 8)")
    idle = wait_idle(1)
    (ok if idle else info)("waiting for packets" if idle else "busy, or a run just ended")

def c_network():
    title("Network configuration")
    t = test_out() or ""
    fpga_ip = re.search(r'FPGA_IP\s*=\s*"([\d.]+)"', t)
    dport = re.search(r"DST_PORT\s*=\s*(\d+)", t)
    cfg = open(f"{EX()}/config.py").read() if os.path.exists(f"{EX()}/config.py") else ""
    c_ip = re.search(r'^FPGA_IP\s*=\s*"([\d.]+)"', cfg, re.M)
    c_port = re.search(r"^DST_PORT\s*=\s*(\d+)", cfg, re.M)
    c_my = re.search(r'^MY_IP\s*=\s*"([\d.]+)"', cfg, re.M)
    if fpga_ip and c_ip:
        (ok if fpga_ip.group(1) == c_ip.group(1) else bad)(f"FPGA_IP: ./test {fpga_ip.group(1)}, config.py {c_ip.group(1)}")
    if dport and c_port:
        (ok if dport.group(1) == c_port.group(1) else bad)(f"DST_PORT: ./test {dport.group(1)}, config.py {c_port.group(1)}")
    rc, out = peer(f"ip -4 -o addr show {S['IFACE']}")
    pip = re.search(r"inet ([\d.]+)", out)
    if not pip:
        bad(f"no IPv4 on {S['IFACE']} of the traffic host: {out}")
        return
    ok(f"traffic host {S['IFACE']}: {pip.group(1)}")
    if c_my:
        (ok if c_my.group(1) == pip.group(1) else bad)(f"config.py MY_IP {c_my.group(1)}")
    _, ps = sh("pgrep -af '[.]/test|build_server/[t]est'")
    p_ip = re.search(r"-p\s+(\S+)", ps)
    if p_ip:
        (ok if p_ip.group(1) == pip.group(1) else bad)(f"./test -p {p_ip.group(1)} (where the FPGA replies)")
    if fpga_ip:
        rc, out = peer(f"ip route get {fpga_ip.group(1)}")
        (ok if f"dev {S['IFACE']}" in out else bad)(f"route to the FPGA: {out.splitlines()[0] if out else '?'}")
        rc, out = peer(f"ip neigh show {fpga_ip.group(1)}")
        (ok if "lladdr" in out else warn)(f"traffic host's ARP entry for the FPGA: {out or 'none yet (made on first send)'}")
    n = kv(sysfs("cyt_attr_nstats"))
    if n:
        (ok if n.get("ARP RX pkgs", 0) > 0 else warn)(
            f"FPGA ARP: {n.get('ARP RX pkgs')} received, {n.get('ARP TX pkgs')} sent"
            + ("" if n.get("ARP RX pkgs", 0) else "  -> its first replies may be dropped (entry 11)"))

def c_counters():
    title("FPGA packet counters (cyt_attr_nstats), 2 s apart")
    a = kv(sysfs("cyt_attr_nstats"))
    if not a:
        bad("cyt_attr_nstats not readable")
        return
    time.sleep(2)
    b = kv(sysfs("cyt_attr_nstats"))
    for k in a:
        d = b.get(k, 0) - a[k]
        info(f"{k:16s} {b.get(k, 0):>12d}" + (f"   (+{d})" if d else ""))
    if b.get("PSN drop cnt", 0) - a.get("PSN drop cnt", 0) > 0:
        warn("packets are being dropped by the PSN check right now")

def roce_counters(path):
    h, d = read_csv(path)
    if not d:
        return None
    out = {}
    for name in ("inflight", "wr_inflight", "inflight_max", "wr_inflight_max", "ooo_arrival"):
        i = leaf_col(h, name)
        out[name] = [int(r[i], 16) for r in d] if i is not None else None
    return out

def c_idle_counters():
    title("roce_stack counters now (should be 0 when idle)")
    text, wrote = vivado("now", "hc_now", timeout=150)
    if not wrote:
        bad(vivado_errors(text))
        return None
    c = roce_counters(f"{HOME}/hc_now.csv")
    for name in ("inflight", "wr_inflight"):
        if c and c[name] is not None and c[name + "_max"] is not None:
            v = c[name][-1]
            (ok if v == 0 else bad)(f"{name} = {v}   (max since reset {c[name + '_max'][-1]})"
                                    + ("" if v == 0 else "  -> packets stuck, or counted with no end point"))
    return c

def c_stuck():
    title("Is the write path stuck? (vFPGA ILA, 45 s)")
    info("arming 'stall': fires if a write command waits and is not accepted")
    text, wrote = vivado("stall", "hc_stall", timeout=75)
    if "ARMED" not in text:
        bad(f"could not arm: {vivado_errors(text)}")
        return
    if not wrote:
        ok("no stalled write command seen: the write path is free")
        return
    h, d = read_csv(f"{HOME}/hc_stall.csv")
    lv = {k: sum(int(r[i], 16) for r in d) for k, i in (
        ("command valid", sub_col(h, "rq_wr", "valid")), ("command ready", sub_col(h, "sq_wr", "ready")),
        ("payload valid", sub_col(h, "axis_rrsp_recv", "tvalid")), ("payload ready", sub_col(h, "axis_host_send[1]", "tready")))
        if i is not None}
    for k, v in lv.items():
        info(f"{k:14s} high in {v}/{len(d)} samples")
    if lv.get("command ready", 1) == 0 and lv.get("command valid") == len(d):
        bad("STUCK: Coyote never accepts the write command (address translation). Reprogram (entry p), restart ./test")
    elif lv.get("payload ready", 1) == 0 and lv.get("payload valid") == len(d):
        bad("STUCK: the host DMA never takes the payload. Reprogram (entry p), restart ./test")
    else:
        ok("a command waited briefly but the path moves: not stuck")

def run_requestor(extra=""):
    """Run the newest printed command on the traffic host; return its output without colours."""
    cmd = last_cmd(test_out())
    if not cmd:
        bad("no requestor command in test_out.txt")
        return None
    rc, out = peer(f"cd {EX()} && {cmd} {extra} > log_requestor.txt 2>&1; cat log_requestor.txt", timeout=600)
    return ANSI.sub("", out)

def c_functional(extra=""):
    title("Functional test" + (f" ({extra})" if extra else " (full suite)"))
    if not wait_idle():
        bad("./test is not waiting for packets (entry 6)")
        return
    before = len(runs(test_out()))
    info("running requestor.py on the traffic host ...")
    out = run_requestor(extra)
    if out is None:
        return
    res = re.search(r"^(PASS|FAIL).*$", out, re.M)
    rx = re.search(r"Received from the FPGA:\s*(\d+)", out)
    ie = re.search(r"Udp InErrors during the run:\s*(\d+)", out)
    missing = re.findall(r"^\[MISSING\].*$", out, re.M)
    if not res:
        bad("requestor.py printed no result:")
        for l in out.splitlines()[-10:]:
            info(l)
        return
    nacks = sum("type=NACK" in m and re.search(r"reason=0x[12]\b", m) is not None for m in missing)
    if res.group(1) == "PASS":
        ok(res.group(0))
    elif ie and nacks and len(missing) == nacks and int(ie.group(1)) >= nacks:
        ok(f"only the {nacks} trim NACK(s) missing, and Udp InErrors = {ie.group(1)}: dropped by the kernel (expected)")
    else:
        bad(res.group(0))
        for m in missing[:12]:
            info(m)
        if rx and rx.group(1) == "0":
            info("nothing at all came back: network (entry 5) or the FPGA's first replies (entry 11)")
    exp = expected_runs(out)
    info(f"waiting for ./test to close the run(s) ...")
    end = time.time() + 40
    while time.time() < end and len(runs(test_out())) < before + len(exp):
        time.sleep(1)
    got = runs(test_out())[before:]
    if not exp or len(got) < len(exp):
        warn(f"could not compare memory: expected {len(exp)} run(s), ./test closed {len(got)}")
        return
    diff = [i for i, (e, g) in enumerate(zip(exp, got[-len(exp):])) if e != g]
    if not diff:
        ok(f"memory CRC32 of all {len(exp)} run(s) equal the expected ones")
    else:
        bad(f"memory differs in {len(diff)} of {len(exp)} run(s)")
        for i in diff[:5]:
            info(f"run {i + 1}: expected {exp[i]}")
            info(f"        got      {got[-len(exp):][i]}")

def c_warmup():
    title("ARP warm-up (one throw-away write)")
    if not wait_idle():
        bad("./test is not waiting for packets")
        return
    run_requestor("CAPTURE=1 CAPTURE_LEN=64")
    ok("sent; the FPGA has now asked for the traffic host's MAC")
    info("waiting for QPs reset ...")
    time.sleep(3)
    idle = wait_idle()
    (ok if idle else warn)("ready for the next run" if idle else "./test still busy")

MODES = {"1": ("arrival", "a packet arrives while an earlier one is still being written (arrival -> payload exit)"),
         "2": ("roce", "two packets between arrival and the PSN check"),
         "3": ("roce_wr", "two writes pending (write command -> last payload beat)"),
         "4": ("capture", "two writes pending, seen from the vFPGA ILA")}

def c_concurrency():
    title("Concurrency measurement")
    for k, (m, what) in MODES.items():
        info(f"{k}) {m:8s} {what}")
    m = MODES.get(input("  mode [1]: ").strip() or "1")
    if not m:
        return
    n = input("  packets per burst [64]: ").strip() or "64"
    if not wait_idle():
        bad("./test is not waiting for packets (entry 6)")
        return
    mode, out = m[0], f"hc_{m[0]}"
    for f in glob.glob(f"{HOME}/{out}.csv"):
        os.remove(f)
    sent = []
    def traffic():
        info(f"ILA armed, sending CAPTURE={n} on the traffic host ...")
        sent.append(run_requestor(f"CAPTURE={n} CAPTURE_LEN=4096 BURST={n}"))
    text, wrote = vivado(mode, out, timeout=240, on_armed=traffic)
    r = sent[0] if sent else ""
    res = re.search(r"^(PASS|FAIL).*$", r or "", re.M)
    info(f"requestor: {res.group(0) if res else 'no result'}")
    if "ARMED" not in text:
        bad(f"could not arm: {vivado_errors(text)}")
        return
    if not wrote:
        warn(f"no trigger: this overlap was not seen with {n} packets. Try a bigger burst (e.g. 256)")
        return
    if mode == "capture":
        h, d = read_csv(f"{HOME}/{out}.csv")
        cols = [sub_col(h, "rq_wr", "valid"), sub_col(h, "sq_wr", "ready"), sub_col(h, "axis_rrsp_recv", "tvalid"),
                sub_col(h, "axis_host_send[1]", "tready"), sub_col(h, "axis_rrsp_recv", "tlast")]
        occ = lo = hi = 0
        for row in d:
            v = [int(row[i], 16) for i in cols]
            occ += (v[0] and v[1]) - (v[2] and v[3] and v[4])
            lo, hi = min(lo, occ), max(hi, occ)
        most = hi - lo
    else:
        c = roce_counters(f"{HOME}/{out}.csv")
        if not c or None in (c["inflight"], c["wr_inflight"], c["ooo_arrival"]):
            bad("the capture lacks the inflight / wr_inflight / ooo_arrival columns")
            return
        both = [a + b for a, b in zip(c["inflight"], c["wr_inflight"])]
        most = {"arrival": max(both), "roce": max(c["inflight"]), "roce_wr": max(c["wr_inflight"])}[mode]
        info(f"inflight max {max(c['inflight'])}, wr_inflight max {max(c['wr_inflight'])}, "
             f"out-of-order arrivals {sum(c['ooo_arrival'])}")
    (ok if most >= 2 else warn)(f"{mode}: at least {most} packets at once" + ("  -> concurrency proven" if most >= 2 else ""))
    info(f"waveform: scp \"{os.environ.get('USER', 'you')}@{os.uname().nodename}:{HOME}/{out}.vcd\" .")

def c_health():
    title("Health (driver, ILAs, idle counters, write path, ARP)")
    c_board()
    if c_ilas(force=False):
        names = {n.split("[")[0] for p in ILAS.values() for _, n in p}
        if "inflight" in names:
            c_idle_counters()
        if any("rq_wr" in n for n in names):
            c_stuck()
    n = kv(sysfs("cyt_attr_nstats"))
    (ok if n.get("ARP RX pkgs", 0) else warn)(f"FPGA ARP replies received: {n.get('ARP RX pkgs', '?')}")

def c_program():
    title("Program the card (bitstream + driver of the same build)")
    bit, drv = f"{EX()}/hw/build_hw/bitstreams/cyt_top.bit", f"{S['COYOTE']}/driver/coyote_driver.ko"
    info(f"bitstream: {bit}\n        driver:    {drv}")
    if input("  stop ./test first; program now? [y/N]: ").strip().lower() != "y":
        return
    rc, out = sh(f"cd {S['COYOTE']}/util && bash program_hacc_local.sh {bit} {drv} 1", timeout=900)
    (ok if rc == 0 else bad)(f"program_hacc_local.sh exit {rc}")
    rc2, _ = sh(f"cp {bit[:-4]}.ltx {S['LTX']}")
    (ok if rc2 == 0 else bad)(f"copied the matching .ltx to {S['LTX']}")
    ILAS.clear()
    info(f"now start ./test:  cd {EX()}/sw/build_server && ./test -p <peer IP> -X 1048576 -n 1 | tee {S['TEST_OUT']}")

def c_settings():
    title("Settings (empty answer keeps the value)")
    for k in S:
        v = input(f"  {k} [{S[k]}]: ").strip()
        if v:
            S[k] = os.path.expanduser(v)
    ILAS.clear()


MENU = [("1", "Environment, files, ssh to the traffic host", c_env),
        ("2", "Board loaded and driver up?", c_board),
        ("3", "JTAG serial(s) of the boards on this node", c_serial),
        ("4", "Which ILAs are in the bitstream?", c_ilas),
        ("5", "Network configured correctly? (IPs, ports, route, ARP)", c_network),
        ("6", "Is ./test running and waiting?", c_test),
        ("7", "FPGA packet counters", c_counters),
        ("8", "Is the FPGA stuck? (write path, vFPGA ILA)", c_stuck),
        ("9", "Are the roce_stack counters at 0? (pipeline idle)", c_idle_counters),
        ("10", "Does it work functionally? (full suite: replies + memory)", c_functional),
        ("11", "ARP warm-up (one throw-away write)", c_warmup),
        ("12", "Were there multiple packets at once in the FPGA? (ILA)", c_concurrency),
        ("h", "Health: 2 + 4 + 9 + 8 + ARP", c_health),
        ("p", "Program the card", c_program),
        ("s", "Settings", c_settings)]

def main():
    while True:
        print(f"\n{B}MRC / Coyote checks{X}   card {S['SERIAL'] or '?'}  traffic host {S['PEER'] or '?'}")
        for key, text, _ in MENU:
            print(f"  {key:>3s}  {text}")
        print("    q  quit")
        choice = input("> ").strip().lower()
        if choice == "q":
            return
        for key, _, fn in MENU:
            if choice == key:
                try:
                    fn()
                except KeyboardInterrupt:
                    print("\n  interrupted")
                break
        else:
            print("  unknown entry")

if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print()
