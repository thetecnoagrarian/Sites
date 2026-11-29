#!/usr/bin/env bash
set -euo pipefail
umask 077

fail() { printf 'Census experiment: %s\n' "$*" >&2; exit 1; }

[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_EVENT_NAME:-}" == workflow_dispatch &&
   "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${RUNNER_OS:-}" == Linux &&
   "${RUNNER_ARCH:-}" == X64 && "$(uname -m)" == x86_64 ]] ||
    fail 'requires a GitHub-hosted native Linux AMD64 runner'
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
[[ "${TARGET_REVISION:-}" =~ ^[0-9a-f]{40}$ && "$TARGET_REVISION" == "${GITHUB_SHA:-}" &&
   "$(git -C "$here/.." rev-parse HEAD 2>/dev/null)" == "$TARGET_REVISION" ]] || fail 'experiment revision mismatch'
[[ -n "${RUNNER_TEMP:-}" && -d "$RUNNER_TEMP" ]] || fail 'runner temporary directory unavailable'
[[ -n "${EPOCHREALTIME:-}" ]] || fail 'sampler timestamps require Bash 5'
command -v cc >/dev/null && sudo -n true || fail 'compiler or noninteractive sudo unavailable'
source "$here/fixtures/native-recovery-sampler.sh"
docker_root=$(env -u DOCKER_CONTEXT -u DOCKER_HOST docker --host unix:///var/run/docker.sock \
    info --format '{{.DockerRootDir}}' 2>/dev/null) || fail 'local Docker filesystem unavailable'
[[ "$docker_root" == /* && "$docker_root" != *$'\n'* ]] || fail 'invalid Docker root'

scratch=$(mktemp -d "$RUNNER_TEMP/sites-census.XXXXXXXX" 2>/dev/null) || fail 'scratch allocation failed'
sampler=

stop_sampler() {
    [[ -n "$sampler" ]] || return 0
    # Bash job control gives the sampler and its helpers an owned process group.
    local signal attempt
    : 2>/dev/null > "$scratch/stop-sampler" || :
    for signal in graceful TERM KILL; do
        if [[ "$signal" != graceful ]]; then
            sudo -n kill "-$signal" -- "-$sampler" 2>/dev/null || :
        fi
        for ((attempt = 0; attempt < 20; attempt++)); do
            if ! sudo -n kill -0 -- "-$sampler" 2>/dev/null; then
                sudo -n true || return 1
                wait "$sampler" 2>/dev/null || :
                sampler=
                return 0
            fi
            sleep 0.1
        done
    done
    return 1
}

finish() {
    local status=$? cleanup=passed
    trap - EXIT
    if [[ -n "$sampler" ]]; then
        if stop_sampler; then
            printf 'sampler-stop=confirmed (cleanup)\n'
        else
            printf 'sampler-stop=failed\n'
            cleanup=failed
        fi
    fi
    if [[ "$cleanup" == passed ]] && ! sudo -n rm -rf -- "$scratch" 2>/dev/null; then
        cleanup=failed
    fi
    printf 'cleanup=%s\n' "$cleanup"
    [[ "$cleanup" == passed ]] || status=1
    exit "$status"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

run_census() {
    local condition=$1 status=0 report_status=0 started=$EPOCHREALTIME ended
    shift
    sudo -n timeout -k 3s 60s env TMPDIR="$scratch" \
        python3 "$here/fixtures/native-recovery-host.py" census-self-test --experiment-report "$@" \
        2>/dev/null > "$scratch/$condition.json" || status=$?
    ended=$EPOCHREALTIME
    printf 'condition=%s exit=%s process-elapsed-ms=%s\n' "$condition" "$status" \
        "$(( (${ended/./} - ${started/./}) / 1000 ))"
    case "$status" in
        0|1|2) ;;
        3) printf 'condition=%s result=report-delivery-failed\n' "$condition"; return 1 ;;
        *) printf 'condition=%s result=census-process-error\n' "$condition"; return 1 ;;
    esac
    python3 "$here/fixtures/native-recovery-host.py" census-experiment-result \
        "$scratch/$condition.json" "$status" "$condition" 2>/dev/null || report_status=$?
    case "$report_status" in
        0) return 0 ;;
        1) printf 'condition=%s result=procfs-setup-failed\n' "$condition" ;;
        3) printf 'condition=%s result=inconclusive-no-sampler-overlap\n' "$condition" ;;
        *) printf 'condition=%s result=report-unavailable-or-invalid\n' "$condition" ;;
    esac
    return 1
}

printf 'revision=%s\n' "$TARGET_REVISION"
[[ -z "$(jobs -pr)" ]] || fail 'quiet condition has a test-owned background job'
printf 'condition=quiet sampler=absent\n'
status=0
run_census quiet || status=1

: 2>/dev/null > "$scratch/sampler-timing" || fail 'sampler timing setup failed'
set -m
monitor_usage "$docker_root" "$scratch" "$scratch/stop-sampler" "$scratch/sampler-timing" \
    > "$scratch/usage" 2>/dev/null &
sampler=$!
set +m
for ((attempt = 0; attempt < 50; attempt++)); do
    kill -0 "$sampler" 2>/dev/null || break
    [[ -s "$scratch/sampler-timing" ]] && break
    sleep 0.1
done
if ! sudo -n kill -0 -- "-$sampler" 2>/dev/null ||
        [[ -e "$scratch/usage-incomplete" || ! -s "$scratch/sampler-timing" ]]; then
    printf 'condition=sampler-active result=skipped sampler-start=failed\n'
    exit 1
fi
printf 'condition=sampler-active sampler-start=confirmed\n'
run_census sampler-active --sampler-timing "$scratch/sampler-timing" || status=1
if ! kill -0 "$sampler" 2>/dev/null || [[ -e "$scratch/usage-incomplete" ]]; then
    printf 'sampler-active continuity=failed\n'
    status=1
fi
stop_sampler || fail 'sampler process group did not stop'
printf 'sampler-stop=confirmed\n'
exit "$status"
