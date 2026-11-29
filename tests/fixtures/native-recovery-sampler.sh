# Shared by the recovery rehearsal and the census-only experiment.
sample_usage() {
    local filesystem=$1 location=$2 used free inodes ifree
    read -r used free < <(sudo -n df -P -B1 "$location" | awk 'NR == 2 { print $3, $4 }') || return 1
    read -r inodes ifree < <(sudo -n df -Pi "$location" | awk 'NR == 2 { print $3, $4 }') || return 1
    printf '%s %s %s %s %s\n' "$filesystem" "$used" "$free" "$inodes" "$ifree"
}

monitor_usage() {
    local docker_root=$1 scratch=$2 stop_file=${3:-} timing_file=${4:-} started
    trap - EXIT INT TERM
    while sleep 1; do
        if [[ -n "$stop_file" && -e "$stop_file" ]]; then return 0; fi
        if [[ -n "$timing_file" ]]; then started=$EPOCHREALTIME; fi
        if ! sample_usage docker "$docker_root" || ! sample_usage artifacts "$scratch"; then
            touch "$scratch/usage-incomplete"
            return 1
        fi
        if [[ -n "$timing_file" ]]; then
            printf '%s %s\n' "$started" "$EPOCHREALTIME" >> "$timing_file" || return 1
        fi
    done
}
