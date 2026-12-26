# Coyote Example 14: Injecting RDMA MRC Packets via software

This example tests the MRC transport protocol of Coyote from a second host connected to the FPGA:
- `requestor.py` tests the requestor of the FPGA: the FPGA sends RDMA WRITEs to the host, which answers with ACKs,
  NAKs, SACKs, NACKs or nothing, and checks every packet the FPGA sends, its completions and its errors.

## Build

Compile the hardware as usual:

```bash
cd hw/

mkdir build_hw && cd build_hw                
cmake ../ -DFDEV_NAME=<target_dev>     
make project && make bitgen
```

Note that `target_dev` can be `u55c`, `u250`, `u280`, `v80`, ...

Then compile the driver as usual:

```bash
make TARGET_PLATFORM=<versal|ultrascale_plus>
```

The FPGA RoCE UDP port is the driver parameter `udp_port` (default 4791, `util/program_hacc_local.sh` takes it as 6th argument).
It can also be changed at run time by writing to `/sys/kernel/coyote_sysfs_0/cyt_attr_udp_port`.

Compile the software:

```bash
cd sw/

mkdir build_server && cd build_server
cmake ../ -DINSTANCE=server && make
```

## Run

Start the software on the FPGA host. `-p` is the IP of the interface of the test host towards the FPGA:

```bash
./test -p 192.168.88.254 -X 1048576    # -c <port>: TCP port of the control channel (default 5555)
```
## Checks and ILA captures on HACC

Two helpers for the HACC setup (FPGA host + traffic host, home folder shared between the nodes):
- `hacc_helper.py`: interactive menu run on the FPGA host. It checks the board, driver, network and `./test`, runs `requestor.py`
  on the traffic host over ssh and compares its result and the memory CRC32 of every run with what `./test` printed, and
  measures with the ILAs whether packets overlap inside the FPGA.
- `ila_capture.tcl`: Vivado batch script that arms one ILA of the loaded bitstream with a trigger and saves the capture.
  `hacc_helper.py` calls it; it can also be run by hand.

### Setup (once)

On the FPGA host:

```bash
cp <coyote>/examples/14_rdma_mrc_packet_injection/{hacc_helper.py,ila_capture.tcl} ~
cp <build_hw>/bitstreams/cyt_top.ltx ~/cyt_top.ltx    # probe file of the bitstream on the card (menu entry p copies it)
```

It also needs `vivado` in `PATH` (for the ILAs and the JTAG serials) and ssh from the FPGA host to the traffic host without
a password (`hacc_helper.py` uses `ssh -o BatchMode=yes`). On the traffic host, `config.py` must have `MY_IP` (its `data1`
address), `FPGA_IP` and `DST_PORT`; menu entry 5 compares them with what `./test` printed.

Settings are environment variables, and can be changed from the menu (entry `s`):

| Variable   | Default                        | Meaning                                                           |
|------------|--------------------------------|-------------------------------------------------------------------|
| `PEER`     | (empty)                        | traffic host, e.g. `hacc-u55c-11`                                 |
| `SERIAL`   | (empty)                        | JTAG serial of the card under test (entry 3 lists them)           |
| `COYOTE`   | `~/Coyote`                     | Coyote checkout, the same path on both hosts                      |
| `LTX`      | `~/cyt_top.ltx`                | probe file of the loaded bitstream                                |
| `TCL`      | `~/ila_capture.tcl`            | ILA script                                                        |
| `TEST_OUT` | `~/test_out.txt`               | output of `./test`, which `hacc_helper.py` reads                   |
| `IFACE`    | `data1`                        | interface of the traffic host towards the FPGA                    |
| `SYSFS`    | `/sys/kernel/coyote_sysfs_0`   | Coyote sysfs folder (packet counters, configuration)              |

### Run

1. On the FPGA host, start `./test` with its output saved. `-X 1048576` is required: the expected memory of `requestor.py`
   is 1 MiB per QP:

   ```bash
   cd <coyote>/examples/14_rdma_mrc_packet_injection/sw/build_server
   ./test -p <data1 IP of the traffic host> -X 1048576 -n 1 | tee ~/test_out.txt
   ```

2. In a second terminal on the FPGA host:

   ```bash
   PEER=<traffic host> SERIAL=<card serial> python3 ~/hacc_helper.py
   ```

| Entry | What it does |
|-------|--------------|
| 1  | settings, files (`ila_capture.tcl`, `.ltx`, example folder), `vivado`, ssh to the traffic host |
| 2  | PCIe functions, Coyote driver, sysfs: streams and RDMA enabled |
| 3  | JTAG serials on this node; sets `SERIAL` if there is only one board |
| 4  | ILAs and probes of the loaded bitstream, and which capture modes they allow |
| 5  | network: IPs and port of `./test` against `config.py`, route and ARP entry on the traffic host, FPGA ARP counters |
| 6  | `./test` running, last requestor command printed, runs so far, waiting for packets or not |
| 7  | FPGA packet counters, twice 2 s apart |
| 8  | write path stuck? Arms the vFPGA ILA in `stall` mode for 45 s |
| 9  | `inflight` / `wr_inflight` of the roce_stack ILA now: both must be 0 when idle |
| 10 | full functional test: runs the last command `./test` printed on the traffic host (output in `log_requestor.txt` in the example folder there), checks PASS/FAIL and compares the memory CRC32 of every run with `./test` |
| 11 | ARP warm-up: one throw-away Write, so the FPGA learns the traffic host's MAC before a real run |
| 12 | concurrency: arms an ILA (modes below), sends one burst of `CAPTURE=n` Writes and reports how many packets were in the FPGA at once |
| h  | health: 2, 4, 9, 8 and the ARP counter |
| p  | programs the card with `hw/build_hw/bitstreams/cyt_top.bit` and the driver of `COYOTE`, copies the `.ltx` to `LTX` |
| s  | change the settings |

A first session is usually 1, 3, 4, 5, 6, then 11 and 10. If a run hangs or nothing comes back, use h.
In entry 10, only trim NACKs missing (reason 0x1 / 0x2) with as many `Udp InErrors` counts as missing NACKs is
reported as a pass: the kernel drops those NACKs because of their length (they carry the length before trimming).

Captures are written to the home folder of the FPGA host: `hc_now`, `hc_stall` and `hc_<mode>` (`.csv` and `.vcd`).

### ila_capture.tcl by hand

```bash
vivado -mode batch -nojournal -nolog -source ~/ila_capture.tcl -tclargs <mode> <ltx> <serial> <out>
```

It opens the JTAG target whose name contains `<serial>`, loads the probes from `<ltx>`, arms the ILA of `<mode>` with the
trigger in the middle of the window, prints `ARMED: start the traffic now` and waits up to 10 minutes. Then it writes
`<out>.csv` and `<out>.vcd` in the current folder. Exit code 1: no single target, no ILA with the probes of the mode, or a probe
pattern that matches zero or several probes. Exit code 2: no trigger.

| Mode       | ILA        | Trigger |
|------------|------------|---------|
| `list`     | all        | none: prints every probe (`PROBE <ila> <width> <name>`) and exits |
| `now`      | roce_stack | immediately: a snapshot of the counters |
| `arrival`  | roce_stack | `inflight >= 1` and `wr_inflight >= 1`: a packet arrives while an earlier one is still written |
| `roce`     | roce_stack | `inflight >= 2`: two packets between arrival and the PSN check (`rx_rsp_check`) |
| `roce_wr`  | roce_stack | `wr_inflight >= 2`: two writes between write command and last payload beat |
| `sanity`   | vFPGA      | write command accepted (`rq_wr` valid and `sq_wr` ready) |
| `capture`  | vFPGA      | as `sanity`, and a payload beat accepted (`axis_rrsp_recv` valid, `axis_host_send[1]` ready) |
| `stall`    | vFPGA      | write command waiting and not accepted (`rq_wr` valid, `sq_wr` not ready) |

The roce_stack ILA is `ila_mrc_inflight` in `hw/hdl/network/rdma/roce_stack.sv` (counters `inflight`, `wr_inflight`,
`ooo_arrival`), created by `scripts/ip_inst/network_infrastructure.tcl`. The vFPGA ILA is found by a probe matching
`*rq_wr*valid`; `sanity`, `capture` and `stall` also need probes matching `*sq_wr*ready`, `*axis_rrsp_recv*tvalid` and
`*axis_host_send?1?*tready`. Menu entry 4 (or mode `list`) shows whether the loaded bitstream has them.
