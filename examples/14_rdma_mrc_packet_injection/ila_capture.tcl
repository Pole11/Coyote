set mode   [lindex $argv 0]
set ltx    [lindex $argv 1]
set serial [lindex $argv 2]
set out    [lindex $argv 3]

open_hw_manager
connect_hw_server -url localhost:3121
set target [get_hw_targets *$serial*]
if {[llength $target] != 1} { puts "TARGETS: [get_hw_targets]"; exit 1 }
open_hw_target $target
set dev [lindex [get_hw_devices xcu*] 0]
current_hw_device $dev
set_property PROBES.FILE      $ltx $dev
set_property FULL_PROBES.FILE $ltx $dev
refresh_hw_device -update_hw_probes true $dev

if {$mode eq "list"} {
    foreach i [get_hw_ilas -of_objects $dev] {
        foreach p [get_hw_probes -of_objects $i] { puts "PROBE $i [get_property WIDTH $p] $p" }
    }
    exit 0
}

proc find_ila {dev pat} {
    foreach i [get_hw_ilas -of_objects $dev] {
        if {[llength [get_hw_probes -of_objects $i -filter "NAME =~ \"$pat\""]]} { return $i }
    }
    puts "NO ILA HAS A PROBE $pat"; exit 1
}

if {$mode in {roce roce_wr arrival now}} {
    set ila [find_ila $dev *inflight*]
} else {
    set ila [find_ila $dev *rq_wr*valid]
}
puts "USING $ila"

proc probe {ila pat} {
    set p [get_hw_probes -of_objects $ila -filter "NAME =~ \"$pat\""]
    if {[llength $p] != 1} { puts "PATTERN $pat MATCHES: $p"; exit 1 }
    return $p
}

reset_hw_ila $ila
set_property CONTROL.TRIGGER_CONDITION AND $ila
set_property CONTROL.TRIGGER_POSITION [expr {[get_property CONTROL.DATA_DEPTH $ila] / 2}] $ila
if {$mode eq "roce"} {
    set_property TRIGGER_COMPARE_VALUE gteq8'u2 [probe $ila */inflight]
} elseif {$mode eq "roce_wr"} {
    set_property TRIGGER_COMPARE_VALUE gteq8'u2 [probe $ila */wr_inflight]
} elseif {$mode eq "arrival"} {
    set_property TRIGGER_COMPARE_VALUE gteq8'u1 [probe $ila */inflight]
    set_property TRIGGER_COMPARE_VALUE gteq8'u1 [probe $ila */wr_inflight]
} elseif {$mode in {sanity capture}} {
    set_property TRIGGER_COMPARE_VALUE eq1'b1 [probe $ila *rq_wr*valid]
    set_property TRIGGER_COMPARE_VALUE eq1'b1 [probe $ila *sq_wr*ready]
} elseif {$mode eq "stall"} {
    set_property TRIGGER_COMPARE_VALUE eq1'b1 [probe $ila *rq_wr*valid]
    set_property TRIGGER_COMPARE_VALUE eq1'b0 [probe $ila *sq_wr*ready]
}
if {$mode eq "capture"} {
    set_property TRIGGER_COMPARE_VALUE eq1'b1 [probe $ila *axis_rrsp_recv*tvalid]
    set_property TRIGGER_COMPARE_VALUE eq1'b1 [probe $ila *axis_host_send?1?*tready]
}

if {$mode eq "now"} {
    run_hw_ila -trigger_now $ila
} else {
    run_hw_ila $ila
}
puts "ARMED: start the traffic now"
if {[catch {wait_on_hw_ila -timeout 10 $ila}]} { puts "NO TRIGGER WITHIN 10 MIN"; exit 2 }
catch {puts "CORE STATUS: [get_property STATUS.CORE_STATUS $ila]"}

set data [upload_hw_ila_data $ila]
write_hw_ila_data -force -csv_file $out.csv $data
write_hw_ila_data -force -vcd_file $out.vcd $data
puts "WROTE $out.csv $out.vcd"
