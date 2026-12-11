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

// FPGA side of the MRC Python test: sets up two QPs (A and B), prints the command for the requestor host,
// then prints every packet counter change, WriteIMM completion and memory change.

#include <iostream>
#include <fstream>
#include <memory>
#include <string>
#include <vector>
#include <cstring>
#include <csignal>
#include <ctime>
#include <unistd.h>
#include <arpa/inet.h>

#include <boost/program_options.hpp>

#include <coyote/cThread.hpp>
#include <constants.hpp>

static volatile std::sig_atomic_t stop = 0;

static const uint8_t  CANARY  = 0xEE;   // fills the memory regions: any other byte was written by a packet
static const uint32_t TX_SIZE = 65536;  // size of each local region (source of the FPGA's own Writes)
static const uint16_t RECVS   = 32;     // receive WQEs per QP: each WriteIMM consumes one
static const unsigned IDLE_MS = 2000;   // this long without packets after a test run: reset the QPs and print the command again
static const time_t   MAX_IDLE_S = 120; // the program stops by itself after this many seconds without packets
static const char    *TEST_CMD = "python3 requestor.py"; // command run on the requestor host, the QP values are appended
static const int      N_QPS = 2;        // QP A and QP B on this vFPGA: QPN = vfid << PID_BITS | ctid
static const char     QP_NAME[N_QPS] = {'A', 'B'};

// One Coyote thread = one QP, with its own memory region (remote Writes land here) and local region
struct TestQp {
    std::unique_ptr<coyote::cThread> thread;
    coyote::ibvQp *qp;
    uint8_t *mem;
    uint8_t *tx;
    std::vector<uint8_t> seen; // memory as it was when last printed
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

    boost::program_options::options_description options("MRC responder test");
    options.add_options()
        ("peer_ip,p", boost::program_options::value<std::string>(&peer_ip)->default_value(""), "IP of the host that runs the Python test")
        ("max_size,X", boost::program_options::value<unsigned int>(&mem_size)->default_value(MAX_TRANSFER_SIZE_DEFAULT), "Bytes of each memory region");
    boost::program_options::variables_map vm;
    boost::program_options::store(boost::program_options::parse_command_line(argc, argv, options), vm);
    boost::program_options::notify(vm);

    if (peer_ip.empty()) {
        std::cout << "Usage: ./test -p <IP of the test host> -X <memory region bytes>" << std::endl;
        return EXIT_FAILURE;
    }

    TestQp qps[N_QPS];
    for (int i = 0; i < N_QPS; i++) {
        TestQp &q = qps[i];
        q.thread = std::make_unique<coyote::cThread>(DEFAULT_VFPGA_ID, getpid());
        q.qp = q.thread->getQpair();

        // if (i > 0) {
        //     q.qp->local.rkey ^= 0x5A5A5A5A * i;
        //     q.qp->local.psn = (q.qp->local.psn + 0x400000 * i) & 0xFFFFFF;
        // }

        // Memory region: where remote Writes land. remote = true makes it qp->local.vaddr / size
        q.mem = (uint8_t *) q.thread->getMem({coyote::CoyoteAllocType::HPF, mem_size, true});
        // Local region: where the FPGA's own Writes read from. remote = false leaves qp->local alone
        q.tx = (uint8_t *) q.thread->getMem({coyote::CoyoteAllocType::HPF, TX_SIZE, false});
        if (!q.mem || !q.tx) {
            std::cerr << "Cannot allocate huge pages" << std::endl;
            return EXIT_FAILURE;
        }
        memset(q.tx, 0, TX_SIZE);

        // The peer is the test host: replies of QP A go to its QPN 0x100, of QP B to 0x101 (BTH dest_qp of ACK/SACK/NACK)
        q.qp->remote.ip_addr = ntohl(inet_addr(peer_ip.c_str()));
        for (int k = 0; k < 32; k += 8) q.qp->remote.uintToGid(k, q.qp->remote.ip_addr);
        q.qp->remote.qpn   = 0x100 + i;
        q.qp->remote.psn   = 0;
        q.qp->remote.rkey  = 0;
        q.qp->remote.vaddr = nullptr;
    }
    // R_Keys are random: if two QPs drew the same one, a Write with the R_Key of one QP would be accepted by the other
    // (the isolation steps of requestor.py expect a NAK). Change the later QP's key until it is unique; it is
    // registered by reset_qps below and printed in the command, so the requestor uses the new value
    for (int i = 1; i < N_QPS; i++) {
        for (int j = 0; j < i; j++) {
            if (qps[i].qp->local.rkey != qps[j].qp->local.rkey) continue;
            printf("QP %c drew the same R_Key as QP %c (0x%x): using 0x%x instead\n", QP_NAME[i], QP_NAME[j],
                   qps[i].qp->local.rkey, qps[i].qp->local.rkey + 1);
            qps[i].qp->local.rkey++;
            j = -1; // check the new key against every earlier QP again
        }
    }
    qps[0].thread->doArpLookup(qps[0].qp->remote.ip_addr); // the FPGA's ARP table is shared by all QPs

    // New connections with the same QPNs, PSNs, keys and memory: what the printed command expects
    auto reset_qps = [&]() {
        for (TestQp &q : qps) {
            memset(q.mem, CANARY, mem_size);
            q.thread->writeQpContext(coyote::DEF_PORT);              // QP context; memory region and local region = mem
            q.thread->setLocalMemRegion((uint64_t) q.tx, TX_SIZE);   // local region = tx, so the two are separate
        }
        while (qps[0].thread->getCSR(0) >> 63) {}                    // drop WriteIMM completions of the previous run
        for (TestQp &q : qps) q.thread->postRecv(RECVS);
    };
    std::vector<std::vector<uint32_t>> run_crcs; // memory CRC32 of QP A and QP B for each finished run, run i at index i-1
    auto print_cmd = [&]() {
        printf("Runs done so far:%s\n", run_crcs.empty() ? " none" : "");
        for (size_t r = 0; r < run_crcs.size(); r++) {
            printf("  run %2zu:", r + 1);
            for (int i = 0; i < N_QPS; i++) printf("  %c CRC32 0x%08x", QP_NAME[i], run_crcs[r][i]);
            printf("\n");
        }
        printf("Waiting for packets (Ctrl+C to stop). Run this on the requestor host:\n```bash\n%s", TEST_CMD);
        for (int i = 0; i < N_QPS; i++) {
            const char *sfx = (i == 0) ? "" : "_B";
            printf(" FPGA_QPN%s=0x%x FIRST_PSN%s=0x%x VADDR_BASE%s=0x%lx R_KEY%s=0x%x", sfx, qps[i].qp->local.qpn,
                   sfx, qps[i].qp->local.psn, sfx, (uint64_t) qps[i].mem, sfx, qps[i].qp->local.rkey);
        }
        printf("\n```\n\n");
        fflush(stdout);
    };
    reset_qps();

    in_addr fpga_ip;
    fpga_ip.s_addr = htonl(qps[0].qp->local.ip_addr);
    unsigned long mac = sysfs("cyt_attr_mac", "MAC address: ", 16);
    unsigned long udp_port = sysfs("cyt_attr_udp_port", "UDP port: ");

    for (int i = 0; i < N_QPS; i++) {
        printf("QP %c: QPN 0x%x, memory region %u bytes at %p (key 0x%x), local region %u bytes at %p, replies to QPN 0x%x\n",
               QP_NAME[i], qps[i].qp->local.qpn, mem_size, (void *) qps[i].mem, qps[i].qp->local.rkey, TX_SIZE,
               (void *) qps[i].tx, qps[i].qp->remote.qpn);
    }
    printf("Memory filled with 0x%02x, %u receive WQEs per QP, one reposted after every WriteIMM\n\n", CANARY, RECVS);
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
    unsigned int idle_ms = 0; // time since the last thing arrived
    unsigned int run = 0;     // test runs finished (one per QP reset)

    std::signal(SIGINT, [](int) { stop = 1; });
    time_t last_event = time(nullptr);
    while (!stop) {
        if (time(nullptr) - last_event >= MAX_IDLE_S) {
            printf("\nNo activity for %ld s: stopping\n", (long) MAX_IDLE_S);
            break;
        }
        bool event = false;

        // WriteIMM completions (vFPGA register 0, shared by both QPs): bit 63 valid, bits 47:32 QPN, bits 31:0 ImmDt.
        // Each read pops one; the new receive WQE is posted on the QP the completion belongs to
        for (uint64_t c = qps[0].thread->getCSR(0); c >> 63; c = qps[0].thread->getCSR(0)) {
            uint32_t qpn = (c >> 32) & 0xFFFF;
            char name = '?';
            for (int i = 0; i < N_QPS; i++) {
                if (qps[i].qp->local.qpn != qpn) continue;
                qps[i].thread->postRecv(1);
                name = QP_NAME[i];
            }
            printf("WriteIMM completed: QP %c (QPN 0x%x), ImmDt 0x%08lx\n", name, qpn, c & 0xFFFFFFFF);
            event = true;
        }

        unsigned long new_rx   = sysfs("cyt_attr_nstats", "IBV RX pkgs: ");
        unsigned long new_sent = sysfs("cyt_attr_nstats", "IBV TX pkgs: ");
        unsigned long new_drop = sysfs("cyt_attr_nstats", "PSN drop cnt: ");
        if (new_rx != rx || new_sent != sent || new_drop != drop) {
            printf("Packets: +%lu received, +%lu sent, +%lu dropped by the PSN check (total %lu / %lu / %lu)\n",
                   new_rx - rx, new_sent - sent, new_drop - drop, new_rx, new_sent, new_drop);
            rx = new_rx;
            sent = new_sent;
            drop = new_drop;
            event = true;
        }

        // Memory rows (16 bytes) that changed since the last print, per QP
        for (int i = 0; i < N_QPS; i++) {
            TestQp &q = qps[i];
            for (unsigned int row = 0; row < mem_size; row += 16) {
                unsigned int n = std::min(16u, mem_size - row);
                if (memcmp(q.mem + row, q.seen.data() + row, n) == 0) continue;
                printf("%c mem +0x%06x (vaddr 0x%lx):", QP_NAME[i], row, (uint64_t) q.mem + row);
                for (unsigned int k = 0; k < n; k++) printf(" %02x", q.mem[row + k]);
                printf("\n");
                memcpy(q.seen.data() + row, q.mem + row, n);
                event = true;
            }
        }

        if (event) {
            busy = true;
            idle_ms = 0;
            last_event = time(nullptr);
        } else {
            idle_ms += 10;
        }
        if (busy && idle_ms >= IDLE_MS) { // the test run is over
            run++;
            run_crcs.emplace_back();
            for (int i = 0; i < N_QPS; i++) {
                run_crcs.back().push_back(crc32(qps[i].mem, mem_size));
                printf("%sRun %u done: memory %c CRC32 0x%08x (%u bytes)\n", i == 0 ? "\n" : "", run, QP_NAME[i],
                       run_crcs.back()[i], mem_size);
            }
            reset_qps();
            for (TestQp &q : qps) std::fill(q.seen.begin(), q.seen.end(), CANARY);
            printf("\nNo packet for %u ms: QPs reset, memory refilled with 0x%02x\n", IDLE_MS, CANARY);
            print_cmd();
            busy = false;
        }

        fflush(stdout);
        usleep(10000);
    }
    return EXIT_SUCCESS;
}
