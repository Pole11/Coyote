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

// FPGA side of the MRC Python test: sets up one QP, prints the values config.py needs,
// then prints every packet counter change, WriteIMM completion and memory change.

#include <iostream>
#include <fstream>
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

static const uint8_t  CANARY  = 0xEE;   // fills the memory region: any other byte was written by a packet
static const uint32_t TX_SIZE = 65536;  // size of the local region (source of the FPGA's own Writes)
static const uint16_t RECVS   = 32;     // receive WQEs: each WriteIMM consumes one
static const unsigned IDLE_MS = 2000;   // this long without packets after a test run: reset the QP and print the command again
static const char    *TEST_CMD = "python3 requestor.py"; // command run on the requestor host, the QP values are appended
static const time_t   MAX_IDLE_S = 120; // the program stops by itself after this many seconds without activity

// Number after "<label>" in /sys/kernel/coyote_sysfs_0/<file>, 0 if not found
static unsigned long sysfs(const std::string &file, const std::string &label, int base = 10) {
    std::ifstream f("/sys/kernel/coyote_sysfs_0/" + file);
    std::string line;
    while (std::getline(f, line))
        if (line.rfind(label, 0) == 0) return std::stoul(line.substr(label.size()), nullptr, base);
    return 0;
}

// CRC32 (zlib / Python zlib.crc32) of the memory region, to compare with the requestor's expected memory
static uint32_t crc32(const uint8_t *data, size_t size) {
    uint32_t crc = 0xFFFFFFFF;
    for (size_t i = 0; i < size; i++) {
        crc ^= data[i];
        for (int k = 0; k < 8; k++) crc = (crc >> 1) ^ (0xEDB88320 & -(crc & 1));
    }
    return ~crc;
}

int main(int argc, char *argv[]) {
    std::string peer_ip;
    unsigned int mem_size;

    boost::program_options::options_description options("MRC responder test");
    options.add_options()
        ("peer_ip,p", boost::program_options::value<std::string>(&peer_ip)->default_value(""), "IP of the host that runs the Python test")
        ("max_size,X", boost::program_options::value<unsigned int>(&mem_size)->default_value(MAX_TRANSFER_SIZE_DEFAULT), "Bytes of the memory region");
    boost::program_options::variables_map vm;
    boost::program_options::store(boost::program_options::parse_command_line(argc, argv, options), vm);
    boost::program_options::notify(vm);

    if (peer_ip.empty()) {
        std::cout << "Usage: ./test -p <IP of the test host> -X <memory region bytes>" << std::endl;
        return EXIT_FAILURE;
    }

    coyote::cThread coyote_thread(DEFAULT_VFPGA_ID, getpid());
    coyote::ibvQp *qp = coyote_thread.getQpair();

    // Memory region: where remote Writes land. remote = true makes it qp->local.vaddr / size
    uint8_t *mem = (uint8_t *) coyote_thread.getMem({coyote::CoyoteAllocType::HPF, mem_size, true});
    // Local region: where the FPGA's own Writes read from. remote = false leaves qp->local alone
    uint8_t *tx = (uint8_t *) coyote_thread.getMem({coyote::CoyoteAllocType::HPF, TX_SIZE, false});
    if (!mem || !tx) {
        std::cerr << "Cannot allocate huge pages" << std::endl;
        return EXIT_FAILURE;
    }
    memset(tx, 0, TX_SIZE);

    // The peer is the test host: ACK/SACK/NACK go to its IP and to QPN 0x100
    qp->remote.ip_addr = ntohl(inet_addr(peer_ip.c_str()));
    for (int i = 0; i < 32; i += 8) qp->remote.uintToGid(i, qp->remote.ip_addr);
    qp->remote.qpn   = 0x100;
    qp->remote.psn   = 0;
    qp->remote.rkey  = 0;
    qp->remote.vaddr = nullptr;
    coyote_thread.doArpLookup(qp->remote.ip_addr);

    // New connection with the same QPN, PSNs, key and memory: what the printed command expects
    auto reset_qp = [&]() {
        memset(mem, CANARY, mem_size);
        coyote_thread.writeQpContext(coyote::DEF_PORT);          // QP context; memory region and local region = mem
        coyote_thread.setLocalMemRegion((uint64_t) tx, TX_SIZE); // local region = tx, so the two are separate
        while (coyote_thread.getCSR(0) >> 63) {}                 // drop WriteIMM completions of the previous run
        coyote_thread.postRecv(RECVS);
    };
    std::vector<uint32_t> run_crcs; // memory CRC32 of each finished run, run i at index i-1
    auto print_cmd = [&]() {
        printf("Runs done so far:%s\n", run_crcs.empty() ? " none" : "");
        for (size_t r = 0; r < run_crcs.size(); r++) printf("  run %2zu: CRC32 0x%08x\n", r + 1, run_crcs[r]);
        printf("Waiting for packets (Ctrl+C to stop). Run this on the requestor host:\n");
        printf("%s FPGA_QPN=0x%x FIRST_PSN=0x%x VADDR_BASE=0x%lx R_KEY=0x%x\n\n",
               TEST_CMD, qp->local.qpn, qp->local.psn, (uint64_t) mem, qp->local.rkey);
        fflush(stdout);
    };
    reset_qp();

    in_addr fpga_ip;
    fpga_ip.s_addr = htonl(qp->local.ip_addr);
    unsigned long mac = sysfs("cyt_attr_mac", "MAC address: ", 16);
    unsigned long udp_port = sysfs("cyt_attr_udp_port", "UDP port: ");

    printf("Memory region: %u bytes at %p, key 0x%x, filled with 0x%02x\n", mem_size, (void *) mem, qp->local.rkey, CANARY);
    printf("Local region:  %u bytes at %p\n", TX_SIZE, (void *) tx);
    printf("Receive WQEs:  %u posted, one reposted after every WriteIMM\n\n", RECVS);
    printf("Values for config.py:\n");
    printf("FPGA_IP    = \"%s\"\n", inet_ntoa(fpga_ip));
    printf("FPGA_MAC   = \"%02lx:%02lx:%02lx:%02lx:%02lx:%02lx\"\n",
           (mac >> 40) & 0xFF, (mac >> 32) & 0xFF, (mac >> 24) & 0xFF, (mac >> 16) & 0xFF, (mac >> 8) & 0xFF, mac & 0xFF);
    printf("FPGA_QPN   = 0x%x\n", qp->local.qpn);
    printf("FIRST_PSN  = 0x%x\n", qp->local.psn);
    printf("VADDR_BASE = 0x%lx\n", (uint64_t) mem);
    printf("R_KEY      = 0x%x\n", qp->local.rkey);
    printf("DST_PORT   = %lu\n\n", udp_port);
    print_cmd();

    std::vector<uint8_t> seen(mem, mem + mem_size); // memory as it was when last printed
    unsigned long rx   = sysfs("cyt_attr_nstats", "IBV RX pkgs: ");
    unsigned long sent = sysfs("cyt_attr_nstats", "IBV TX pkgs: ");
    unsigned long drop = sysfs("cyt_attr_nstats", "PSN drop cnt: ");

    unsigned int run = 0;     // QP runs seen, numbered as by requestor.py
    bool busy = false;        // something arrived since the last print_cmd()
    unsigned int idle_ms = 0; // time since the last thing arrived

    std::signal(SIGINT, [](int) { stop = 1; });
    time_t last_activity = time(nullptr);
    while (!stop) {
        if (time(nullptr) - last_activity >= MAX_IDLE_S) {
            printf("\nNo activity for %ld s: stopping\n", (long) MAX_IDLE_S);
            break;
        }
        bool event = false;
        
        // WriteIMM completions (vFPGA register 0): bit 63 valid, bits 47:32 QPN, bits 31:0 ImmDt. Each read pops one
        for (uint64_t c = coyote_thread.getCSR(0); c >> 63; c = coyote_thread.getCSR(0)) {
            printf("WriteIMM completed: QPN 0x%lx, ImmDt 0x%08lx\n", (c >> 32) & 0xFFFF, c & 0xFFFFFFFF);
            coyote_thread.postRecv(1);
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

        // Memory rows (16 bytes) that changed since the last print
        for (unsigned int row = 0; row < mem_size; row += 16) {
            unsigned int n = std::min(16u, mem_size - row);
            if (memcmp(mem + row, seen.data() + row, n) == 0) continue;
            printf("mem +0x%06x (vaddr 0x%lx):", row, (uint64_t) mem + row);
            for (unsigned int k = 0; k < n; k++) printf(" %02x", mem[row + k]);
            printf("\n");
            memcpy(seen.data() + row, mem + row, n);
            event = true;
        }

        if (event) {
            busy = true;
            idle_ms = 0;
            last_activity = time(nullptr);
        } else {
            idle_ms += 10;
        }
        if (busy && idle_ms >= IDLE_MS) { // the test run is over
            run++;
            run_crcs.push_back(crc32(mem, mem_size));
            printf("\nRun %u done: memory CRC32 0x%08x (%u bytes)\n", run, run_crcs.back(), mem_size);
            reset_qp();
            std::fill(seen.begin(), seen.end(), CANARY);
            printf("\nNo packet for %u ms: QP reset, memory refilled with 0x%02x\n", IDLE_MS, CANARY);
            print_cmd();
            busy = false;
        }

        fflush(stdout);
        usleep(10000);
    }
    
    return EXIT_SUCCESS;
}