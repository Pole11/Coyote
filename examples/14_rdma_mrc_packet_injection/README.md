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