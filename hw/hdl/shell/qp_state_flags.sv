`timescale 1ns / 1ps

import lynxTypes::*;

/**
 * @brief   Which QPs of one vFPGA are in ERROR, from the QP state events of the RoCE stack
 *
 * One bit per pid: an event sets it to its error field (1 entered ERROR, 0 set up again). Setting a bit needs no
 * read-modify-write, so an event is taken every cycle and the input is always ready. rd_error is the bit of rd_pid one
 * cycle after rd_pid, the same timing as a BRAM read port.
 */
module qp_state_flags (
    input  logic                        aclk,
    input  logic                        aresetn,

    metaIntf.s                          s_qp_state,

    input  logic [PID_BITS-1:0]         rd_pid,
    output logic                        rd_error
);

logic [2**PID_BITS-1:0] qp_err;

assign s_qp_state.ready = 1'b1;

always_ff @(posedge aclk) begin
    if (aresetn == 1'b0)
        qp_err <= 0;
    else if (s_qp_state.valid)
        qp_err[s_qp_state.data.pid] <= s_qp_state.data.error;
    rd_error <= qp_err[rd_pid];
end

endmodule
