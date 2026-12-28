// Connect to a frozen PLDM1 recorder. The consumer may stall arbitrarily.
// Hold capture and clear low from start through done. No path to DUT ready.
// Pipelined 1-word/cycle streaming up to 512 bits/cycle (64 bytes/cycle) when ready is high.
// Supports 8-byte compact records (trace_parts == 0, pack up to 8) and 16B+ records (pack up to 4).
module SnapshotStream (
  input logic clock, reset, start,
  output logic busy, done,
  output logic [15:0] trace_bank, trace_part,
  output logic [31:0] trace_index,
  output logic trace_read,
  input logic trace_valid,
  input logic [16:0] trace_parts, trace_banks,
  input logic [3:0] trace_pack,
  input logic [511:0] trace_data,
  input logic [31:0] trace_count, trace_dropped,
  output logic valid,
  input logic ready,
  output logic [511:0] data,
  output logic [6:0] bytes
);
  typedef enum logic [1:0] {IDLE, MAGIC, HEADER, STREAM} state_t;
  state_t state;
  logic issue_active;
  logic skid_valid;
  logic [511:0] skid_data;
  logic [6:0] resp_bytes, skid_bytes;

  // Invariant: skid_valid and trace_valid are never both 1 because trace_read
  // is only asserted when skid_valid will be 0 on the following cycle.
  wire stream_out_valid = skid_valid || trace_valid;
  wire [511:0] stream_out_data = skid_valid ? skid_data : trace_data;
  wire [6:0] stream_out_bytes = skid_valid ? skid_bytes : resp_bytes;
  wire can_issue = (state == STREAM) && issue_active &&
                   (!skid_valid || ready) && !(trace_valid && !ready);

  wire [31:0] remaining = trace_count - trace_index;
  wire [3:0] take_entries = (remaining >= {28'd0, trace_pack}) ? trace_pack : remaining[3:0];
  wire [6:0] req_bytes = (trace_parts == 17'd0) ? {take_entries, 3'b0} :
                         (trace_pack == 4'd1)   ? 7'd16 :
                         (trace_parts == 17'd2) ? {take_entries[1:0], 5'b0} :
                                                  {take_entries[2:0], 4'b0};
  wire last_req = (trace_parts != 17'd0 && trace_pack == 4'd1)
                  ? (({1'b0, trace_part} + 17'd1 >= trace_parts) && (trace_index + 32'd1 >= trace_count))
                  : (trace_index + {28'd0, trace_pack} >= trace_count);

  assign busy = state != IDLE;
  assign trace_read = can_issue;
  assign valid = (state == MAGIC) || (state == HEADER) ||
                 ((state == STREAM) && stream_out_valid);
  wire [511:0] masked_stream_data =
    (stream_out_bytes == 7'd8)  ? {448'd0, stream_out_data[63:0]}  :
    (stream_out_bytes == 7'd16) ? {384'd0, stream_out_data[127:0]} :
    (stream_out_bytes == 7'd24) ? {320'd0, stream_out_data[191:0]} :
    (stream_out_bytes == 7'd32) ? {256'd0, stream_out_data[255:0]} :
    (stream_out_bytes == 7'd40) ? {192'd0, stream_out_data[319:0]} :
    (stream_out_bytes == 7'd48) ? {128'd0, stream_out_data[383:0]} :
    (stream_out_bytes == 7'd56) ? {64'd0,  stream_out_data[447:0]} :
                                  stream_out_data;
  assign data = (state == MAGIC)  ? {384'd0, 128'h314d444c50} :
                (state == HEADER) ? {384'd0, 32'b0, trace_dropped, trace_count, 16'b0, trace_bank} :
                                    masked_stream_data;
  assign bytes = (state == MAGIC)  ? 7'd8 :
                 (state == HEADER) ? 7'd12 : stream_out_bytes;

  always_ff @(posedge clock) begin
    done <= 1'b0;
    if (reset) begin
      state <= IDLE;
      trace_bank <= 16'd0;
      trace_index <= 32'd0;
      trace_part <= 16'd0;
      issue_active <= 1'b0;
      skid_valid <= 1'b0;
      skid_data <= 512'd0;
      resp_bytes <= 7'd16;
      skid_bytes <= 7'd16;
    end else case (state)
      IDLE: if (start) begin
        trace_bank <= 16'd0;
        trace_index <= 32'd0;
        trace_part <= 16'd0;
        issue_active <= 1'b0;
        skid_valid <= 1'b0;
        state <= MAGIC;
      end
      MAGIC: if (ready) begin
        if (trace_banks == 17'd0) begin
          done <= 1'b1;
          state <= IDLE;
        end else begin
          state <= HEADER;
        end
      end
      HEADER: if (ready) begin
        if (trace_count == 32'd0) begin
          if ({1'b0, trace_bank} + 17'd1 < trace_banks) begin
            trace_bank <= trace_bank + 16'd1;
          end else begin
            done <= 1'b1;
            state <= IDLE;
          end
        end else begin
          trace_index <= 32'd0;
          trace_part <= 16'd0;
          issue_active <= 1'b1;
          skid_valid <= 1'b0;
          state <= STREAM;
        end
      end
      STREAM: begin
        if (skid_valid) begin
          if (ready) skid_valid <= 1'b0;
        end else if (trace_valid && !ready) begin
          skid_valid <= 1'b1;
          skid_data <= trace_data;
          skid_bytes <= resp_bytes;
        end

        if (can_issue) begin
          resp_bytes <= req_bytes;
          if (last_req) begin
            issue_active <= 1'b0;
          end else if (trace_parts != 17'd0 && trace_pack == 4'd1) begin
            if ({1'b0, trace_part} + 17'd1 < trace_parts) begin
              trace_part <= trace_part + 16'd1;
            end else begin
              trace_part <= 16'd0;
              trace_index <= trace_index + 32'd1;
            end
          end else begin
            trace_part <= 16'd0;
            trace_index <= trace_index + {28'd0, trace_pack};
          end
        end

        if (!issue_active && stream_out_valid && ready) begin
          if ({1'b0, trace_bank} + 17'd1 < trace_banks) begin
            trace_bank <= trace_bank + 16'd1;
            state <= HEADER;
          end else begin
            done <= 1'b1;
            state <= IDLE;
          end
        end
      end
      default: state <= IDLE;
    endcase
  end
endmodule
