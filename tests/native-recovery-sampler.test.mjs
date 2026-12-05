import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { lstatSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const harness = readFileSync(new URL('./native-amd64-recovery.sh', import.meta.url), 'utf8');

// Exercise the previous branch if it is reintroduced. Every identity and
// signal here is simulated. Under synchronous sampling, verify the mechanism
// that exposed these cases is absent.
function simulateGroupStop(scenario) {
  const probe = harness.match(/^sampler_group\(\) \{\n[\s\S]*?python3 -c '\n([\s\S]*?)\n' /m);
  if (!probe) {
    assert.doesNotMatch(harness, /\b(monitor_usage|sampler_group|killpg|with_sampler_paused)\b/);
    return null;
  }
  const mock = String.raw`
import builtins, io, json, os, signal, sys, time
from unittest.mock import patch

scenario, source = sys.argv[1:]
owner = "original"
ticks = 0
signals = []

def clock():
    global ticks
    ticks += 1
    return ticks / 2

def proc_stat(*_):
    fields = [b"0"] * 20
    fields[2], fields[19] = b"4242", b"123456"
    class ExitOnRead(io.BytesIO):
        def read(self, *args):
            global owner
            snapshot = super().read(*args)
            owner = "replacement"
            return snapshot
    return ExitOnRead(b"4242 (sampler) " + b" ".join(fields))

def kill_group(pid, sig):
    global owner
    assert pid == 4242
    if owner == "absent" or scenario == "escaped-worker":
        raise ProcessLookupError
    if sig:
        signals.append(owner)
        owner = "absent"

def kill_leader(pid, sig):
    assert pid == 4242 and sig == 0
    raise ProcessLookupError

with patch.object(sys, "argv", ["probe", "stop", "4242", "123456"]), \
     patch.object(builtins, "open", proc_stat), patch.object(os, "killpg", kill_group), \
     patch.object(os, "kill", kill_leader), patch.object(time, "monotonic", clock), \
     patch.object(time, "sleep", lambda _: None):
    try:
        exec(compile(source, "<sampler-probe>", "exec"), {})
    except SystemExit as result:
        print(json.dumps(dict(status=result.code, signals=signals)))
`;
  const result = spawnSync('python3', ['-c', mock, scenario, probe[1]], { encoding: 'utf8', timeout: 2_000 });
  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout);
}

test('sampler safety rejects signaling a reused group', () => {
  const result = simulateGroupStop('reused-group');
  if (result) assert.deepEqual(result.signals, []);
});

test('sampler safety rejects false success for an escaped worker', () => {
  const result = simulateGroupStop('escaped-worker');
  if (result) assert.notEqual(result.status, 0);
});

function shellFunction(name) {
  const match = harness.match(new RegExp('^' + name + '\\(\\) \\{\\n[\\s\\S]*?^\\}', 'm'));
  assert.ok(match, 'missing harness function ' + name);
  return match[0];
}

const functions = ['read_usage', 'record_usage', 'usage_snapshot', 'usage_report', 'deliver_usage_report', 'finish', 'census']
  .map(shellFunction).join('\n');

const fixture = String.raw`
scratch=$1
docker_root=$scratch
diagnostic_watchdog= observed_container=
host_check=synthetic-host-check
sampler_status=0 census_status=0 cleanup_status=0
docker_row='docker 100 900 10 90'
artifacts_row='artifacts 200 800 20 80'
read_usage() {
    printf '%s\n' "$docker_row"
    if [[ -n "$artifacts_row" ]]; then printf '%s\n' "$artifacts_row"; fi
    return "$sampler_status"
}
watchdog_notice() { shift; printf "$@\n" >&2; }
bounded_cleanup() { printf 'scoped cleanup\n'; return "$cleanup_status"; }
deliver_usage_report() { printf '%s\n' "$1"; }
volume_path() { printf /synthetic-volume; }
sudo() {
    [[ "$1" == -n && "$3" == "$host_check" ]] || return 97
    [[ ! -e "$scratch/usage-incomplete" ]] || return 98
    printf 'census %s\n' "$4"
    return "$census_status"
}
`;

function runCase(body, expectedStatus = 0, stubs = fixture, fileLimit, seed = {}) {
  const scratch = mkdtempSync(join(tmpdir(), 'recovery-milestone-'));
  try {
    for (const [name, contents] of Object.entries(seed)) writeFileSync(join(scratch, name), contents);
    const source = [functions, stubs, body].join('\n');
    const bash = ['bash', '-euc', source, 'bash', scratch];
    const limit = String.raw`
import os, resource, signal, sys
size = int(sys.argv[1])
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
os.execvp(sys.argv[2], sys.argv[2:])
`;
    const [command, ...args] = fileLimit === undefined ? bash : ['python3', '-c', limit, String(fileLimit), ...bash];
    const result = spawnSync(command, args, { encoding: 'utf8', timeout: 10_000 });
    assert.ifError(result.error);
    assert.equal(result.status, expectedStatus, result.stdout + result.stderr);
    const resultFiles = { usage: '', incomplete: false };
    for (const [file, key] of [['usage', 'usage'], ['usage-incomplete', 'incomplete']]) {
      try {
        const value = readFileSync(join(scratch, file), 'utf8');
        resultFiles[key] = key === 'incomplete' ? true : value;
      } catch (error) {
        if (error.code !== 'ENOENT') throw error;
      }
    }
    const mode = resultFiles.usage ? statSync(join(scratch, 'usage')).mode & 0o777 : null;
    const summaryPath = join(scratch, 'step-summary');
    const summaryStat = lstatSync(summaryPath, { throwIfNoEntry: false });
    const summary = summaryStat?.isFile() ? readFileSync(summaryPath) : null;
    const entries = readdirSync(scratch).sort();
    const original = entries.includes('original') ? readFileSync(join(scratch, 'original')) : null;
    return { stdout: result.stdout, stderr: result.stderr, entries, mode, summary, original,
      summaryMode: summaryStat ? summaryStat.mode & 0o777 : null, ...resultFiles };
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}

const firstPair = 'docker 100 900 10 90\nartifacts 200 800 20 80\n';

for (const [name, writtenTail] of [
  ['truncated final numeric field', 'docker 140 860 12 88\nartifacts 260 740 40 8'],
  ['partial second row', 'docker 140 860 12 88\n'],
]) {
  test(`atomic reporting preserves the previous pair after a real short write: ${name}`, () => {
    const result = runCase(String.raw`
      trap finish EXIT
      record_usage first
      docker_row='docker 140 860 12 88'
      artifacts_row='artifacts 260 740 40 8000'
      record_usage second
      census volume
    `, 1, fixture, Buffer.byteLength(firstPair + writtenTail));
    assert.equal(result.incomplete, true);
    assert.equal(result.usage, firstPair);
    assert.match(result.stdout, /Completed measurement pairs: 1/);
    assert.match(result.stdout, /ended early or a measurement failed/);
    assert.match(result.stdout, /minimum sampled free 800 bytes and 80 inodes/);
    assert.doesNotMatch(result.stdout, /census census/);
    assert.doesNotMatch(result.entries.join('\n'), /usage-pair\./);
  });
}

test('failed atomic rename leaves the previous snapshot intact and removes the private temporary file', () => {
  const result = runCase(String.raw`
    trap finish EXIT
    record_usage first
    timeout() {
      if [[ "$#" == 10 && "$9" == publish ]]; then
        shift 6
        command python3 -c '
import os, sys
from pathlib import Path
from unittest.mock import patch

source, *arguments = sys.argv[1:]
sys.argv = ["snapshot", *arguments]

def refuse(staged, destination):
    source = Path(staged)
    target = Path(destination)
    assert source.parent.parent == target.parent
    assert source.stat().st_mode & 0o777 == 0o600
    assert source.parent.stat().st_mode & 0o777 == 0o700
    assert source.read_bytes() == target.read_bytes() + b"docker 140 860 12 88\nartifacts 260 740 40 81\n"
    print("checked complete staged snapshot before rename")
    raise PermissionError("injected rename failure")

with patch.object(os, "replace", refuse):
    exec(compile(source, "<snapshot>", "exec"), {})
' "$@"
      else
        command timeout "$@"
      fi
    }
    docker_row='docker 140 860 12 88'
    artifacts_row='artifacts 260 740 40 81'
    record_usage second
  `, 1);
  assert.equal(result.usage, firstPair);
  assert.equal(result.incomplete, true);
  assert.match(result.stdout, /checked complete staged snapshot before rename/);
  assert.match(result.stdout, /Completed measurement pairs: 1/);
  assert.match(result.stderr, /publication failed at second/);
  assert.doesNotMatch(result.entries.join('\n'), /usage-pair\./);
});

test('temporary cleanup failure after publication preserves complete pairs and marks the sequence incomplete', () => {
  const result = runCase(String.raw`
    trap finish EXIT
    record_usage first
    rmdir() { return 19; }
    record_usage second
  `, 1);
  assert.equal(result.usage, firstPair + firstPair);
  assert.equal(result.incomplete, true);
  assert.match(result.stdout, /Completed measurement pairs: 2/);
  assert.match(result.stdout, /ended early or a measurement failed/);
  assert.match(result.stderr, /temporary cleanup failed at second/);
});

test('rejects malformed measurement pairs while preserving the previous snapshot', () => {
  for (const malformed of [
    'docker 100 900 10 90\\nartifacts 200 800 20 80', // Missing final newline.
    'docker -1 900 10 90\\nartifacts 200 800 20 80\\n',
    'docker 100 900e0 10 90\\nartifacts 200 800 20 80\\n',
    'docker 100 900 10 90\\nother 200 800 20 80\\n',
    'docker 100 900 10 90\\ndocker 200 800 20 80\\n',
    'docker 100 900 10 90 0\\nartifacts 200 800 20 80\\n',
    'docker 100 900 10 90\\n',
  ]) {
    const result = runCase('trap finish EXIT\nrecord_usage first\nread_usage() { printf \'%b\' \'' + malformed +
      '\'; }\nrecord_usage invalid\n', 1);
    assert.equal(result.usage, firstPair, malformed);
    assert.equal(result.incomplete, true);
    assert.match(result.stdout, /Completed measurement pairs: 1/);
    assert.match(result.stderr, /publication failed at invalid/);
    assert.doesNotMatch(result.entries.join('\n'), /usage-pair\./);
  }
});

test('reports reject a preexisting snapshot whose last field has no framing newline', () => {
  const result = runCase(String.raw`
    trap finish EXIT
    printf 'docker 140 860 12 88\nartifacts 260 740 40 8' > "$scratch/usage"
  `, 1);
  assert.match(result.stderr, /milestone report generation failed/);
  assert.doesNotMatch(result.stdout, /sampled free/);
});

test('a snapshot symlink is rejected for publication and reporting without changing its referent', () => {
  const result = runCase(String.raw`
    record_usage first
    mv -- "$scratch/usage" "$scratch/referent"
    ln -s "$scratch/referent" "$scratch/usage"
    trap finish EXIT
    record_usage second
  `, 1);
  assert.equal(result.usage, firstPair);
  assert.match(result.stderr, /publication failed at second/);
  assert.match(result.stderr, /milestone report generation failed/);
  assert.doesNotMatch(result.stdout, /Completed measurement pairs/);
});

test('repeated transactions publish each pair exactly once and leave a private snapshot', () => {
  const result = runCase(String.raw`
    record_usage first
    record_usage second
    record_usage third
    usage_report 0
  `);
  assert.equal(result.usage, firstPair.repeat(3));
  assert.equal(result.mode, 0o600);
  assert.equal(result.incomplete, false);
  assert.deepEqual(result.entries, ['usage']);
  assert.match(result.stdout, /Completed measurement pairs: 3/);
});

test('forward recovery measurement follows startup, HTTP verification, shutdown and fingerprint checks', () => {
  const section = harness.slice(harness.indexOf('restore "$site" "$new" post "$restored"'));
  assert.match(section, /^restore .*\n\s*job .*fingerprint.*\n\s*start_app .*forward-restored-startup\n\s*docker exec .*http-post.*\n\s*stop_app .*\n\s*job .*fingerprint.*\n\s*record_usage "after \$site forward recovery"/);
});

test('FFG attribution restores a fresh volume and exits before the candidate checkpoint', () => {
  const mode = harness.match(/^attribution_replay=no\n[\s\S]+?(?=^for source in )/m)?.[0];
  const phases = harness.match(/^    stop_app "\$app" "\$source"\n[\s\S]+?(?=^    record_usage "after \$site publication observations")/m)?.[0];
  assert.ok(mode && phases);
  for (const cleanupStatus of [0, 1]) {
    const result = runCase([String.raw`
      trap finish EXIT
      RECOVERY_SUITE=ffg-census-attribution
      GITHUB_REF=refs/heads/dev/phase2-media-infrastructure-wip
      candidate_sha=target GITHUB_SHA=target BASHPID=123
      historical_sha=historical
      GITHUB_STEP_SUMMARY=$scratch/step-summary
      app=app old=historical-image new=candidate-image source=seeded-volume migrated=restored-volume
      fail() { printf '%s\n' "$*" >&2; exit 90; }
      stop_app() { printf 'stop %s\n' "$*"; }
      checkpoint() { printf 'checkpoint %s\n' "$*"; }
      restore() { printf 'restore %s\n' "$*"; }
      job() { printf 'job %s\n' "$*"; }
      start_app() { printf 'start %s\n' "$*"; }
      publish_observed_ffg() { printf 'publish %s\n' "$*"; }
      stop_observed_app() { printf 'shutdown %s\n' "$*"; }
      record_usage() { :; }
      usage_report() { printf 'synthetic usage report'; }
      docker() { fail 'unexpected Docker execution'; }
    `, 'cleanup_status=' + cleanupStatus, mode, '[[ "${sites[*]}" == ffg ]] || exit 91', 'site=ffg', phases,
      'fail "replay advanced beyond its shutdown boundary"'].join('\n'), cleanupStatus);
    assert.match(result.stdout, /stop app seeded-volume\ncheckpoint ffg historical-image seeded-volume pre\nrestore ffg candidate-image pre restored-volume\njob candidate-image restored-volume  fs-probe ffg\njob candidate-image restored-volume  migrate ffg\nstart app candidate-image restored-volume ffg pre-publication-startup\npublish app restored-volume\nshutdown app restored-volume \/synthetic-volume/);
    assert.match(result.stdout, /scoped cleanup/);
    assert.doesNotMatch(result.stdout + result.stderr, /checkpoint ffg candidate-image|\btta\b|unexpected Docker execution|advanced beyond/);
    assert.equal(result.stderr.includes('resource cleanup failed independently'), Boolean(cleanupStatus));
  }
});

const suiteSelection = harness.match(/^attribution_replay=no\n[\s\S]+?(?=^for source in )/m)?.[0];
const recoveryPhases = harness.match(/^for site in "\$\{sites\[@\]\}"; do\n    old=.*\n    new=.*\n([\s\S]+)/m)?.[1];
const functionalCandidate = 'caf607095dfa665fee61a375f3e1771937f825bd';

test('the lifetime self-test isolates the selected functional recovery mode', () => {
  const entryPoint = harness.indexOf('\nif [[ "${1:-}" == --database-self-test ]]; then');
  assert.ok(entryPoint > 0 && suiteSelection);
  const script = [
    harness.slice(0, entryPoint),
    'RECOVERY_SUITE=functional-recovery',
    'GITHUB_REF=refs/heads/dev/phase2-media-infrastructure-wip',
    `candidate_sha=${functionalCandidate}`,
    suiteSelection,
    '[[ "$functional_recovery" == yes ]]',
    'lifetime_shell_self_test',
    '[[ "$functional_recovery" == yes ]]',
  ].join('\n');
  const harnessPath = fileURLToPath(new URL('./native-amd64-recovery.sh', import.meta.url));
  const result = spawnSync('bash', ['-c', script, harnessPath], { encoding: 'utf8', timeout: 10000 });
  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stdout + result.stderr);
  assert.match(result.stdout, /Lifetime shell controls passed \(ordinary\)/);
});

function runRecoveryPhases(suite, fault, status, overrides = '') {
  const shellOptions = harness.match(/^set -euo pipefail$/m)?.[0];
  assert.ok(shellOptions && suiteSelection && recoveryPhases);
  const stubs = String.raw`
    GITHUB_STEP_SUMMARY=$scratch/step-summary
    GITHUB_REF=refs/heads/dev/phase2-media-infrastructure-wip
    tag=synthetic label=synthetic
    candidate_sha=$1
    GITHUB_SHA=harness
    historical_sha=historical
    mock_removed=no
    mock_id=$(printf '%064d' 1)
    old=historical-image new=candidate-image
    fail() { printf '%s\n' "$*" >&2; exit 1; }
    timeout() { shift 3; "$@"; }
    # The native job uses GNU cmp, which defaults its second input to stdin.
    cmp() { if [[ "$#" == 1 ]]; then command cmp "$1" -; else command cmp "$@"; fi; }
    watchdog_notice() { local destination=$1; shift; printf "$@" >&"$destination"; }
    record_usage() { :; }
    usage_report() { :; }
    new_volume() { :; }
    data_mount() { printf 'synthetic-mount'; }
    start_app() { mock_removed=no; printf 'startup %s %s\n' "$4" "$5"; }
    stop_app() { printf 'ordinary stop %s\n' "$1"; }
    publish_observed_ffg() { printf 'observed publication %s\n' "$site"; }
    lifetime() { printf 'lifetime %s %s\n' "$site" "$2"; }
    checkpoint() {
      printf 'checkpoint %s %s\n' "$1" "$4"
      case "$4" in
        active) [[ "$fault" == active-checkpoint ]] && return 0; return 1 ;;
        post) [[ "$fault" != backup ]] || return 47 ;;
      esac
    }
    restore() {
      printf 'restore %s %s %s\n' "$1" "$3" "$4"
      [[ "$fault" != restore || "$3" != post ]] || return 47
    }
    verify_backup() { :; }
    job() {
      case "$4" in
        migrate) [[ "$fault" != integrity ]] || return 47 ;;
        fingerprint) printf 'synthetic fingerprint %s\n' "$5" ;;
      esac
    }
    docker() {
      case "$1" in
        inspect)
          case "$3" in
            '{{.Id}} {{.State.Running}} {{.State.Pid}}') printf '%s true 321\n' "$mock_id" ;;
            '{{.Id}} {{.HostConfig.RestartPolicy.Name}}')
              if [[ "$fault" == restart ]]; then printf '%s always\n' "$mock_id"
              else printf '%s no\n' "$mock_id"; fi ;;
            '{{.State.Running}} {{.State.Pid}} {{.HostConfig.RestartPolicy.Name}}') printf 'false 0 no\n' ;;
            *) return 97 ;;
          esac ;;
        run|stop) : ;;
        rm) mock_removed=yes ;;
        ps)
          if [[ "$2" == -q && "$fault" == mount ]]; then printf 'unexpected mount\n'; fi
          if [[ "$2" == -aq && "$mock_removed" == no ]]; then printf '%s\n' "$mock_id"; fi ;;
        exec)
          printf 'HTTP fixture %s %s\n' "$site" "$5"
          [[ "$#" -le 6 ]] || return 96
          [[ "$fault" != publication || "$5" != publish ]] || return 47
          [[ "$fault" != http || "$5" != http-post ]] || return 47 ;;
        *) return 97 ;;
      esac
    }
    sudo() {
      [[ "$1" == -n ]] || return 97
      if [[ "$*" == *' census /synthetic-volume' ]]; then
        if [[ "$fault" == incomplete-closure && "$mock_removed" == yes ]]; then return 2; fi
        if [[ "$fault" == surviving-handle ]]; then printf '[[321, 0]]\n'; else printf '[]\n'; fi
        return
      fi
      [[ "$2" == python3 && "$3" == "$host_check" && "$5" == /synthetic-volume ]] || return 97
      if [[ "$functional_recovery" != yes ]]; then
        [[ "$4" == writer-census && "$#" == 5 ]] || return 97
        printf '[[321, 2]]\n'
        return
      fi
      [[ "$4" == functional-writer-census && "$6" == 321 && "$#" == 6 ]] || return 97
      case "$fault" in
        writable-upload) printf '[[321, 2], [321, 2]]\n' ;;
        incomplete-writer) printf 'incomplete-process-enumeration\n' >&2; return 2 ;;
        *) printf 'functional-writer-admitted:321\n' ;;
      esac
    }
    python3() { [[ "$2" == archive-truncation ]]; }
    trap finish EXIT
  `;
  return runCase([
    shellOptions, 'set -- ' + functionalCandidate, 'RECOVERY_SUITE=' + suite, 'fault=' + fault,
    ...['one_writer', 'observe_shutdown', 'stop_observed_app'].map(shellFunction),
    stubs, overrides, suiteSelection, 'for site in "${sites[@]}"; do', recoveryPhases
  ].join('\n'), status);
}

test('functional recovery selects both sites and uses canonical writer and closure checks without lifetime sampling', () => {
  const result = runRecoveryPhases('functional-recovery', 'none', 0);
  for (const site of ['ffg', 'tta']) {
    assert.match(result.stdout, new RegExp('HTTP fixture ' + site + ' publish[\\s\\S]*?' +
      'stage=post-publication[^\\n]*observed=functional-writer-admitted:321[\\s\\S]*?checkpoint ' + site + ' active[\\s\\S]*?' +
      site.toUpperCase() + ' shutdown safety passed: after-stop[\\s\\S]*?' +
      site.toUpperCase() + ' shutdown safety passed: after-removal[\\s\\S]*?checkpoint ' + site + ' post[\\s\\S]*?' +
      'restore ' + site + ' pre synthetic-' + site + '-rollback[\\s\\S]*?' +
      'restore ' + site + ' post synthetic-' + site + '-restored[\\s\\S]*?HTTP fixture ' + site + ' http-post'));
  }
  assert.match(result.stdout, /scoped cleanup/);
  assert.doesNotMatch(result.stdout, /observed publication|^lifetime /m);
  assert.doesNotMatch(result.summary.toString(), /FUNCTIONAL_NATIVE_AMD64_RECOVERY_VALIDATED/);

  const full = runRecoveryPhases('recovery', 'none', 0);
  assert.match(full.stdout, /observed publication ffg[\s\S]*lifetime FFG sample:after-stop[\s\S]*lifetime FFG sample:after-removal/);
  assert.match(full.stdout, /HTTP fixture tta publish/);
  assert.doesNotMatch(full.stdout, /HTTP fixture ffg publish|lifetime TTA/);
});

test('functional recovery rejects an unapproved target or ref before recovery operations', () => {
  for (const override of ['candidate_sha=unapproved', 'GITHUB_REF=refs/heads/main']) {
    const result = runRecoveryPhases('functional-recovery', 'none', 1, override);
    assert.match(result.stderr, /requires the approved gallery candidate and development ref/);
    assert.doesNotMatch(result.stdout, /startup|checkpoint|HTTP fixture/);
  }
});

test('functional recovery fails closed on writer, closure, artifact, integrity, HTTP and cleanup failures', () => {
  for (const [fault, status, evidence] of [
    ['writable-upload', 1, /unexpected-normalized-census/],
    ['incomplete-writer', 1, /census-classification=incomplete-process-enumeration/],
    ['active-checkpoint', 1, /checkpoint proceeded with an admitted publication writer/],
    ['restart', 1, /restart-policy-or-container-identity/],
    ['mount', 1, /running-volume-mount/],
    ['surviving-handle', 1, /surviving-publication-descriptors/],
    ['incomplete-closure', 1, /after-removal canonical-census-unavailable/],
    ['backup', 47, /checkpoint ffg post/],
    ['restore', 47, /restore ffg post/],
    ['integrity', 47, /restore ffg pre synthetic-ffg-migrated/],
    ['publication', 47, /HTTP fixture ffg publish/],
    ['http', 47, /HTTP fixture ffg http-post/],
  ]) {
    const result = runRecoveryPhases('functional-recovery', fault, status);
    assert.match(result.stdout + result.stderr, evidence, fault);
    assert.match(result.stdout, /scoped cleanup/, fault);
    assert.doesNotMatch(result.stdout + result.stderr, /startup tta|FUNCTIONAL_NATIVE_AMD64_RECOVERY_VALIDATED/, fault);
    if (fault === 'surviving-handle') {
      assert.match(result.stderr, /after-stop surviving-publication-descriptors[\s\S]*after-removal surviving-publication-descriptors/);
      assert.doesNotMatch(result.stdout, /checkpoint ffg post/);
    }
  }
  const failedCleanup = runRecoveryPhases('functional-recovery', 'none', 1, 'cleanup_status=1');
  assert.match(failedCleanup.stdout, /HTTP fixture tta http-post/);
  assert.match(failedCleanup.stderr, /cleanup failed independently/);
  const failedBoth = runRecoveryPhases('functional-recovery', 'http', 47, 'cleanup_status=1');
  assert.match(failedBoth.stderr, /cleanup failed independently/);
});

test('functional result marker requires the selected rehearsal and its always-run resource cleanup to succeed', () => {
  const workflow = readFileSync(new URL('../.github/workflows/native-amd64-validation.yml', import.meta.url), 'utf8');
  assert.match(workflow, /^\s+- functional-recovery$/m);
  const job = workflow.match(/^  rehearse-recovery:\n[\s\S]+?(?=^  census-provenance-fault:)/m)?.[0];
  assert.ok(job);
  assert.match(job, /inputs\.suite == 'recovery' \|\| inputs\.suite == 'functional-recovery' \|\| inputs\.suite == 'ffg-census-attribution'/);
  assert.match(job, /RECOVERY_SUITE: \$\{\{ inputs\.suite \}\}/);
  assert.match(job, /id: rehearsal_cleanup\n\s+if: \$\{\{ always\(\) && hashFiles\(/);
  assert.match(job, /--cleanup\n\n\s+- name: Record functional recovery qualification\n\s+if: \$\{\{ success\(\) && inputs\.suite == 'functional-recovery' && steps\.rehearsal\.outcome == 'success' && steps\.rehearsal_cleanup\.outcome == 'success' \}\}[\s\S]*FUNCTIONAL_NATIVE_AMD64_RECOVERY_VALIDATED/);
  assert.equal(workflow.match(/FUNCTIONAL_NATIVE_AMD64_RECOVERY_VALIDATED/g)?.length, 1);
  assert.doesNotMatch(harness, /FUNCTIONAL_NATIVE_AMD64_RECOVERY_VALIDATED/);
});

const caseAPredecessor = '9ab78d840c1cec2bdbc1a140c93afab28a29a10b';

test('Case A pins both sources on the development ref before image work', () => {
  const checkout = harness.match(/^for source in "\$candidate" "\$comparison"; do\n[\s\S]+?^done/m)?.[0];
  assert.ok(suiteSelection && checkout);
  for (const [fault, status, evidence] of [
    ['none', 0, /predecessor checkout accepted/],
    ['ref', 1, /requires the approved gallery candidate and development ref/],
    ['candidate', 1, /requires the approved gallery candidate and development ref/],
    ['predecessor', 1, /predecessor SHA mismatch/],
  ]) {
    const result = runCase([
      `fault=${fault} candidate_sha=${functionalCandidate} case_a_sha=${caseAPredecessor}`,
      String.raw`
        RECOVERY_SUITE=case-a-rollback historical_sha=historical candidate=/synthetic/candidate comparison=/synthetic/predecessor
        GITHUB_REF=refs/heads/dev/phase2-media-infrastructure-wip
        if [[ "$fault" == ref ]]; then GITHUB_REF=refs/heads/main; fi
        if [[ "$fault" == candidate ]]; then candidate_sha=unapproved; fi
        fail() { printf '%s\n' "$*" >&2; exit 1; }
        git() {
          case "$4" in
            --show-toplevel) printf '%s\n' "$2" ;;
            --verify) if [[ "$fault" != predecessor ]]; then printf '%s\n' "$case_a_sha"; fi ;;
            --porcelain) : ;;
            *) return 97 ;;
          esac
        }
      `, suiteSelection, checkout,
      '[[ "$functional_recovery/$case_a_rollback/$comparison_release" == yes/yes/predecessor ]]',
      'printf "predecessor checkout accepted\n"'
    ].join('\n'), status);
    assert.match(result.stdout + result.stderr, evidence, fault);
  }
});

function runCaseARoundTrip(fault, status, overrides = '') {
  const stubs = String.raw`
    tag=synthetic label=synthetic GITHUB_STEP_SUMMARY=$scratch/step-summary
    functional_recovery=yes mock_id=$(printf '%064d' 1)
    volume_path() { printf '/synthetic/%s' "$1"; }
    timeout() { shift 3; "$@"; }
    watchdog_notice() { local destination=$1; shift; printf "$@" >&"$destination"; }
    fail() { printf '%s\n' "$*" >&2; exit 1; }
    new_volume() { printf 'volume %s\n' "$1"; }
    job() { printf 'seed %s %s %s\n' "$1" "$2" "$4"; }
    data_mount() { printf '%s' "$1"; }
    usage_report() { :; }
    start_app() { image=$2; mounted_volume=$3; mock_removed=no; printf 'start %s %s %s\n' "$image" "$mounted_volume" "$5"; }
    check_writer() { [[ "$2" == "$mounted_volume" ]]; printf 'writer %s\n' "$4"; }
    lifetime() { fail 'Case A invoked deferred lifetime sampling'; }
    sudo() {
      [[ "$*" == *" census /synthetic/$mounted_volume" ]] || return 97
      if [[ "$fault/$image" == closure/predecessor-image ]]; then printf '[[321, 0]]\n'; else printf '[]\n'; fi
    }
    docker() {
      case "$1" in
        run) : ;;
        inspect)
          case "$3" in
            '{{.Id}} {{.HostConfig.RestartPolicy.Name}}') printf '%s no\n' "$mock_id" ;;
            '{{.State.Running}} {{.State.Pid}} {{.HostConfig.RestartPolicy.Name}}') printf 'false 0 no\n' ;;
            *) return 97 ;;
          esac ;;
        stop) : ;;
        rm) mock_removed=yes ;;
        ps) if [[ "$2/$mock_removed" == -aq/no ]]; then printf '%s\n' "$mock_id"; fi ;;
        exec)
          printf 'fixture %s %s %s\n' "$image" "$5" "$6" >&2
          case "$5/$image/$fault" in
            publish/candidate-image/*) : ;;
            case-a-before/predecessor-image/loss) printf 'changed baseline\n' ;;
            case-a-before/*/*) printf 'baseline\n' ;;
            case-a-edit/predecessor-image/write) return 47 ;;
            case-a-edit/predecessor-image/*) printf 'edited state\n' ;;
            case-a-after/candidate-image/return) printf 'lost edit\n' ;;
            case-a-after/candidate-image/*) printf 'edited state\n' ;;
            *) return 97 ;;
          esac ;;
        *) return 97 ;;
      esac
    }
    trap finish EXIT
  `;
  return runCase([
    ...['observe_shutdown', 'stop_observed_app', 'case_a_round_trip'].map(shellFunction),
    stubs, `fault=${fault}`, overrides,
    'for site in ffg tta; do case_a_round_trip "$site" candidate-image "${predecessor_image:-predecessor-image}"; done'
  ].join('\n'), status);
}

test('Case A uses one volume per site and returns to the same candidate image', () => {
  const result = runCaseARoundTrip('none', 0);
  for (const site of ['ffg', 'tta']) {
    const volume = 'synthetic-' + site + '-case-a';
    assert.deepEqual(result.stdout.split('\n').filter(line => line.startsWith('start ') && line.includes(volume)), [
      `start candidate-image ${volume} case-a-candidate-startup`,
      `start predecessor-image ${volume} case-a-predecessor-startup`,
      `start candidate-image ${volume} case-a-candidate-return`,
    ]);
    assert.equal(result.stdout.split('\n').filter(line => line === `volume ${volume}`).length, 1);
    assert.match(result.stderr, new RegExp('fixture predecessor-image case-a-edit ' + site));
    assert.match(result.summary.toString(), new RegExp(site + ' Case A passed'));
  }
  assert.equal(result.stdout.match(/after-removal no running mounts and zero publication descriptors/g)?.length, 6);
  assert.doesNotMatch(result.stdout + result.stderr, /restore|checkpoint|lifetime sampling/);
  assert.match(result.stdout, /scoped cleanup/);
});

test('Case A rejects identity, state, write, closure, return and cleanup failures', () => {
  for (const [fault, status, evidence, override] of [
    ['none', 1, /requires distinct application images/, 'predecessor_image=candidate-image'],
    ['loss', 1, /predecessor changed candidate-created state/],
    ['write', 47, /predecessor-image case-a-edit/],
    ['closure', 1, /after-removal surviving-publication-descriptors/],
    ['return', 1, /candidate did not preserve predecessor edits/],
    ['none', 1, /cleanup failed independently/, 'cleanup_status=1'],
  ]) {
    const result = runCaseARoundTrip(fault, status, override);
    assert.match(result.stdout + result.stderr, evidence, fault);
    if (['loss', 'write', 'closure'].includes(fault)) assert.doesNotMatch(result.stdout, /case-a-candidate-return/);
    assert.match(result.stdout, /scoped cleanup/);
  }
});

test('Case A has its own gated result and leaves the historical checkout to existing suites', () => {
  const workflow = readFileSync(new URL('../.github/workflows/native-amd64-validation.yml', import.meta.url), 'utf8');
  const job = workflow.match(/^  rehearse-recovery:\n[\s\S]+?(?=^  census-provenance-fault:)/m)?.[0];
  assert.ok(job);
  assert.match(workflow, /^\s+- case-a-rollback$/m);
  assert.match(job, /Checkout the historical source\n\s+if: \$\{\{ inputs\.suite != 'case-a-rollback'/);
  assert.match(job, /Checkout the Case A rollback source\n\s+if: \$\{\{ inputs\.suite == 'case-a-rollback'/);
  assert.match(job, new RegExp('ref: ' + caseAPredecessor + '\\n\\s+persist-credentials: false\\n\\s+path: predecessor'));
  assert.match(job, /inputs\.suite == 'case-a-rollback' && steps\.rehearsal\.outcome == 'success' && steps\.rehearsal_cleanup\.outcome == 'success' \}\}\n\s+run: \|\n\s+printf .*CASE_A_NATIVE_AMD64_ROLLBACK_COMPATIBILITY_VALIDATED/);
  assert.equal(workflow.match(/CASE_A_NATIVE_AMD64_ROLLBACK_COMPATIBILITY_VALIDATED/g)?.length, 1);
  assert.doesNotMatch(harness, /CASE_A_NATIVE_AMD64_ROLLBACK_COMPATIBILITY_VALIDATED/);
});

test('Case A accepts the intended predecessor edits and rejects unrelated state changes', () => {
  const fixtureSource = readFileSync(new URL('./fixtures/native-recovery-site.mjs', import.meta.url), 'utf8');
  const comparison = fixtureSource.match(/^function assertCaseAEdit\([^\n]+\n[\s\S]*?^}/m)?.[0];
  const captions = fixtureSource.match(/^const caseA(?:Caption|ArticleEdit) = .*;$/gm);
  assert.ok(comparison && captions?.length === 2);
  const verify = new Function('assert', [...captions, comparison, 'return assertCaseAEdit;'].join('\n'))(assert);
  for (const site of ['ffg', 'tta']) {
    const gallery = site === 'ffg' ? [{ id: 'asset', caption: 'original' }] : [];
    const before = {
      ledger: { applied: ['0004'] }, protectedRows: { posts: ['historical'] }, legacyBytes: 'legacy',
      state: {
        post: { id: 2, title: 'article', body: '<p>accepted</p>', captions: '[""]',
          body_gallery: gallery.length ? JSON.stringify({ version: 1, items: gallery }) : null },
        gallery, assets: [{ id: 'asset', sha256: 'original bytes' }],
        operations: [{ id: 'original', data: 'original receipt' }], drafts: [{ id: 'earlier draft' }]
      },
      authority: site === 'ffg' ? {
        revision: 1, legacySelection: null, current: { kind: 'managed', generation: 'initial' },
        publications: { initial: 'initial grant' }, operations: { initial: 'initial hero receipt' }
      } : null
    };
    const after = structuredClone(before);
    after.state.operations.push({ id: 'edit', data: 'edit receipt' });
    if (site === 'ffg') {
      after.state.drafts.push({ id: 'edit draft', operation_id: 'edit' });
      after.state.gallery[0].caption = 'Case A predecessor caption';
      after.state.post.body_gallery = JSON.stringify({ version: 1, items: after.state.gallery });
      Object.assign(after.authority, { revision: 2, current: { kind: 'managed', generation: 'new' } });
      after.authority.publications.new = 'new grant';
      after.authority.operations.new = 'new hero receipt';
    } else {
      after.state.post.body += '<p>Case A predecessor article edit.</p>';
      after.state.post.captions = '["Case A predecessor caption"]';
    }
    verify(before, after, site, 'edit', 'new');
    const failures = [
      [value => { value.state.post.title = 'unexpected rename'; }, /unexpected article fields/],
      [value => { value.state.assets[0].sha256 = 'changed bytes'; }, /grants or media bytes/],
      [value => { value.state.operations.shift(); }, /changed existing receipts/],
      [value => { value.protectedRows.posts.length = 0; }, /protected database rows/],
      [value => { value.state.drafts.length = 0; }, /changed existing drafts/],
      [value => { value.state.drafts.push({ id: 'unexpected draft' }); }, /created unexpected drafts/],
    ];
    if (site === 'ffg') failures.push([value => { delete value.authority.operations.initial; }, /existing hero receipts/]);
    for (const [mutate, error] of failures) {
      const corrupted = structuredClone(after);
      mutate(corrupted);
      assert.throws(() => verify(before, corrupted, site, 'edit', 'new'), error);
    }
  }
});

test('resource metrics run inside one bounded foreground command and complete before census', () => {
  const reader = shellFunction('read_usage');
  assert.match(reader, /sudo -n timeout --foreground -k 1s 5s python3 -c/);
  assert.match(reader, /os\.statvfs/);
  assert.doesNotMatch(reader, /&|\b(fork|Popen|subprocess|spawn|setsid|killpg)\b/);
  assert.doesNotMatch(shellFunction('usage_snapshot'), /&\s*$|\b(fork|Popen|subprocess|spawn|setsid|killpg)\b/m);
  assert.doesNotMatch(shellFunction('record_usage'), /&\s*$/m);
  const result = runCase(String.raw`
    sudo() { [[ "$1" == -n ]]; shift; "$@"; }
    record_usage baseline
    [[ ! -e "$scratch/usage-incomplete" ]]
  `, 0, 'scratch=$1\ndocker_root=$scratch');
  assert.match(result.usage, /^docker(?: \d+){4}\nartifacts(?: \d+){4}\n$/);
});

test('build and recovery milestones bracket the work and all protected scans keep sampling out', () => {
  assert.match(harness, /record_usage "before \$site \$release image build"\s+docker build[\s\S]*?record_usage "after \$site \$release image build"/);
  for (const phase of ['historical checkpoint', 'publication observations', 'candidate checkpoint',
    'Case B rollback', 'forward recovery', 'fault and capacity controls']) {
    assert.ok(harness.includes('record_usage "after $site ' + phase + '"'), phase);
  }
  for (const name of ['lifetime', 'observe_shutdown', 'stop_observed_app', 'publish_observed_ffg', 'one_writer',
    'census', 'quiescent', 'require_closed_source', 'start_app', 'stop_app', 'checkpoint', 'restore']) {
    assert.doesNotMatch(shellFunction(name), /\b(record_usage|read_usage|sample_usage|monitor_usage)\b/, name);
  }
  assert.match(harness, /^ *sudo -n env TMPDIR="\$scratch" python3 "\$host_check" census-self-test$/m);
  assert.doesNotMatch(harness, /native-recovery-sampler\.sh/);
});

test('successful censuses run between completed samples and reporting uses observed extrema', () => {
  const result = runCase(String.raw`
    record_usage first
    census volume writer-census
    docker_row='docker 140 860 12 88'
    artifacts_row='artifacts 180 820 18 82'
    record_usage second
    census volume
    usage_report 0
  `);
  assert.match(result.stdout, /census writer-census\ncensus census/);
  assert.match(result.stdout, /Completed measurement pairs: 2/);
  assert.match(result.stdout, /docker: maximum sampled increase 40 allocated bytes and 2 inodes; minimum sampled free 860 bytes and 88 inodes/);
  assert.match(result.stdout, /Maximum sampled allocation 140 bytes and 12 used inodes/);
  assert.match(result.stdout, /artifacts: maximum sampled increase 0 allocated bytes and 0 inodes; minimum sampled free 800 bytes and 80 inodes/);
  assert.match(result.stdout, /Transient peaks between samples may be missed/);
  assert.doesNotMatch(result.stdout, /ended early/);
});

test('a failed census preserves the exit status and publishes the earlier valid samples', () => {
  const result = runCase(String.raw`
    trap finish EXIT
    record_usage first
    census_status=47
    census volume
    record_usage unreachable
  `, 47);
  assert.match(result.stdout, /scoped cleanup/);
  assert.match(result.stdout, /ended early/);
  assert.equal(result.usage.split('\n').length, 3);
  assert.equal(result.incomplete, false);
});

test('interrupting a census keeps its signal status and performs signal teardown', () => {
  const result = runCase(String.raw`
    trap finish EXIT
    record_usage first
    census_status=143
    observed_container=app observed_volume=volume observed_directory=/synthetic-volume
    stop_observed_app() { printf 'signal teardown\n'; }
    census volume
  `, 143);
  assert.match(result.stdout, /signal teardown\nscoped cleanup/);
});

test('measurement failure and timeout preserve the exit status and discard the incomplete sample', () => {
  for (const status of [9, 124]) {
    const result = runCase('trap finish EXIT\nrecord_usage first\nartifacts_row=\nsampler_status=' + status +
        '\nrecord_usage second\ncensus volume\n', status);
    assert.match(result.stderr, new RegExp('measurement failed at second.*exit ' + status));
    assert.match(result.stdout, /ended early/);
    assert.match(result.stdout, /Completed measurement pairs: 1/);
    assert.doesNotMatch(result.stdout, /census census/);
    assert.equal(result.incomplete, true);
    assert.equal(result.usage.split('\n').length, 3);
  }
});

test('a timed-out foreground measurement stops the phase before census', () => {
  const result = runCase(String.raw`
    trap finish EXIT
    read_usage() { command timeout --foreground -k 0.1s 0.05s sleep 1; }
    record_usage stalled
    census volume
  `, 124);
  assert.match(result.stderr, /measurement failed at stalled.*exit 124/);
  assert.match(result.stdout, /scoped cleanup/);
  assert.doesNotMatch(result.stdout, /census census/);
  assert.equal(result.incomplete, true);
  assert.equal(result.usage, '');
});

test('partial measurement and partial or absent reports fail closed', () => {
  const partial = runCase(String.raw`
    trap finish EXIT
    artifacts_row=
    record_usage partial
  `, 1);
  assert.equal(partial.usage, '');
  assert.equal(partial.incomplete, true);
  for (const contents of ['', ': > "$scratch/usage"', "printf '%s\\n' \"$docker_row\" > \"$scratch/usage\""]) {
    const report = runCase('trap finish EXIT\n' + contents, 1);
    assert.match(report.stderr, /milestone report generation failed/);
    assert.doesNotMatch(report.stdout, /maximum sampled increase/);
  }
});

test('cleanup and summary delivery failures are visible and preserve a primary failure', () => {
  const failures = String.raw`
    trap finish EXIT
    record_usage first
    cleanup_status=1
    deliver_usage_report() { return 1; }
  `;
  for (const status of [0, 47]) {
    const result = runCase(failures + '\nexit ' + status, status || 1);
    assert.match(result.stderr, /resource cleanup failed independently/);
    assert.match(result.stderr, /milestone report could not be written/);
  }
});

test('a TERM between recovery phases preserves status and the last complete sample', () => {
  const trap = harness.match(/^trap 'exit 143' TERM$/m)?.[0];
  assert.ok(trap);
  const result = runCase(['trap finish EXIT', trap, 'record_usage first', 'kill -TERM "$$"',
    'record_usage unreachable'].join('\n'), 143);
  assert.match(result.stdout, /scoped cleanup/);
  assert.match(result.stdout, /ended early/);
  assert.equal(result.usage.split('\n').length, 3);
});

test('signal teardown waits for a foreground measurement to leave', () => {
  const trap = harness.match(/^trap 'exit 143' TERM$/m)?.[0];
  assert.ok(trap);
  const result = runCase(trap + '\n' + String.raw`
    trap finish EXIT
    record_usage first
    observed_container=app observed_volume=volume observed_directory=/synthetic-volume
    read_usage() {
        kill -TERM "$$"
        sleep .05
        : > "$scratch/measurement-exited"
    }
    stop_observed_app() {
        [[ -e "$scratch/measurement-exited" ]] || return 99
        printf 'signal teardown after measurement exit\n'
    }
    record_usage interrupted
  `, 143);
  assert.match(result.stdout, /signal teardown after measurement exit/);
  assert.equal(result.incomplete, true);
  assert.equal(result.usage.split('\n').length, 3);
});

const summaryFixture = [fixture, shellFunction('deliver_usage_report'),
  'export GITHUB_STEP_SUMMARY="$scratch/step-summary"'].join('\n');
const summaryPrefix = Buffer.from('# Isolated recovery\n\n- Candidate: candidate\n- Historical: historical\n' +
  '- Harness: harness\n\n## Earlier evidence\n\n    café\n\n- Verified fingerprint.\n');
const summaryUsage = 'docker 100 900 10 90\nartifacts 200 800 20 8000\n';
const reportBlock = '\n## Runner filesystem milestone observations\n\n' +
  '- Completed measurement pairs: 1.\n' +
  '- Maxima and minima are based on milestone samples. Transient peaks between samples may be missed.\n' +
  '- docker: maximum sampled increase 0 allocated bytes and 0 inodes; minimum sampled free 900 bytes and 90 inodes. ' +
  'Maximum sampled allocation 100 bytes and 10 used inodes.\n' +
  '- artifacts: maximum sampled increase 0 allocated bytes and 0 inodes; minimum sampled free 800 bytes and 8000 inodes. ' +
  'Maximum sampled allocation 200 bytes and 20 used inodes.\n';

for (const [label, limit] of [
  ['a truncated numeric field', summaryPrefix.length + reportBlock.indexOf('and 8000') + 'and 8'.length],
  ['a halfway-written Markdown line', summaryPrefix.length + reportBlock.indexOf('Transient peaks') + 9],
  ['failure before the first byte', 0],
  ['failure while copying the old bytes into the temporary file', summaryPrefix.length - 3],
]) {
  test('step-summary delivery preserves existing bytes after ' + label, () => {
    const result = runCase('trap finish EXIT', 1, summaryFixture, limit,
      { 'step-summary': summaryPrefix, usage: summaryUsage });
    assert.deepEqual(result.summary, summaryPrefix);
    assert.match(result.stderr, /milestone report could not be written/);
    assert.match(result.stdout, /scoped cleanup/);
    assert.deepEqual(result.entries, ['step-summary', 'usage']);
  });
}

for (const [label, previous, separator] of [
  ['multiline Markdown', summaryPrefix, ''],
  ['Markdown without a final newline', summaryPrefix.subarray(0, -1), '\n'],
  ['an empty initial file', Buffer.alloc(0), ''],
  ['a missing initial file', null, ''],
]) {
  test('step-summary delivery appends one full report to ' + label, () => {
    const seed = { usage: summaryUsage };
    if (previous !== null) seed['step-summary'] = previous;
    const result = runCase('trap finish EXIT', 0, summaryFixture, undefined, seed);
    assert.deepEqual(result.summary, Buffer.concat([previous ?? Buffer.alloc(0), Buffer.from(separator + reportBlock)]));
    assert.equal(result.summaryMode, 0o600);
    assert.equal(result.stderr, '');
    assert.deepEqual(result.entries, ['step-summary', 'usage']);
  });
}

const summaryFaults = String.raw`
timeout() {
    if [[ "$4" != 1s || "$5" != python3 ]]; then
        command timeout "$@"
        return
    fi
    shift 6
    command python3 -c '
import os
import stat
import sys
from unittest.mock import patch

source, *arguments = sys.argv[1:]
sys.argv = ["summary", *arguments]
cleanup_failure = os.environ.get("SUMMARY_CLEANUP_FAILURE") == "yes"
unlink = os.unlink

def refuse_replace(staged, name, *, src_dir_fd, dst_dir_fd):
    assert src_dir_fd == dst_dir_fd
    assert name == "step-summary"
    with os.fdopen(os.open(name, os.O_RDONLY, dir_fd=dst_dir_fd), "rb") as original:
        previous = original.read()
    with os.fdopen(os.open(staged, os.O_RDONLY, dir_fd=src_dir_fd), "rb") as replacement:
        assert stat.S_IMODE(os.fstat(replacement.fileno()).st_mode) == 0o600
        contents = replacement.read()
    assert contents == previous + sys.argv[2].encode("utf-8") + b"\n"
    os.write(2, b"checked complete private replacement before refusing rename\n")
    raise PermissionError("injected rename failure")

def remove_staged(name, *, dir_fd):
    if cleanup_failure:
        assert name.startswith(".recovery-summary-")
        assert stat.S_IMODE(os.stat(name, dir_fd=dir_fd).st_mode) == 0o600
        raise PermissionError("injected cleanup failure")
    unlink(name, dir_fd=dir_fd)

os.dup2(3, 2)
with patch.object(os, "replace", refuse_replace), patch.object(os, "unlink", remove_staged):
    exec(compile(source, "<summary-delivery>", "exec"), {})
' "$@"
}
`;

for (const cleanupFailure of [false, true]) {
  test('step-summary rename failure preserves prior bytes with cleanup ' + (cleanupFailure ? 'denied' : 'successful'), () => {
    const result = runCase('exec 3>&2\nexport SUMMARY_CLEANUP_FAILURE=' + (cleanupFailure ? 'yes' : 'no') +
      '\ntrap finish EXIT', 1, summaryFixture + summaryFaults, undefined, { 'step-summary': summaryPrefix, usage: summaryUsage });
    assert.deepEqual(result.summary, summaryPrefix);
    assert.match(result.stderr, /checked complete private replacement before refusing rename/);
    assert.match(result.stderr, /milestone report could not be written/);
    assert.equal(/step-summary temporary cleanup failed/.test(result.stderr), cleanupFailure);
    assert.equal(result.entries.filter((name) => name.startsWith('.recovery-summary-')).length, Number(cleanupFailure));
  });
}

test('step-summary delivery rejects a symlink, FIFO, or unsafe parent without following it', () => {
  const setups = [
    'mv "$GITHUB_STEP_SUMMARY" "$scratch/original"\nln -s "$scratch/original" "$GITHUB_STEP_SUMMARY"',
    'mv "$GITHUB_STEP_SUMMARY" "$scratch/original"\nmkfifo "$GITHUB_STEP_SUMMARY"',
    'mv "$GITHUB_STEP_SUMMARY" "$scratch/original"\nln -s "$scratch" "$scratch/linked"\n' +
      'GITHUB_STEP_SUMMARY="$scratch/linked/original"',
    'mv "$GITHUB_STEP_SUMMARY" "$scratch/original"\nGITHUB_STEP_SUMMARY="$scratch/missing/step-summary"',
  ];
  for (const setup of setups) {
    const result = runCase(setup + '\ntrap finish EXIT\nexit 0', 1, summaryFixture, undefined,
      { 'step-summary': summaryPrefix, usage: summaryUsage });
    assert.match(result.stderr, /milestone report could not be written/);
    assert.doesNotMatch(result.entries.join('\n'), /\.recovery-summary-/);
    assert.equal(result.summary, null);
    assert.deepEqual(result.original, summaryPrefix);
  }
});

test('real step-summary failure preserves earlier recovery status and independent cleanup failure', () => {
  const result = runCase('trap finish EXIT\ncleanup_status=1\nexit 47', 47, summaryFixture, summaryPrefix.length + 20,
    { 'step-summary': summaryPrefix, usage: summaryUsage });
  assert.deepEqual(result.summary, summaryPrefix);
  assert.match(result.stderr, /resource cleanup failed independently/);
  assert.match(result.stderr, /milestone report could not be written/);
  assert.deepEqual(result.entries, ['step-summary', 'usage']);
});
