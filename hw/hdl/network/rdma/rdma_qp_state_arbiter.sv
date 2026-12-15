`timescale 1ns / 1ps

import lynxTypes::*;

/**
 * @brief   QP state events to the region controller (cnfg_slave) of the vFPGA that owns the QP
 *
 * Every region sees every event and only the one with the same vfid takes it; an event for a vfid without a vFPGA is
 * dropped. The input is always ready, so the RoCE stack never waits on this path: the outputs must always be ready too
 * (cnfg_slave takes one event per cycle).
 */
module rdma_qp_state_arbiter (
    metaIntf.s                          s_meta,
    metaIntf.m                          m_meta [N_REGIONS]
);

assign s_meta.ready = 1'b1;

for(genvar i = 0; i < N_REGIONS; i++) begin
    assign m_meta[i].valid = s_meta.valid && (s_meta.data.vfid == i);
    assign m_meta[i].data  = s_meta.data;
end

endmodule
