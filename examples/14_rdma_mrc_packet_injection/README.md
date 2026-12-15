# Coyote Example 14: Injecting RDMA MRC Packets via software

This example tests the MRC transport protocol of Coyote from a second host connected to the FPGA:

- `responder.py` tests the responder of the FPGA: the host sends hand-made MRC Writes, PROBEs and malformed packets
  and checks every Transport ACK, NAK and Reliability SACK the FPGA sends back, the WriteIMM completions and every byte
  written into the host memory of the FPGA.
- `requestor.py` tests the requestor of the FPGA: the FPGA sends RDMA WRITEs to the host, which answers with ACKs,
  NAKs, SACKs, NACKs or nothing, and checks every packet the FPGA sends, its completions and its errors.

`mrc.py` has what both share. The C++ program (`sw/`) owns the QP on the FPGA host and does what the tests ask on a TCP
control channel (see the top of `sw/src/server/main.cpp`).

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

The QP has two memory regions: the memory (`-X`) is the remote region (MR, key + bounds) the host's Writes target, and a separate
64 KiB TX buffer is the local region (LMR, set with `cThread::setLocalMemRegion`) the FPGA's own WRITEs read from.

On the test host set `FPGA_IP`, `OUTPUT_NET_DEV` and `CTRL` at the top of `mrc.py` (or pass `--fpga-ip`, `--dev` and
`--ctrl <FPGA host>:5555`) and run, as root (the socket is bound to the interface):

```bash
python3 responder.py                 # every scenario
python3 requestor.py -s nack,sack    # some of them; -h lists them all
```

Each scenario starts from a new connection: the C++ program writes the QP context again (every state of the FPGA QP is
reset and the memory region registered again, with random PSNs) and fills its memory with `0xEE`. So the `[ERROR]`
scenarios, which leave the QP in ERROR, run with the others. The `[DIAG]` ones run only when named. Every check prints
`OK` or `FAIL`, every scenario `PASS` or `FAIL`, and the run ends with a summary (exit code 1 if anything failed).
`--seed` repeats a run with the same random PSNs and payloads.

### What responder.py checks

The replies come from a model of the responder (`rx_ibh_fsm.hpp`, network commit `5efdc18`), so every field is checked:
BTH opcode, destination QP, PSN and rtx; AETH syndrome and MSN; all SETH and CC_STATE fields of the SACKs; the IP TOS of the
replies (DSCP 46, Not-ECT). Every scenario ends with a PROBE: its SACK shows the final state of the responder, nothing if the
QP is in ERROR. Then the WriteIMM completions must be the expected ones in order, and the memory must hold exactly the bytes
of the accepted Writes (this covers the `tlast` of the writes to the host, `axis_mux_host_sink.sv`). Every packet is sent on
its own and its replies are checked before the next one; `-b` sends each scenario back to back.

| scenarios | what they check |
|-----------|-----------------|
| `random`, `wrap`, `msg`, `msg_ooo`, `inorder`, `ooo`, `dup`, `imm`, `window` | ACK and SACK of in order, out of order, duplicate and multi-packet Writes, across the PSN wrap, MSN, WriteIMM completions |
| `msg_ar`, `trigger`, `prevar`, `ecn`, `rtx_ts`, `probe` | what triggers a SACK (AR, `sack_trigger_cnt`, ECN, rtx, PROBE) and the fields it reflects |
| `tail`, `len_ok`, `mr` | legal lengths, every last-word size, the edges of the memory region, the memory written |
| `oow`, `badqp`, `opclass` | packets dropped silently: out of window, unknown QP, opcodes that are not MRC requests |
| `[ERROR]` `wimm`, `len_*`, `opcode`, `mr_len` | NAK invalid request (0x61) |
| `[ERROR]` `mr_key`, `mr_below`, `mr_cross` | NAK remote access error (0x62), nothing written |
| `[ERROR]` `norecv`, `norecv1` | NAK remote operational error (0x63) with the PSN of the first WriteIMM without receive WQE |

### What requestor.py checks

Every Write the FPGA sends: opcode, PSN, `a = 1`, rtx, IP TOS (ECT(0)), pad, RETH (va, rkey, DMA length) and the payload
against the source buffer; then the RDMA WRITE/READ completions of the C++ program and how many of them are in error
(`cThread::checkCompletedErr()`), and, after an error, that the QP is in ERROR (no PROBE answered, a new WRITE not sent but
completed in error at once). When a QP goes to ERROR, the failing work request and every outstanding one complete in error
("flushed"): they are counted by `checkCompleted()` too, so the host is never left waiting. The test answers at once, since the Local ACK Timeout of the FPGA is 1 ms.
That every packet carries METH + RETH is checked only by the `format` scenario, the others print it as info.

| scenarios | what they check |
|-----------|-----------------|
| `write`, `sizes`, `unaligned`, `format`, `pipeline`, `wrap` | segmentation, PSNs, headers and payload, cumulative ACK, completions |
| `sack`, `ack_stale` | a SACK moves `unack_psn` but does not complete, a stale ACK completes nothing |
| `ghost`, `ghost_inflight` | NAKs, ACKs, NACKs and SACKs of PSNs not outstanding, PSN sequence error, reserved and RNR NAKs are ignored |
| `nack`, `nack_reasons`, `nack_unknown`, `timeout_recover` | retransmission (rtx = 1, a = 1) on NACK and on Local ACK Timeout |
| `[ERROR]` `nak`, `nack_unexp`, `nack_limit`, `timeout` | Class B errors: NAK of an outstanding PSN, NACK unexpected event, 8th NACK, 13th timeout; the WRITE completes in error |
| `[ERROR]` `flush` | 3 WRITEs, the 2nd NAKed: the 1st completes, the 2nd and the outstanding 3rd complete in error |
| `[ERROR]` `read`, `lmr` | Local Operation Error - WQE (RDMA READ), Local Memory Protection Error (source in the memory, across the end of the TX buffer, after it); the work request completes in error |
