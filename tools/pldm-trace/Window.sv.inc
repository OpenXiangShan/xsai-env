// Insert before SimTop sim in the Palladium tb_top.
// Runs on ungated root clock; gates sim_clock (DUT + Difftest) via trace_dut_en during pause-and-drain.
// Plusargs:
//   +snapshot-begin=N       first window clear cycle in DUT cycles (default 0)
//   +snapshot-length=N      capture DUT cycles per window (default 0 = disabled)
//   +snapshot-count=N       number of windows (default 1; 0 = unlimited)
//   +snapshot-stride=N      DUT cycles between window starts (default 0 = back-to-back)
//   +snapshot-export        stream frozen window over GFIFO
//   +snapshot-pause-drain   pause sim_clock (DUT + Difftest) when any bank nears full, drain, and resume
reg [63:0] trace_cycle, trace_sim_cycle, trace_begin, trace_length, trace_count_cfg, trace_stride;
reg [63:0] trace_win_begin, trace_win_done, trace_win_captured;
reg trace_export, trace_pause_drain, trace_win_armed, trace_dut_en_r;
assign trace_dut_en = trace_dut_en_r;
`ifdef CONFIG_DIFFTEST_CLOCKGATE
wire trace_core_en = clock_enable & trace_dut_en;
`else
wire trace_core_en = trace_dut_en;
`endif
localparam [2:0] WS_IDLE = 3'd0, WS_CAPTURE = 3'd1, WS_DRAIN_START = 3'd2,
                 WS_DRAIN_WAIT = 3'd3, WS_DRAIN_CLEAR = 3'd4,
                 WS_END_FREEZE = 3'd5, WS_END_WAIT = 3'd6;
reg [2:0] trace_win_state;
initial begin
  trace_begin = 0;
  trace_length = 0;
  trace_count_cfg = 1;
  trace_stride = 0;
  trace_dut_en_r = 1'b1;
  trace_export = $test$plusargs("snapshot-export");
  trace_pause_drain = $test$plusargs("snapshot-pause-drain");
  if ($test$plusargs("snapshot-begin="))
    $value$plusargs("snapshot-begin=%d", trace_begin);
  if ($test$plusargs("snapshot-length="))
    $value$plusargs("snapshot-length=%d", trace_length);
  if ($test$plusargs("snapshot-count="))
    $value$plusargs("snapshot-count=%d", trace_count_cfg);
  if ($test$plusargs("snapshot-stride="))
    $value$plusargs("snapshot-stride=%d", trace_stride);
end
wire [15:0] trace_bank, trace_part;
wire [31:0] trace_index, trace_count, trace_dropped;
wire [16:0] trace_parts, trace_banks;
wire [3:0] trace_pack;
wire [511:0] trace_data, snapshot_data;
wire [6:0] snapshot_bytes;
wire trace_valid, trace_read, trace_almost_full, snapshot_valid, snapshot_done, snapshot_busy;
wire trace_clear = (trace_win_state == WS_IDLE && trace_win_armed && trace_core_en && trace_cycle == trace_win_begin) ||
                   (trace_win_state == WS_DRAIN_CLEAR);
wire trace_capture = (trace_win_state == WS_CAPTURE);
wire snapshot_start = (trace_win_state == WS_DRAIN_START) ||
                      (trace_win_state == WS_END_FREEZE && trace_export);
`ifdef PLDM_TRACE_BINARY_DPI
import "DPI-C" function void pldm_snap_freeze(input longint unsigned cycle, input longint unsigned length, input int unsigned banks);
import "DPI-C" function void pldm_snap_word64(input bit [511:0] data);
import "DPI-C" function void pldm_snap_short(input byte unsigned nbytes, input bit [447:0] data);
import "DPI-C" function void pldm_snap_done(input longint unsigned cycle);
`ifdef PALLADIUM
initial $ixc_ctrl("gfifo", "pldm_snap_freeze");
initial $ixc_ctrl("gfifo", "pldm_snap_word64");
initial $ixc_ctrl("gfifo", "pldm_snap_short");
initial $ixc_ctrl("gfifo", "pldm_snap_done");
`endif
`endif
SnapshotStream snapshot(
  .clock(clock), .reset(reset), .start(snapshot_start),
  .busy(snapshot_busy), .done(snapshot_done),
  .trace_bank(trace_bank), .trace_part(trace_part), .trace_index(trace_index),
  .trace_read(trace_read), .trace_valid(trace_valid), .trace_data(trace_data),
  .trace_parts(trace_parts), .trace_pack(trace_pack), .trace_banks(trace_banks),
  .trace_count(trace_count), .trace_dropped(trace_dropped),
  .valid(snapshot_valid), .ready(1'b1), .data(snapshot_data), .bytes(snapshot_bytes)
);
always @(posedge clock) begin
  if (reset) begin
    trace_cycle <= 0;
    trace_sim_cycle <= 0;
    trace_win_begin <= trace_begin;
    trace_win_done <= 0;
    trace_win_captured <= 0;
    trace_win_armed <= (trace_length != 0);
    trace_dut_en_r <= 1'b1;
    trace_win_state <= WS_IDLE;
  end else begin
    trace_sim_cycle <= trace_sim_cycle + 1;
    if (trace_core_en)
      trace_cycle <= trace_cycle + 1;
    if (snapshot_valid) begin
`ifdef PLDM_TRACE_BINARY_DPI
      if (snapshot_bytes == 7'd64)
        pldm_snap_word64(snapshot_data);
      else
        pldm_snap_short({1'b0, snapshot_bytes}, snapshot_data[447:0]);
`else
      if (snapshot_bytes <= 7'd16)
        $display("SNAP_WORD %h %h", snapshot_bytes, snapshot_data[127:0]);
      else
        $display("SNAP_WORD %h %h", snapshot_bytes, snapshot_data);
`endif
    end
    case (trace_win_state)
      WS_IDLE: begin
        trace_dut_en_r <= 1'b1;
        if (trace_win_armed && trace_core_en && trace_cycle == trace_win_begin) begin
          trace_win_captured <= 0;
          trace_win_state <= WS_CAPTURE;
        end
      end
      WS_CAPTURE: begin
        if (trace_core_en) begin
          trace_win_captured <= trace_win_captured + 1;
          if (trace_win_captured + 1 == trace_length) begin
            trace_win_state <= WS_END_FREEZE;
          end else if (trace_pause_drain && trace_export && trace_almost_full) begin
            trace_dut_en_r <= 1'b0;
            trace_win_state <= WS_DRAIN_START;
          end
        end
      end
      WS_DRAIN_START: begin
        $display("SNAP_FREEZE %d %d %d", trace_sim_cycle, trace_length, trace_banks);
`ifdef PLDM_TRACE_BINARY_DPI
        pldm_snap_freeze(trace_sim_cycle, trace_length, {15'd0, trace_banks});
`endif
        trace_win_state <= WS_DRAIN_WAIT;
      end
      WS_DRAIN_WAIT: begin
        if (snapshot_done) begin
          $display("SNAP_DONE %d", trace_sim_cycle);
`ifdef PLDM_TRACE_BINARY_DPI
          pldm_snap_done(trace_sim_cycle);
`endif
          trace_win_state <= WS_DRAIN_CLEAR;
        end
      end
      WS_DRAIN_CLEAR: begin
        trace_dut_en_r <= 1'b1;
        trace_win_state <= WS_CAPTURE;
      end
      WS_END_FREEZE: begin
        $display("SNAP_FREEZE %d %d %d", trace_sim_cycle, trace_length, trace_banks);
`ifdef PLDM_TRACE_BINARY_DPI
        if (trace_export)
          pldm_snap_freeze(trace_sim_cycle, trace_length, {15'd0, trace_banks});
`endif
        if (trace_export) begin
          trace_win_state <= WS_END_WAIT;
        end else begin
          trace_win_done <= trace_win_done + 1;
          if (trace_count_cfg == 0 || trace_win_done + 1 < trace_count_cfg) begin
            trace_win_armed <= 1'b1;
            if (trace_stride != 0 && trace_win_begin + trace_stride > trace_cycle + 1)
              trace_win_begin <= trace_win_begin + trace_stride;
            else
              trace_win_begin <= trace_cycle + 1;
          end else begin
            trace_win_armed <= 1'b0;
          end
          trace_win_state <= WS_IDLE;
        end
      end
      WS_END_WAIT: begin
        if (snapshot_done) begin
          $display("SNAP_DONE %d", trace_sim_cycle);
`ifdef PLDM_TRACE_BINARY_DPI
          pldm_snap_done(trace_sim_cycle);
`endif
          trace_win_done <= trace_win_done + 1;
          if (trace_count_cfg == 0 || trace_win_done + 1 < trace_count_cfg) begin
            trace_win_armed <= 1'b1;
            if (trace_stride != 0 && trace_win_begin + trace_stride > trace_cycle + 1)
              trace_win_begin <= trace_win_begin + trace_stride;
            else
              trace_win_begin <= trace_cycle + 1;
          end else begin
            trace_win_armed <= 1'b0;
          end
          trace_win_state <= WS_IDLE;
        end
      end
      default: trace_win_state <= WS_IDLE;
    endcase
  end
end
