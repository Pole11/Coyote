/**
 * This file is part of the Coyote <https://github.com/fpgasystems/Coyote>
 *
 * MIT Licence
 * Copyright (c) 2021-2025, Systems Group, ETH Zurich
 * All rights reserved.
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:

 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.

 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */

// FPGA side of the MRC Python test: sets up -n QPs (V0_AA, V0_AB, ...), prints the command for the requestor host,
// then prints every packet counter change, WriteIMM completion and memory change.

#include <iostream>
#include <fstream>
#include <memory>
#include <string>
#include <vector>
#include <cstring>
#include <csignal>
#include <ctime>
#include <chrono>
#include <unistd.h>
#include <arpa/inet.h>

#include <boost/program_options.hpp>

#include <coyote/cThread.hpp>
#include <constants.hpp>

static volatile std::sig_atomic_t stop = 0;

static const uint8_t  CANARY  = 0xEE;   // fills the memory regions: any other byte was written by a packet
static const uint32_t TX_SIZE = 65536;  // size of each local region (source of the FPGA's own Writes)
static const unsigned IDLE_MS = 2000;   // this long without packets after a test run: reset the QPs and print the command again
static const time_t   MAX_IDLE_S = 120; // the program stops by itself after this many seconds without packets
static const char    *TEST_CMD = "python3 requestor.py"; // command run on the requestor host, the QP values are appended
static const int      MAX_QPS = 64;     // QPs per vFPGA: QPN = vfid << PID_BITS | ctid

// Name of QP i: vFPGA id + two letters, V0_AA, V0_AB, ..., V0_AZ, V0_BA, ... (same names as QP_NAMES in requestor.py)
static std::string qp_name(int i) {
    return "V" + std::to_string(DEFAULT_VFPGA_ID) + "_" + char('A' + i / 26) + char('A' + i % 26);
}

// One Coyote thread = one QP, with its own memory region (remote Writes land here) and local region
struct TestQp {
    std::unique_ptr<coyote::cThread> thread;
    coyote::ibvQp *qp;
    uint8_t *mem;
    uint8_t *tx;
    std::vector<uint8_t> seen; // memory as it was when last printed
    bool error = false;        // the FPGA reported this QP in ERROR during the current run
};

// Number after "<label>" in /sys/kernel/coyote_sysfs_0/<file>, 0 if not found
static unsigned long sysfs(const std::string &file, const std::string &label, int base = 10) {
    std::ifstream f("/sys/kernel/coyote_sysfs_0/" + file);
    std::string line;
    while (std::getline(f, line))
        if (line.rfind(label, 0) == 0) return std::stoul(line.substr(label.size()), nullptr, base);
    return 0;
}

// CRC-32 (IEEE, the same as Python's zlib.crc32): requestor.py prints the expected value of each run
static uint32_t crc32(const uint8_t *p, size_t n) {
    uint32_t c = 0xFFFFFFFF;
    for (size_t i = 0; i < n; i++) {
        c ^= p[i];
        for (int k = 0; k < 8; k++) c = (c >> 1) ^ (0xEDB88320 & -(c & 1));
    }
    return ~c;
}

int main(int argc, char *argv[]) {
    std::string peer_ip;
    unsigned int mem_size;
    int n_qps;
    unsigned int recvs;

    boost::program_options::options_description options("MRC responder test");
    options.add_options()
        ("peer_ip,p", boost::program_options::value<std::string>(&peer_ip)->default_value(""), "IP of the host that runs the Python test")
        ("n_qps,n", boost::program_options::value<int>(&n_qps)->default_value(5), "QPs to set up (1..64), named V<vfid>_AA, _AB, ...")
        ("recvs,r", boost::program_options::value<unsigned int>(&recvs)->default_value(8), "Receive WQEs posted per QP at each reset: each WriteIMM consumes one")
        ("max_size,X", boost::program_options::value<unsigned int>(&mem_size)->default_value(MAX_TRANSFER_SIZE_DEFAULT), "Bytes of each memory region");
    boost::program_options::variables_map vm;
    boost::program_options::store(boost::program_options::parse_command_line(argc, argv, options), vm);
    boost::program_options::notify(vm);

    if (peer_ip.empty()) {
        std::cout << "Usage: ./test -p <IP of the test host> -X <memory region bytes> [-n <QPs, 1..64>]" << std::endl;
        return EXIT_FAILURE;
    }

    if (n_qps < 1 || n_qps > MAX_QPS) {
        std::cerr << "-n must be between 1 and " << MAX_QPS << std::endl;
        return EXIT_FAILURE;
    }
    const int N_QPS = n_qps;  // passed to requestor.py in the printed command (N_QPS=...)
    std::vector<TestQp> qps(N_QPS);
    for (int i = 0; i < N_QPS; i++) {
        TestQp &q = qps[i];
        q.thread = std::make_unique<coyote::cThread>(DEFAULT_VFPGA_ID, getpid());
        q.qp = q.thread->getQpair();

        // Memory region: where remote Writes land. remote = true makes it qp->local.vaddr / size
        q.mem = (uint8_t *) q.thread->getMem({coyote::CoyoteAllocType::HPF, mem_size, true});
        // Local region: where the FPGA's own Writes read from. remote = false leaves qp->local alone
        q.tx = (uint8_t *) q.thread->getMem({coyote::CoyoteAllocType::HPF, TX_SIZE, false});
        if (!q.mem || !q.tx) {
            std::cerr << "Cannot allocate huge pages" << std::endl;
            return EXIT_FAILURE;
        }
        memset(q.tx, 0, TX_SIZE);

        // The peer is the test host: replies of QP i go to its QPN 0x100 + i (A to 0x100, B to 0x101, ...) (BTH dest_qp of ACK/SACK/NACK)
        q.qp->remote.ip_addr = ntohl(inet_addr(peer_ip.c_str()));
        for (int k = 0; k < 32; k += 8) q.qp->remote.uintToGid(k, q.qp->remote.ip_addr);
        q.qp->remote.qpn   = 0x100 + i;
        q.qp->remote.psn   = 0;
        q.qp->remote.rkey  = 0;
        q.qp->remote.vaddr = nullptr;
    }
    // the FPGA drops a reply whose destination is not in its ARP table yet (mac_ip_encode): repeat the lookup until
    // an ARP packet comes back, at most 5 s, so that the first replies of the first run are not lost
    unsigned long arp_rx = sysfs("cyt_attr_nstats", "ARP RX pkgs: ");
    for (int k = 0; k < 50 && sysfs("cyt_attr_nstats", "ARP RX pkgs: ") == arp_rx; k++) {
        qps[0].thread->doArpLookup(qps[0].qp->remote.ip_addr); // the FPGA's ARP table is shared by all QPs
        usleep(100000);
    }
    if (sysfs("cyt_attr_nstats", "ARP RX pkgs: ") == arp_rx)
        printf("No ARP reply from %s: the FPGA may drop its first replies\n", peer_ip.c_str());

    // New connections with the same QPNs, PSNs, keys and memory: what the printed command expects
    auto reset_qps = [&]() {
        for (TestQp &q : qps) {
            memset(q.mem, CANARY, mem_size);
            q.thread->writeQpContext(coyote::DEF_PORT);              // QP context; memory region and local region = mem
            q.thread->setLocalMemRegion((uint64_t) q.tx, TX_SIZE);   // local region = tx, so the two are separate
        }
        for (TestQp &q : qps) {                                      // the setup takes the QP out of ERROR: wait until the
            for (int k = 0; k < 1000 && q.thread->isQpInError(); k++) // FPGA reports it (a few microseconds), at most 10 ms
                usleep(10);
            if (q.thread->isQpInError())
                printf("QP (QPN 0x%x) is still in ERROR after the reset\n", q.qp->local.qpn);
            q.error = false;
        }
        while (qps[0].thread->getCSR(0) >> 63) {}                    // drop WriteIMM completions of the previous run
        for (TestQp &q : qps) q.thread->postRecv(recvs);
    };
    std::vector<std::vector<uint32_t>> crcs; // crcs[run][qp]: memory CRC32 of each QP at the end of each run
    std::vector<std::string> errs;           // errs[run]: QPs that were in ERROR in that run ("" if none)
    auto print_cmd = [&]() {
        if (!crcs.empty()) {
            printf("Memory CRC32 of every run so far (same format as the expected ones printed by requestor.py):\n");
            for (size_t r = 0; r < crcs.size(); r++) {
                printf("  run %2zu:", r + 1);
                for (int i = 0; i < N_QPS; i++) printf("  %s CRC32 0x%08x", qp_name(i).c_str(), crcs[r][i]);
                printf("  QPs in ERROR:%s\n", errs[r].empty() ? " none" : errs[r].c_str());
            }
            printf("\n");
        }
        printf("Waiting for packets (Ctrl+C to stop). Run this on the requestor host:\n```bash\n%s VFPGA=%d N_QPS=%d RECVS=%u BURST=16", TEST_CMD, DEFAULT_VFPGA_ID, N_QPS, recvs);
        for (int i = 0; i < N_QPS; i++) {
            std::string name = qp_name(i);  // FIRST_PSN_V0_AA=..., FIRST_PSN_V0_AB=..., as requestor.py reads them
            const char *n = name.c_str();
            printf(" FPGA_QPN_%s=0x%x FIRST_PSN_%s=0x%x VADDR_BASE_%s=0x%lx R_KEY_%s=0x%x", n, qps[i].qp->local.qpn,
                   n, qps[i].qp->local.psn, n, (uint64_t) qps[i].mem, n, qps[i].qp->local.rkey);
        }
        printf(" > log_requestor.txt && cat log_requestor.txt\n```\n\n");
        fflush(stdout);
    };
    reset_qps();

    in_addr fpga_ip;
    fpga_ip.s_addr = htonl(qps[0].qp->local.ip_addr);
    unsigned long mac = sysfs("cyt_attr_mac", "MAC address: ", 16);
    unsigned long udp_port = sysfs("cyt_attr_udp_port", "UDP port: ");

    for (int i = 0; i < N_QPS; i++) {
        printf("QP %s: QPN 0x%x, memory region %u bytes at %p (key 0x%x), local region %u bytes at %p, replies to QPN 0x%x\n",
               qp_name(i).c_str(), qps[i].qp->local.qpn, mem_size, (void *) qps[i].mem, qps[i].qp->local.rkey, TX_SIZE,
               (void *) qps[i].tx, qps[i].qp->remote.qpn);
    }
    printf("Memory filled with 0x%02x, %u receive WQEs per QP, one reposted after every WriteIMM\n\n", CANARY, recvs);
    printf("Values for config.py (they do not change between runs):\n```python\n");
    printf("FPGA_IP    = \"%s\"\n", inet_ntoa(fpga_ip));
    printf("FPGA_MAC   = \"%02lx:%02lx:%02lx:%02lx:%02lx:%02lx\"\n",
           (mac >> 40) & 0xFF, (mac >> 32) & 0xFF, (mac >> 24) & 0xFF, (mac >> 16) & 0xFF, (mac >> 8) & 0xFF, mac & 0xFF);
    printf("DST_PORT   = %lu\n```\n\n", udp_port);
    print_cmd();

    for (TestQp &q : qps) q.seen.assign(q.mem, q.mem + mem_size);
    unsigned long rx   = sysfs("cyt_attr_nstats", "IBV RX pkgs: ");
    unsigned long sent = sysfs("cyt_attr_nstats", "IBV TX pkgs: ");
    unsigned long drop = sysfs("cyt_attr_nstats", "PSN drop cnt: ");

    bool busy = false;        // something arrived since the last print_cmd()
    auto last_packet = std::chrono::steady_clock::now(); // when the last thing arrived (wall clock, whatever the loop speed)
    unsigned int run = 0;     // test runs finished (one per QP reset)
    auto prev_poll = last_packet;                    // when the counters were read in the previous loop iteration
    auto run_t0 = last_packet, run_t1 = last_packet; // poll before the first and poll of the last counter change of the run
    unsigned long run_rx0 = rx, run_sent0 = sent;    // counters before the first change of the run
    bool counted = false;                            // the counters changed during this run

    std::signal(SIGINT, [](int) { stop = 1; });
    time_t last_event = time(nullptr);
    while (!stop) {
        if (time(nullptr) - last_event >= MAX_IDLE_S) {
            printf("\nNo activity for %ld s: stopping\n", (long) MAX_IDLE_S);
            break;
        }
        bool event = false;

        // WriteIMM completions (vFPGA register 0, shared by all QPs): bit 63 valid, bits 47:32 QPN, bits 31:0 ImmDt.
        // Each read pops one; the new receive WQE is posted on the QP the completion belongs to
        for (uint64_t c = qps[0].thread->getCSR(0); c >> 63; c = qps[0].thread->getCSR(0)) {
            uint32_t qpn = (c >> 32) & 0xFFFF;
            std::string name = "?";
            for (int i = 0; i < N_QPS; i++) {
                if (qps[i].qp->local.qpn != qpn) continue;
                qps[i].thread->postRecv(1);
                name = qp_name(i);
            }
            printf("WriteIMM completed: QP %s (QPN 0x%x), ImmDt 0x%08lx\n", name.c_str(), qpn, c & 0xFFFFFFFF);
            event = true;
        }

        // QP state (one bit per QP in the FPGA, set by the QP state events of the RoCE stack)
        for (int i = 0; i < N_QPS; i++) {
            if (qps[i].error || !qps[i].thread->isQpInError()) continue;
            qps[i].error = true;
            printf("QP %s (QPN 0x%x) entered ERROR: it drops every packet until the next reset\n", qp_name(i).c_str(),
                   qps[i].qp->local.qpn);
            event = true;
        }

        unsigned long new_rx   = sysfs("cyt_attr_nstats", "IBV RX pkgs: ");
        unsigned long new_sent = sysfs("cyt_attr_nstats", "IBV TX pkgs: ");
        unsigned long new_drop = sysfs("cyt_attr_nstats", "PSN drop cnt: ");
        auto poll = std::chrono::steady_clock::now();
        if (new_rx != rx || new_sent != sent || new_drop != drop) {
            if (!counted) {
                run_t0 = prev_poll;
                run_rx0 = rx;
                run_sent0 = sent;
                counted = true;
            }
            run_t1 = poll;
            double dt = std::chrono::duration<double>(poll - prev_poll).count();
            printf("Packets: +%lu received, +%lu sent, +%lu dropped by the PSN check (total %lu / %lu / %lu), %.0f received/s, %.0f sent/s\n",
                   new_rx - rx, new_sent - sent, new_drop - drop, new_rx, new_sent, new_drop, (new_rx - rx) / dt, (new_sent - sent) / dt);
            rx = new_rx;
            sent = new_sent;
            drop = new_drop;
            event = true;
        }
        prev_poll = poll;

        // Memory rows (16 bytes) that changed since the last print, per QP
        for (int i = 0; i < N_QPS; i++) {
            TestQp &q = qps[i];
            for (unsigned int row = 0; row < mem_size; row += 16) {
                unsigned int n = std::min(16u, mem_size - row);
                if (memcmp(q.mem + row, q.seen.data() + row, n) == 0) continue;
                printf("%s mem +0x%06x (vaddr 0x%lx):", qp_name(i).c_str(), row, (uint64_t) q.mem + row);
                for (unsigned int k = 0; k < n; k++) printf(" %02x", q.mem[row + k]);
                printf("\n");
                memcpy(q.seen.data() + row, q.mem + row, n);
                event = true;
            }
        }

        auto now = std::chrono::steady_clock::now();
        if (event) {
            busy = true;
            last_packet = now;
            last_event = time(nullptr);
        }
        if (busy && now - last_packet >= std::chrono::milliseconds(IDLE_MS)) { // the test run is over
            run++;
            printf("\n");
            crcs.emplace_back();
            errs.emplace_back();
            for (int i = 0; i < N_QPS; i++) {
                crcs.back().push_back(crc32(qps[i].mem, mem_size));
                printf("Run %u done: memory %s CRC32 0x%08x (%u bytes)%s\n", run, qp_name(i).c_str(), crcs.back()[i], mem_size,
                       qps[i].error ? ", QP in ERROR" : "");
                if (qps[i].error) errs.back() += " " + qp_name(i);
            }
            if (counted) {
                double dt = std::chrono::duration<double>(run_t1 - run_t0).count();
                printf("Run %u speed: %lu packets received, %lu sent in %.3f s = %.0f received/s, %.0f sent/s (at least: the counters are read once per loop)\n",
                       run, rx - run_rx0, sent - run_sent0, dt, (rx - run_rx0) / dt, (sent - run_sent0) / dt);
                counted = false;
            }
            reset_qps();
            for (TestQp &q : qps) std::fill(q.seen.begin(), q.seen.end(), CANARY);
            printf("\nNo packet for %u ms: QPs reset, memory refilled with 0x%02x\n\n", IDLE_MS, CANARY);
            print_cmd();
            busy = false;
        }

        fflush(stdout);
        usleep(10000);
    }
    return EXIT_SUCCESS;
}