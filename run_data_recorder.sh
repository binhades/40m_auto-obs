#!/bin/bash
# ==================================================================
# FAST Core Array - Data Recorder
# Version: v0.1.10
# Updates: NO-DATA watchdog deadline is launch+45s when the worker starts
#          AFTER T0 (engine launched mid-task): the old absolute T0+45s was
#          already in the past then, killing all receivers seconds after
#          launch (2026-09-15 4U_0614+091: engine RUN at 08:21 for a 07:10
#          slot; false "multicast link down"). On-time starts keep T0+45s.
#          (v0.1.9: PSR files cut to ~2GB: subints_per_file 8192 -> 128
#          (Stokes) / 256 (2-Pols); instrument constants moved script-local;
#          driver passes ONLY --spec_acc/--psr_acc — DEPLOYS TOGETHER WITH
#          DRIVER v0.2.4+.)
# ==================================================================

# --- TERMINATION TRAP ---
cleanup() {
    echo "[WORKER] Catching signal... cleaning up children."
    kill $(jobs -p) 2>/dev/null
}
# SIGHUP: fired when the parent SSH session drops. Without it the receivers
# orphan and keep holding the multicast sockets (CA03 incident 2026-08-24..28).
trap cleanup SIGHUP SIGINT SIGTERM EXIT

BASE_ROOT="${DATA0:-/disk}" # data0: /dish
DATA_ROOT="${DATA3:-/disk}" # data3: /data7
LOG_ROOT="${HOME}/log"
MY_HOSTNAME=$(hostname)
SRC_ROOT="${HOME}/scripts"

cd "${SRC_ROOT}" || { echo "Error: Could not cd to ${SRC_ROOT}"; exit 1; }
mkdir -p "$LOG_ROOT"

if [[ "$MY_HOSTNAME" == "a01" ]]; then LOCAL_RECV_IP="192.168.70.111"
elif [[ "$MY_HOSTNAME" == "a02" ]]; then LOCAL_RECV_IP="192.168.70.121"
else LOCAL_RECV_IP="127.0.0.1"; fi

# --- ARGUMENTS ---
spec_en=false; psr_en=false; bb_en=false
psr_mode="2-Pols"
spec_mode="F"

while getopts s:t:d:a:B:p:o:R:D:r:M:-: flag; do
    case "${flag}" in
        s) source_name=${OPTARG};;
        t) timestamp=${OPTARG};;
        d) duration=${OPTARG};;
        a) antennas=${OPTARG};;
        B) backends=${OPTARG};;
        p) proj_id=${OPTARG};;
        o) observer=${OPTARG};;
        R) ra=${OPTARG};;
        D) dec=${OPTARG};;
        r) receiver=${OPTARG};;
        M) obs_mode=${OPTARG};;
        -) 
            case "${OPTARG}" in
                spec_acc) spec_acc="${!OPTIND}"; OPTIND=$(( $OPTIND + 1 ));;
                psr_acc) psr_acc="${!OPTIND}"; OPTIND=$(( $OPTIND + 1 ));;
                psr_mode) psr_mode="${!OPTIND}"; OPTIND=$(( $OPTIND + 1 ));;
                spec_mode) spec_mode="${!OPTIND}"; OPTIND=$(( $OPTIND + 1 ));;
            esac;;
    esac
done

duration=${duration%s}
if [[ "$backends" == *"Spec"* ]]; then spec_en=true; fi
if [[ "$backends" == *"PSR"* ]]; then psr_en=true; fi
if [[ "$backends" == *"Baseband"* ]]; then bb_en=true; fi

# --- 3. LOG SETUP ---
setup_log() {
    local ant=$1
    local type=$2
    local active_file="${LOG_ROOT}/active_${type}_${ant}.log"
    local history_file="${LOG_ROOT}/$(date +%Y%m%d-%H%M%S)_${source_name}_${type}_${ant}.log"
    
    rm -f "$active_file"
    echo "--- STARTING ${type^^} BACKEND FOR ${ant} ---" > "$active_file"
    echo "Source: $source_name | Mode: $obs_mode" >> "$active_file"
    ln -f "$active_file" "$history_file"
}

# --- MAPPING & TIME ---
case "$obs_mode" in
    "Tracking")   mode_short="TRK" ;;
    "Drift-Scan") mode_short="DFT" ;;
    "Cross-Scan") mode_short="CRS" ;;
    "OTF")        mode_short="OTF" ;;
    "Position")   mode_short="POS" ;;
    "Test")       mode_short="TST" ;;
    *)            mode_short="UNK" ;;
esac

timestamp_utc=$(date -d "$timestamp CST" -u +%Y%m%dT%H%M%SZ)
day_dir=$(date -d "$timestamp" +%Y%m%d)


if [ "$bb_en" = true ]; then
    save_dir="${BASE_ROOT}/baseband_40m/${proj_id}/${source_name}/${day_dir}"
else
    save_dir="${DATA_ROOT}/corearray_40m/${proj_id}/${source_name}/${day_dir}"
fi
mkdir -p "$save_dir"

echo "[WORKER $MY_HOSTNAME] $source_name ($duration s) | Mode: $mode_short | UTC: $timestamp_utc"

declare -A MC_MAP
MC_MAP["CA01"]="239.3.70.1:239.3.70.2:239.3.70.3:239.3.70.4"
MC_MAP["CA02"]="239.3.71.1:239.3.71.2:239.3.71.3:239.3.71.4"
MC_MAP["CA03"]="239.3.72.1:239.3.72.2:239.3.72.3:239.3.72.4"
MC_MAP["CA04"]="239.3.73.1:239.3.73.2:239.3.73.3:239.3.73.4"

# --- EXECUTION FUNCTIONS ---

# Kill a stale receiver and WAIT for it to release its sockets.
# Without the wait the new receiver can hit "bind(): Address already in use"
# (seen on a02 2026-08-28 11:44 when a 4-day-old orphaned bbrec was killed).
kill_stale() {
    local pattern=$1
    pkill -f "$pattern" 2>/dev/null || return 0
    for i in $(seq 1 30); do
        pgrep -f "$pattern" > /dev/null 2>&1 || return 0
        sleep 0.1
    done
    echo "[WORKER] Escalating to SIGKILL for stale: $pattern"
    pkill -9 -f "$pattern" 2>/dev/null
    for i in $(seq 1 30); do
        pgrep -f "$pattern" > /dev/null 2>&1 || return 0
        sleep 0.1
    done
    echo "[WORKER] WARNING: stale process survived SIGKILL: $pattern"
}

run_mbspec() {
    local ant=$1
    local core=$2
    local gpu=0  # <--- FORCED SINGLE GPU (Shared)

    # Instrument constants live here, NOT in the driver: the driver passes
    # only the science knob (nacc) via --spec_acc.
    local ntaps=4
    local log2nchan=20
    local nchan_full=$(( 1 << log2nchan ))
    local nchan_sub=65536
    local nb_offs_n=848035
    local bandwidth_hz=500000000

    if [ -z "$spec_acc" ]; then
        echo "[ERROR] mbspec failed: --spec_acc missing!" >> "${LOG_ROOT}/active_spec_${ant}.log"
        return 1
    fi
    local nacc=$spec_acc

    # nbatch is a write-batching knob, not a science parameter: keyed off
    # nacc (today only nacc 48 = 0.1s and 480 = 1.0s exist).
    local nbatch=80
    case $nacc in
        48)  nbatch=48 ;;
        480) nbatch=80 ;;
    esac

    local nchan_wb=0; local nchan_nb=0; local nb_offs=0
    if [[ "$spec_mode" == *"F"* ]]; then
        nchan_wb=$nchan_full
    else
        if [[ "$spec_mode" == *"W"* ]]; then nchan_wb=$nchan_sub; fi
        if [[ "$spec_mode" == *"N"* ]]; then nchan_nb=$nchan_sub; nb_offs=$nb_offs_n; fi
    fi

    local seconds=$(( duration + 1 ))
    local rec_rows=$(( (seconds * bandwidth_hz) / nacc / nchan_full ))
    
    local basename="${save_dir}/${source_name}_${mode_short}_${ant}_S_${timestamp_utc}"
    local active_log="${LOG_ROOT}/active_spec_${ant}.log"
    
    IFS=':' read px py sx sy <<< "${MC_MAP[$ant]}"
    
    # --- TARGETED PRE-FLIGHT CLEANUP ---
    # Only kill mbspec processes related to THIS antenna
    kill_stale "mbspec .*_${ant}_"
    
    echo "[WORKER] Launching mbspec for $ant (CPU: $core, GPU: $gpu)..." >> "$active_log"
    
    ./mbspec $ntaps $log2nchan $nacc $nbatch $gpu \
        $nchan_wb $nchan_nb $nb_offs $rec_rows "$basename" \
        "${LOCAL_RECV_IP}@$((core+0))" "${sx}:12345" \
        "${LOCAL_RECV_IP}@$((core+1))" "${sy}:12345" \
        >> "$active_log" 2>&1 &

    pids+=($!)
    ant_type_pid["${ant}:spec"]=$!
}

run_specrecv() {
    local ant=$1; local core=$2
    # Instrument constants live here, NOT in the driver: the driver passes
    # only the science knob (acc) via --psr_acc.
    local bandwidth=500000000
    local num_fft=4096
    local nsblk=1024
    local chan_range="0-4095"
    local interleave=1
    local wait_pps=1
    local update_mjd=1
    local fcenter_mhz=1250
    local fbw_mhz=500
    # specrecv2 (Stokes, NPOL=4) rows are exactly 2x specrecv (2-Pols,
    # NPOL=2) rows (FITS NAXIS1: 16,941,132 vs 8,486,988 B), so
    # subints_per_file differs per mode to keep both ~2.17 GB/file.
    # (8192 gave 129/66 GiB files and starved the NFS pool.)
    local subints_per_file=256
    if [ "$psr_mode" == "Stokes" ]; then subints_per_file=128; fi

    local nacc=$(( psr_acc + 1 ))
    local calc_duration=$(( duration + 1 ))
    local total_subints=$(( calc_duration * bandwidth / nacc / num_fft / nsblk ))

    local fname="${save_dir}/${source_name}_${mode_short}_${ant}_P_${timestamp_utc}"
    local active_log="${LOG_ROOT}/active_psr_${ant}.log"

    IFS=':' read px py sx sy <<< "${MC_MAP[$ant]}"

    # Cleanup only this antenna (matches specrecv AND specrecv2)
    kill_stale "specrecv2? .*_${ant}_"

    echo "[WORKER] Launching specrecv for $ant (CPU: $core)..." >> "$active_log"

    if [ "$psr_mode" == "Stokes" ]; then
        local fits_args="${observer},${source_name},${proj_id},${ra},${dec},FAST_${ant},${receiver},MB4k,LIN,${fcenter_mhz},${fbw_mhz}"
        ./specrecv2 "${LOCAL_RECV_IP}@${core}" "${px}:12345" \
            "${LOCAL_RECV_IP}@$((core+1))" "${py}:12345" \
            "$fname" $num_fft $psr_acc $interleave "$chan_range" $nsblk \
            $subints_per_file $total_subints $wait_pps $update_mjd "$fits_args" \
            >> "$active_log" 2>&1 &
    else
        local fits_args="${observer},${source_name},${proj_id},${ra},${dec},FAST_${ant},${receiver},LIN,${fcenter_mhz},${fbw_mhz}"
        ./specrecv "${LOCAL_RECV_IP}@${core}" "${px}:12345" \
            "$fname" $num_fft $psr_acc $interleave "$chan_range" $nsblk \
            $subints_per_file $total_subints $wait_pps $update_mjd "$fits_args" \
            >> "$active_log" 2>&1 &
    fi
    pids+=($!)
    ant_type_pid["${ant}:psr"]=$!
}

run_bbrec() {
    local ant=$1; local core=$2
    local total_size_gb=$(echo "2 * $duration" | bc -l)
    local gb_to_gib=0.93132348
    local total_size_gib=$(echo "$total_size_gb * $gb_to_gib" | bc -l)
    total_size_gib=$(printf "%.0f" "$total_size_gib")
    
    local basename="${save_dir}/${source_name}_${mode_short}_${ant}_B"
    local active_log="${LOG_ROOT}/active_bb_${ant}.log"
    
    IFS=':' read px py sx sy <<< "${MC_MAP[$ant]}"
    
    # Cleanup only this antenna
    kill_stale "bbrec .*_${ant}_"

    echo "[WORKER] Launching bbrec for $ant (CPU: $core)..." >> "$active_log"
    
    ./bbrec -t --direct-io --file-size 64G --total-size ${total_size_gib} \
        "$basename" \
        "${LOCAL_RECV_IP}@${core}" "${sx}:12345" \
        "${LOCAL_RECV_IP}@$((core+1))" "${sy}:12345" \
        >> "$active_log" 2>&1 &
    pids+=($!)
    ant_type_pid["${ant}:bb"]=$!
}

# --- MAIN LOOP ---
pids=()
declare -A ant_type_pid   # "ant:backend" -> receiver pid (used by watchdog)

# Log Setup
for ant in $antennas; do
    if [ "$spec_en" = true ]; then setup_log "$ant" "spec"; fi
    if [ "$psr_en" = true ]; then setup_log "$ant" "psr"; fi
    if [ "$bb_en" = true ]; then setup_log "$ant" "bb"; fi
done

# --- WATCHDOG ---
# The receivers are quota-driven: they exit only after receiving an expected
# byte/row count and have NO internal timeout. If the ROACH->worker link dies
# (e.g. 10GbE port down), they wait forever, this script never finishes, and
# the whole schedule on atlas stalls. Evidence: a CA03 bbrec orphaned on a02
# 2026-08-24..28 receiving 0 bytes for 4 days. Two guards:
#   NO-DATA:      still at zero bytes at T0+45s (or launch+45s when launched
#                 after T0) -> multicast link is dead, kill it
#   HARD TIMEOUT: still running at T0+duration+60s -> kill whatever is left
watchdog() {
    local t0_unix=$(date -d "$timestamp CST" +%s)
    local no_data_deadline=$(( t0_unix + 45 ))
    local hard_deadline=$(( t0_unix + duration + 60 ))
    # A late engine start (RUN pressed after T0) must not inherit a deadline
    # that is already in the past: measure from the actual receiver launch.
    if (( $(date +%s) > t0_unix )); then
        no_data_deadline=$(( $(date +%s) + 45 ))
    fi
    local now key pid ant type logf pattern

    while :; do
        now=$(date +%s)
        [ $now -ge $no_data_deadline ] && break
        [ $now -ge $hard_deadline ] && return
        sleep 2
    done

    for key in "${!ant_type_pid[@]}"; do
        pid=${ant_type_pid[$key]}
        kill -0 "$pid" 2>/dev/null || continue
        ant=${key%%:*}; type=${key##*:}
        logf="${LOG_ROOT}/active_${type}_${ant}.log"
        if ! grep -qE 'R: *[1-9]' "$logf" 2>/dev/null; then
            echo "[WORKER] WATCHDOG: no data from $ant/$type within 45s of launch (multicast link down?) - killing receiver." >> "$logf"
            case $type in
                spec) pattern="mbspec .*_${ant}_" ;;
                psr)  pattern="specrecv2? .*_${ant}_" ;;
                bb)   pattern="bbrec .*_${ant}_" ;;
            esac
            kill -9 "$pid" 2>/dev/null
            pkill -9 -f "$pattern" 2>/dev/null
        fi
    done

    while :; do
        now=$(date +%s)
        [ $now -ge $hard_deadline ] && break
        sleep 2
    done

    for key in "${!ant_type_pid[@]}"; do
        pid=${ant_type_pid[$key]}
        kill -0 "$pid" 2>/dev/null || continue
        ant=${key%%:*}; type=${key##*:}
        logf="${LOG_ROOT}/active_${type}_${ant}.log"
        echo "[WORKER] WATCHDOG: $ant/$type still running at T0+${duration}s+60 - killing." >> "$logf"
        case $type in
            spec) pattern="mbspec .*_${ant}_" ;;
            psr)  pattern="specrecv2? .*_${ant}_" ;;
            bb)   pattern="bbrec .*_${ant}_" ;;
        esac
        kill -9 "$pid" 2>/dev/null
        pkill -9 -f "$pattern" 2>/dev/null
    done
}

# Launch Loop
for ant in $antennas; do
    # --- STATIC PARITY MAPPING ---
    # CA01/CA03 (Odd)  -> Base CPU 160
    # CA02/CA04 (Even) -> Base CPU 168
    
    ant_num=${ant#CA}
    ant_val=$((10#$ant_num))
    
    if (( ant_val % 2 != 0 )); then
        base_cpu=160
    else
        base_cpu=168
    fi
    
    # Run Spec, PSR, BB with +0, +2, +4 offsets
    if [ "$spec_en" = true ]; then run_mbspec "$ant" "$((base_cpu + 0))"; fi
    if [ "$psr_en" = true ]; then run_specrecv "$ant" "$((base_cpu + 2))"; fi
    if [ "$bb_en" = true ]; then run_bbrec "$ant" "$((base_cpu + 4))"; fi
done

watchdog &
watchdog_pid=$!

for pid in "${pids[@]}"; do wait $pid || true; done
echo "[WORKER] Finished."
