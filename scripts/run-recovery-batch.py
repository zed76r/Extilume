"""固定恢复或退出诊断单轮；prepare只构建隔离候选，run须绑定现场清单及已有授权。"""
import argparse
from contextlib import ExitStack
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import select
import shutil
import subprocess
import sys
import time
import uuid

spec = importlib.util.spec_from_file_location('batch_gate', Path(__file__).with_name('recovery-batch-gate.py'))
G = importlib.util.module_from_spec(spec)
spec.loader.exec_module(G)
D = G.D
SCOPE = 'normal-recovery-single-batch-v2'
EXIT_SCOPE = 'exit-provenance-single-batch-v1'
UNATTENDED_EXIT_SCOPE = 'exit-machine-evidence-single-batch-v1'
CONFIRMED_C_SLEEP_SCOPE = 'confirmed-c-sleep-single-batch-v1'
CONFIRMED_C_EXIT_SCOPE = 'confirmed-c-direct-exit-single-batch-v1'
OBSERVED_C_SLEEP_SCOPE = 'confirmed-observed-c-sleep-single-batch-v1'
STABLE_HELPER_LOSS_SCOPE = 'stable-helper-loss-single-batch-v1'
PHYSICAL_UNPLUG_SCOPE = 'physical-unplug-single-batch-v1'
INITIAL_OWNER_LOSS_SCOPE = 'initial-owner-loss-single-batch-v1'
INITIAL_OWNER_COMPLETE_SCOPE = 'initial-owner-complete-single-batch-v1'
WAKE_RESTORATION_OWNER_SCOPE = 'wake-restoration-owner-loss-single-batch-v1'
WAKE_OWNER_COMPLETE_SCOPE = 'wake-owner-complete-single-batch-v1'
FIRST_SUCCESS_OWNER_SCOPE = 'first-success-owner-loss-single-batch-v1'
STABLE_OWNER_SCOPE = 'stable-owner-loss-single-batch-v1'
PAUSED_SLEEP_SCOPE = 'manual-pause-sleep-single-batch-v1'
WAITING_STOP_SCOPE = 'wake-wait-stop-single-batch-v1'
PRIMARY_RETURN_SCOPE = 'return-to-external-primary-single-batch-v1'
SLEEP_STOPS = {PAUSED_SLEEP_SCOPE: 'manual-pause', WAITING_STOP_SCOPE: 'wake-wait'}
APPLIED_OWNER_PHASES = {FIRST_SUCCESS_OWNER_SCOPE: 'first-success', STABLE_OWNER_SCOPE: 'stable'}
OWNER_PREFIXES = {INITIAL_OWNER_LOSS_SCOPE: 'f3', INITIAL_OWNER_COMPLETE_SCOPE: 'f4',
                  WAKE_OWNER_COMPLETE_SCOPE: 'f2', WAKE_RESTORATION_OWNER_SCOPE: 'f1',
                  **{scope: 'applied-owner' for scope in APPLIED_OWNER_PHASES}}
WAKE_OWNER_SCOPES = (WAKE_RESTORATION_OWNER_SCOPE, WAKE_OWNER_COMPLETE_SCOPE)
INITIAL_OWNER_SCOPES = (INITIAL_OWNER_LOSS_SCOPE, INITIAL_OWNER_COMPLETE_SCOPE)
OWNER_COMPLETE_SCOPES = (INITIAL_OWNER_COMPLETE_SCOPE, *WAKE_OWNER_SCOPES)
UNPLUG_EXIT_ACTION = 'quit-restored-unplug'
INITIAL_OWNER_EXIT_ACTION = 'quit-restored-initial-owner'
WAKE_OWNER_EXIT_ACTION = 'quit-restored-wake-owner'
HELPER_CLOSEOUT_SCOPE = 'stable-helper-loss-record-closeout-v1'
HELPER_EXIT_SCOPE = 'stable-helper-loss-app-exit-v1'
HELPER_EXIT_ACTION = 'quit-cleared-helper-fault'
OBSERVED_C_SCOPES = (OBSERVED_C_SLEEP_SCOPE, WAKE_RESTORATION_OWNER_SCOPE)
CONFIRMED_C_SCOPES = (CONFIRMED_C_SLEEP_SCOPE, CONFIRMED_C_EXIT_SCOPE, *OBSERVED_C_SCOPES)
EXIT_SCOPES = (EXIT_SCOPE, UNATTENDED_EXIT_SCOPE, STABLE_HELPER_LOSS_SCOPE, PHYSICAL_UNPLUG_SCOPE,
               *INITIAL_OWNER_SCOPES, *APPLIED_OWNER_PHASES, PRIMARY_RETURN_SCOPE)
SCOPE_ACTIONS = {SCOPE: G.ACTIONS, EXIT_SCOPE: G.EXIT_ACTIONS, UNATTENDED_EXIT_SCOPE: G.EXIT_ACTIONS,
                 CONFIRMED_C_SLEEP_SCOPE: G.ACTIONS, CONFIRMED_C_EXIT_SCOPE: G.CONFIRMED_C_EXIT_ACTIONS,
                 OBSERVED_C_SLEEP_SCOPE: G.ACTIONS, STABLE_HELPER_LOSS_SCOPE: ('start', 'lose-helper'),
                 PHYSICAL_UNPLUG_SCOPE: ('start', 'observe-unplug', UNPLUG_EXIT_ACTION),
                 INITIAL_OWNER_LOSS_SCOPE: ('start',), INITIAL_OWNER_COMPLETE_SCOPE: ('start',),
                 WAKE_RESTORATION_OWNER_SCOPE: G.ACTIONS, WAKE_OWNER_COMPLETE_SCOPE: G.ACTIONS[:-1],
                 PAUSED_SLEEP_SCOPE: G.PAUSED_SLEEP_ACTIONS, WAITING_STOP_SCOPE: G.ACTIONS,
                 PRIMARY_RETURN_SCOPE: G.PRIMARY_RETURN_ACTIONS,
                 **{scope: ('start', 'lose-owner') for scope in APPLIED_OWNER_PHASES}}
SHARED_BRANCHES = {
    'H7-H9': STABLE_HELPER_LOSS_SCOPE, 'H4-H6': FIRST_SUCCESS_OWNER_SCOPE, 'H1-H3': STABLE_OWNER_SCOPE,
    'F3': INITIAL_OWNER_LOSS_SCOPE, 'F4': INITIAL_OWNER_COMPLETE_SCOPE, 'F2': WAKE_OWNER_COMPLETE_SCOPE,
    'F1': WAKE_RESTORATION_OWNER_SCOPE, 'F5': PHYSICAL_UNPLUG_SCOPE,
    'S5-pause': PAUSED_SLEEP_SCOPE, 'S6-wait-stop': WAITING_STOP_SCOPE,
    'mode-return': PRIMARY_RETURN_SCOPE,
}
PENDING_BRANCHES = (
    'S1', 'S2', 'S3', 'S4', 'S5-fault', 'S5-stop', 'S6-restore-stop', 'S6-reapply-stop',
    'S6-wait-power', 'S6-restore-power', 'S6-reapply-power', 'S7-info', 'S7-blind', 'S7-link',
)
SHARED_BATCHES = (1, 2, 3)
SPECIAL_LIMITS = {
    'maximumHelperFaults': ((STABLE_HELPER_LOSS_SCOPE,), 'helper-loss-limit-mismatch'),
    'maximumPhysicalUnplugs': ((PHYSICAL_UNPLUG_SCOPE,), 'unplug-limit-mismatch'),
    'maximumInitialOwnerFaults': ((INITIAL_OWNER_LOSS_SCOPE,), 'initial-owner-fault-limit-mismatch'),
    'maximumAppliedOwnerFaults': (APPLIED_OWNER_PHASES, 'applied-owner-fault-limit-mismatch'),
    'maximumInitialOwnerCompleteFaults': ((INITIAL_OWNER_COMPLETE_SCOPE,), 'owner-complete-fault-limit-mismatch'),
    'maximumWakeRestorationOwnerFaults': ((WAKE_RESTORATION_OWNER_SCOPE,), 'wake-restoration-owner-fault-limit-mismatch'),
    'maximumWakeOwnerCompleteFaults': ((WAKE_OWNER_COMPLETE_SCOPE,), 'wake-owner-complete-fault-limit-mismatch'),
    'maximumPrimaryReturns': ((PRIMARY_RETURN_SCOPE,), 'primary-return-limit-mismatch'),
}
APP_IMAGE = 'Extilume.app/Contents/MacOS/Extilume'
DEFAULT_RESCUE_ACTIONS = ('normal-quit-once', 'user-takes-over')
SCOPE_RESCUE_ACTIONS = {
    STABLE_HELPER_LOSS_SCOPE: ('normal-quit-once-before-fault', 'user-takes-over'),
    PHYSICAL_UNPLUG_SCOPE: ('normal-quit-once-before-fault', 'verified-quit-once-after-reconnect', 'user-takes-over'),
    **{scope: ('normal-quit-once-before-fault', 'verified-quit-once-after-initial-owner-fault', 'user-takes-over')
       for scope in (*INITIAL_OWNER_SCOPES, *APPLIED_OWNER_PHASES)},
    **{scope: ('normal-quit-once-before-fault', 'verified-quit-once-after-wake-owner-fault', 'user-takes-over')
       for scope in WAKE_OWNER_SCOPES},
}
TOOLS = ('run-recovery-batch.py', 'recovery-batch-gate.py', 'diagnose-recovery-baseline.py',
         'calibrate-recovery-clock.py', 'verify-guard-interleavings.py', 'verify-guard-drill.py')
OWNER_COMPLETE_TOOL = 'scripts/recovery-owner-complete.py'
OWNER_COMPLETE_MAP = 'owner-complete-site.json'
APP_ACTIONS = frozenset(('apply-externalOnly', 'apply-externalPrimary', 'disable-external', 'restore-external',
                         'retry', 'retry-recovery', 'restore-for-configuration', 'confirm-configuration', 'quit'))
DIALOG = '''on run argv
    try
        set normalButton to item 3 of argv
        set answer to display dialog (item 1 of argv) with title "Extilume 单轮确认" buttons {"异常", "救援", normalButton} default button 1 giving up after ((item 2 of argv) as integer)
        if gave up of answer then return "cancel"
        if button returned of answer is normalButton then return "normal"
        if button returned of answer is "救援" then return "rescue"
        return "abnormal"
    on error
        return "cancel"
    end try
end run'''


def recovery_is_blocked(reply, *states):
    return (reply.get('selectedMode') == reply.get('stateMode') == 'externalOnly'
            and reply.get('requiresExplicitActivation') is False
            and any(reply.get('sessionState') == {state: {}} for state in states)
            and reply.get('actions') == ['retry-recovery'])


def validate_new_layout(initial, proposed):
    initial, proposed = D.signature(initial), D.signature(proposed)
    D.require(initial != proposed, 'distinct-confirmed-c-required')
    D.require(all(initial[role][key] == proposed[role][key] for role in initial
                  for key in ('identity', 'main', 'mode', 'rotation')), 'confirmed-c-identity-or-mode-changed')


def load_owner_complete_debugger(bundle, digest=None):
    package = Path(subprocess.check_output(['/usr/bin/xcrun', 'lldb', '-P'], text=True, timeout=5).strip()).resolve()
    D.require(package.is_dir(), 'owner-complete-debugger-unavailable')
    sys.path.insert(0, str(package))
    try:
        spec = importlib.util.spec_from_file_location('owner_complete', bundle / OWNER_COMPLETE_TOOL)
        observer = importlib.util.module_from_spec(spec)
        path = bundle / OWNER_COMPLETE_TOOL
        source = path.read_bytes()
        D.require(digest is None or hashlib.sha256(source).hexdigest() == digest, 'owner-complete-tool-source-unbound')
        exec(compile(source, str(path), 'exec'), vars(observer))
        D.require(Path(observer.lldb.__file__).resolve().is_relative_to(package), 'owner-complete-debugger-unbound')
        observer.debugserver = package.parent / 'debugserver'
        D.require(observer.debugserver.is_file(), 'owner-complete-debugserver-unavailable')
        return observer
    finally:
        sys.path.remove(str(package))


def check_debugger_child():
    # Run before any quota or state is created. Attach only to our inert signed child.
    bundle = Path(__file__).resolve().parents[1]
    manifest = D.CLOCK.load_private(bundle / 'manifest.json')
    D.require(manifest['scope'] in OWNER_COMPLETE_SCOPES and D.digest(bundle / 'manifest.json') == sys.argv[2],
              'owner-complete-check-unbound')
    adapter = load_owner_complete_debugger(bundle, manifest['files'][OWNER_COMPLETE_TOOL])
    branch = 'F1' if manifest['scope'] == WAKE_RESTORATION_OWNER_SCOPE else 'F4'
    site = frozen_owner_site(bundle / OWNER_COMPLETE_MAP, manifest)
    validate_owner_complete_site(bundle, site, branch)
    pid, reader, writer = map(int, sys.argv[3:])
    with os.fdopen(reader, 'rb') as source, os.fdopen(writer, 'wb', buffering=0) as commands:
        D.require(source.readline() == b'ready\n', 'owner-complete-check-not-ready')
        owner = G.read_process_identity(pid)
        D.require(owner['parentPID'] == os.getppid() and owner['executable'] == str(bundle / APP_IMAGE),
                  'owner-complete-check-unbound')
        with adapter.observe_owner(owner, site, branch) as observer:
            tracer = G.traced_owner_parent(owner, adapter.debugserver, G.read_process_identity)
            observer.debugger.SetAsync(True)
            D.require(observer.process.Continue().Success(), 'owner-complete-continue-failed')
            commands.write(b'verify\n')
            D.require(source.readline() == b'verified\n'
                      and G.traced_owner_parent(owner, adapter.debugserver, G.read_process_identity) == tracer,
                      'owner-complete-parent-changed')
        D.require(G.read_process_identity(pid) == owner, 'owner-complete-check-detach-unbound')
        commands.write(b'finish\n')


def preflight_owner_debugger(bundle, manifest_digest, tool_digest):
    try:
        adapter = load_owner_complete_debugger(bundle, tool_digest)
    except (ImportError, OSError) as error:
        raise RuntimeError('owner-complete-debugger-unavailable') from error
    # Keep the inert child under this supervisor even if the debugger subprocess stalls at attach.
    with subprocess.Popen([str(bundle / APP_IMAGE), '--batch-observer-check'], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        try:
            pipes = (child.stdout.fileno(), child.stdin.fileno())
            check = subprocess.run([sys.executable, '-I', '-B', '-c',
                "import runpy,sys; runpy.run_path(sys.argv[1])['check_debugger_child']()",
                str(bundle / 'scripts/run-recovery-batch.py'), manifest_digest, str(child.pid), *map(str, pipes)],
                pass_fds=pipes, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
            D.require(check.returncode == 0 and child.wait(timeout=1) == 0, 'owner-complete-check-failed')
        except subprocess.TimeoutExpired as error:
            raise RuntimeError('owner-complete-check-timeout') from error
        finally:
            if child.poll() is None:
                child.kill()
    return adapter


def frozen_owner_site(path, manifest):
    with D.CLOCK.private_file(path) as stream:
        data = stream.buffer.read(65537)
    D.require(len(data) <= 65536 and hashlib.sha256(data).hexdigest() == manifest['files'][OWNER_COMPLETE_MAP],
              'owner-complete-map-changed')
    return json.loads(data)


def validate_owner_complete_site(bundle, site, branch='F4'):
    image = bundle / 'Extilume.app/Contents/MacOS/Extilume'
    D.require(platform.machine() == 'arm64' and site['macOS'] == platform.mac_ver()[0]
              and site['appSHA256'] == D.digest(image)
              and uuid.UUID(site['nativeImageUUID']).int != 0 and uuid.UUID(site['arm64ImageUUID']).int != 0
              and uuid.UUID(site['nativeImageUUID']) != uuid.UUID(site['arm64ImageUUID']),
              'owner-complete-site-image-unbound')
    offsets = (site['callerOffsets'][branch], site['nativeBodyOffset'], site['nativeEntryOffset'])
    dispatch = site[branch.lower() + 'DispatchInstruction']
    D.require(all(type(offset) is int and 4 <= offset < 2**32 and offset % 4 == 0 for offset in offsets)
              and type(site['nativeInstruction']) is int and 0 < site['nativeInstruction'] < 2**32
              and type(dispatch) is int and dispatch & 0xFFFFFC1F == 0xD63F0000,
              'owner-complete-site-invalid')


class BatchMac(D.Mac):
    """复用只读witness/时钟/电源采集；进程白名单及截止归本批门禁。"""
    def __init__(self, bundle, field, gate):
        super().__init__(bundle, field)
        self.gate = gate
        self.session = self
        self.journal = gate.journal
        self.report = {}
        self.last_scan = None
        self.safety_deadline = None
        self.safety_requested_at = None
        self.registered_roles = set()
        self.observed_C = None
        self.helper_loss_started = None
        self.unplug_observation_start = None
        self.unplug_quit_requested_at = None
        self.initial_owner_quit_request = None
        self.initial_owner_quit_worker = None
        self.initial_owner_debugger = None
        self.owner_complete_site = None
        self.initial_owner_visual_process = None
        self.initial_owner_visual_buffer = b''
        self.wake_visual_at = None

    @property
    def deadline(self):
        return self.safety_deadline if self.safety_deadline is not None else self.gate.deadline

    def check_processes(self, daily):
        output = subprocess.run(['ps', '-axo', 'pid=,ppid=,uid=,stat=,args='],
                                capture_output=True, text=True, check=True, timeout=1).stdout
        rows = [row.split(None, 4) for row in output.splitlines() if row.strip()]
        D.require(all(len(row) == 5 for row in rows), 'invalid-process-observation')
        if 'app' in self.gate.roles:
            parents = {int(row[0]): int(row[1]) for row in rows}
            def depth(row):
                parent = int(row[1])
                for level in range(3):
                    if parent == self.gate.roles['app']['pid']:
                        return level
                    parent = parents.get(parent)
                return 3
            rows.sort(key=depth)
        for pid, parent, uid, state, arguments in rows:
            if state.startswith('Z'):
                continue
            pid, parent = int(pid), int(parent)
            expected = self.children.get(pid)
            if expected is not None and expected[0] is not None and expected[0].poll() is not None:
                expected = None
            if expected is not None:
                image = self.pid_path(pid)
                D.require(image is None or (int(uid) == os.getuid() and image == expected[1]), 'process-image-mismatch')
                if image is not None and expected[0] is None:
                    bindings = [value for value in self.gate.roles.values() if value['pid'] == pid]
                    if self.initial_owner_quit_worker and self.initial_owner_quit_worker['pid'] == pid:
                        bindings.append(self.initial_owner_quit_worker)
                    D.require(len(bindings) == 1, 'unexpected-controller')
                    G.process_has_exited(bindings[0])  # Also rejects PID reuse by the same executable.
                continue
            if not any(name in arguments for name in ('Extilume', 'extilume-probe', 'native-primary-preparation')):
                continue
            image = self.pid_path(pid)
            if image is None or Path(image).name not in ('Extilume', 'extilume-probe', 'native-primary-preparation'):
                continue
            parents = [role for role, binding in self.gate.roles.items() if binding['pid'] == parent]
            verifier = self.initial_owner_quit_worker
            if verifier and verifier['pid'] == parent:
                parents.append('verifier')
            D.require(len(parents) == 1, 'unexpected-controller')
            binding = verifier if parents[0] == 'verifier' else self.gate.roles[parents[0]]
            directory = self.bundle / 'state/internal-session'
            starting_role = None
            if parents[0] == 'app' and arguments == f"{image} --internal-app-session {directory} {parent} 198":
                starting_role = 'owner'
            elif parents[0] == 'owner' and arguments == f"{image} --display-guard {directory} 198":
                starting_role = 'helper'
            initial_owner_quit_worker = (starting_role == 'owner'
                              and self.initial_owner_quit_request is not None)
            if starting_role is not None and not initial_owner_quit_worker:
                D.require(self.gate.next_action == 1 and 'start' in self.gate.dispatched_controls
                          and starting_role not in self.gate.roles, 'unexpected-controller')
            flags = ('--display-snapshot', '--active-display-snapshot', '--internal-display-snapshot', '--external-display-snapshot')
            D.require(image == binding['executable'] and (starting_role is not None or arguments in
                      [f"{image} {flag} 198" for flag in flags]), 'unexpected-controller')
            try:
                observed = G.read_process_identity(pid)
            except RuntimeError:
                if G._query_process_info(pid) is None:
                    continue  # This exact read-only child exited during the finite process sample.
                raise
            checkpoint = 'parent-binding'
            try:
                if parents[0] == 'verifier':
                    D.require(self.initial_owner_quit_request is not None
                              and G.process_key(G.read_process_identity(parent)) == G.process_key(verifier),
                              'initial-owner-quit-worker-unbound')
                    self.gate.check_roles(('app',))
                elif parents[0] == 'helper' and self.report.get('faultHandoffRequired'):
                    self.gate.check_recovering_helper()
                else:
                    self.gate.check_roles((parents[0],))
                checkpoint = 'child-binding'
                D.require(observed['parentPID'] == parent and observed['executable'] == image
                          and observed['uid'] == int(uid) == os.getuid(), 'native-witness-unbound')
                checkpoint = 'child-second-read'
                if starting_role is None:
                    confirmed = G.read_process_identity(pid, known_witness=observed)
                    if confirmed is None:
                        self.journal.append(dict(event='native-witness-exited-during-scan', parentRole=parents[0]))
                        continue
                else:
                    confirmed = G.read_process_identity(pid)
                D.require(G.process_key(confirmed) == G.process_key(observed), 'native-witness-unbound')
            except RuntimeError:
                self.journal.append(dict(event='process-observation-rejected', checkpoint=checkpoint, parentRole=parents[0]))
                raise
            if initial_owner_quit_worker:
                prefix = 'f5' if self.field['scope'] == PHYSICAL_UNPLUG_SCOPE else OWNER_PREFIXES[self.field['scope']]
                D.require(self.initial_owner_quit_worker is None
                          and D.CLOCK.load_private(self.gate.native_budget_directory / (prefix + '-quit-consumed.json'))
                          == self.initial_owner_quit_request, 'initial-owner-quit-worker-unbound')
                self.initial_owner_quit_worker = observed
                self.children[pid] = (None, image)
                self.journal.append(dict(event='initial-owner-quit-worker-observed'))
            elif starting_role is not None:
                self.gate.bind(starting_role, observed)
                self.children[pid] = (None, image)
                self.journal.append(dict(event='native-starting-role-bound', role=starting_role))
            else:
                self.journal.append(dict(event='native-witness-observed', parentRole=parents[0]))

    def tick(self, force=False):
        if self.safety_deadline is not None:
            if getattr(self, 'unplug_observation_start', None) is not None:
                self.observe_physical_unplug()
            elif self.helper_loss_started is None:
                D.require(self.now()[0] < self.safety_deadline, 'safety-observation-deadline')
            else:
                self.observe_helper_loss()
            return
        try:
            self.gate.tick()
            for role in ('owner', 'helper'):
                if role not in self.registered_roles and self.gate.native_budget_directory is not None:
                    path = self.gate.native_budget_directory / (role + '-process.json')
                    if path.exists():
                        if role == 'helper' and 'owner' not in self.gate.roles:
                            self.gate.bind_registered_process('owner')
                            self.registered_roles.add('owner')
                        self.gate.bind_registered_process(role)
                        self.registered_roles.add(role)
            for role in self.gate.roles.values():
                self.children.setdefault(role['pid'], (None, role['executable']))
            if self.gate.return_to_primary and self.gate.next_action == 2:
                self.gate.check_roles(('app',))
            elif (self.gate.next_action < len(self.gate.actions)
                    or ((self.gate.wake_owner_complete or self.gate.applied_owner_loss)
                        and self.gate.complete_fault_at is None)):
                self.gate.check_roles(tuple(self.gate.roles))
            for event in self.events():
                self.gate.observe_power(event, self.field['bootSession'])
            now, awake = self.now()
            if force or self.last_scan is None or awake - self.last_scan >= D.NS:
                D.require(self.last_scan is None or 0 <= awake - self.last_scan <= 3 * D.NS, 'observation-gap')
                self.check_processes(None)
                self.check_records()
                self.last_scan = self.now()[1]
                D.require(self.last_scan - awake <= D.NS, 'process-observation-slow')
            self.gate.tick()
        except BaseException:
            self.gate._latch_stop()
            raise

    def check_records(self):
        for entry in self.field['records']:
            if entry.get('absent') is True:
                D.check_absent_daily(entry)
            else:
                D.require(D.digest(entry['path']) == entry['sha256'], 'responsibility-changed')
                D.restored(D.CLOCK.load_private(entry['path']))

    def visual(self, message, normal_button='正常', *, checkpoint=None):
        self.tick()
        seconds = max(1, (self.deadline - self.now()[0]) // D.NS)
        process = subprocess.Popen(['/usr/bin/osascript', '-e', DIALOG, message, str(seconds), normal_button],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while process.poll() is None:
                self.wait()
            output, _ = process.communicate(timeout=.5)
            self.tick()
            D.require(process.returncode == 0 and len(output) <= 32, 'human-dialog-failed')
            answer = output.decode().strip()
            event = 'layout-adjustment' if normal_button == '已调整' else 'human-observation'
            observation = dict(event=event, answer=answer)
            if checkpoint is not None:
                observation.update(checkpoint=checkpoint, continuousNs=self.now()[0])
            self.journal.append(observation)
            D.require(answer == 'normal', 'physical-anomaly-or-unconfirmed')
            return observation
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=1)
            process.stdout.close()

    @property
    def active_C(self):
        # Only the completed start → restore → confirm-user sequence changes the recovery target.
        if 'expectedInitialC' in self.field and self.gate.confirmed_requests < 3:
            return self.field['expectedInitialC']
        if self.field.get('scope') in OBSERVED_C_SCOPES:
            return self.observed_C
        return self.field['expectedC']

    def observe_adjusted_C(self):
        proposed = self.witness('--display-snapshot')
        validate_new_layout(self.field['expectedInitialC'], proposed)
        return proposed

    def read_C(self, phase, expected=None, *, external_main=False):
        expected = D.signature(self.active_C if expected is None else expected)
        if external_main:
            x, y = expected['physical']['x'], expected['physical']['y']
            for role, item in expected.items():
                item.update(x=item['x'] - x, y=item['y'] - y, main=role == 'physical')
        snapshots = []
        for index in (1, 2):
            self.tick(force=True)
            value = self.witness('--display-snapshot')
            D.save_new(self.bundle / f'{phase}-{index}.json', value)
            D.require(D.signature(value, main='physical' if external_main else 'builtIn') == expected, 'c-or-mode-mismatch')
            snapshots.append(value)
        inner = next(d for d in snapshots[-1]['displays'] if D.WIRE.identity_case(d['identity']) == 'builtIn')
        reply = self.witness('--internal-display-snapshot', dict(identity=inner['identityUUID'],
            numericIDHint=inner['id'], hardwareIdentity=self.field['internalHardwareIdentity']))
        D.save_new(self.bundle / f'{phase}-internal.json', reply)
        state = reply.get('state', {}).get('_0', {})
        D.require(state.get('isBuiltIn') is True and state.get('isOnline') is True and state.get('isActive') is True
                  and state.get('id') == inner['id'] and state.get('hardwareIdentity') == self.field['internalHardwareIdentity']
                  and str(uuid.UUID(state['identityUUID'])) == str(uuid.UUID(inner['identityUUID']))
                  and str(uuid.UUID(state['reportedIdentityUUID'])) == str(uuid.UUID(inner['identityUUID'])),
                  'internal-identity-unverified')
        self.tick()
        return snapshots, reply

    def wait_application(self, action):
        expected = 'applied' if action in ('start', 'sleep') else 'manualConfiguration'
        endpoints = {'start': 'disableFinished', 'restore': 'pauseVerificationFinished',
                     'confirm-user': 'configurationConfirmationFinished', 'sleep': 'disableFinished'}
        while True:
            self.tick()
            reply = self.gate.control_application('status')
            events = self.gate.native_events[self.gate.request_event_start:]
            if (reply.get('sessionState') == {expected: {}}
                    and any(e['role'] == 'controller' and e['stage'] == endpoints[action] for e in events)
                    and set(self.gate.roles) == set(G.ROLES)
                    and {'owner', 'helper'} <= self.registered_roles):
                return reply
            self.wait()

    def sleep_and_verify(self, before):
        while self.gate.power_event is None or self.gate.wake is None:
            self.wait()
        after = self.capture('after')
        evidence = self.stop_recorder()
        if self.field.get('scope') in SLEEP_STOPS:
            self.gate.verify_sleep_interval(before, after, evidence, self.field['probeSHA256'])
            return self.verify_wake_without_reapplication()
        requested_at = self.now()[0]
        self.journal.append(dict(event='independent-wake-read-started', continuousNs=requested_at))
        snapshot = self.witness('--display-snapshot')
        observed_at = self.now()[0]
        D.save_new(self.bundle / 'wake-independent.private.json', dict(
            requestedAtNanoseconds=requested_at, observedAtNanoseconds=observed_at, snapshot=snapshot))
        roles = [D.WIRE.identity_case(display['identity']) for display in snapshot['displays']]
        self.journal.append(dict(event='independent-wake-read-finished', requestedAtNanoseconds=requested_at,
            observedAtNanoseconds=observed_at, online=sum(display['isOnline'] is True for display in snapshot['displays']),
            active=sum(display['isActive'] is True for display in snapshot['displays']),
            builtIn=roles.count('builtIn'), physical=roles.count('physical')))
        if self.field.get('scope') == WAKE_OWNER_COMPLETE_SCOPE:
            self.gate.verify_sleep_interval(before, after, evidence, self.field['probeSHA256'])
            self.open_initial_owner_visual()
            return self.owner_complete_fault(confirmed=self.confirmed_before_sleep)
        reply = self.wait_application('sleep')
        self.gate.verify_sleep(before, after, evidence, reply, self.field['probeSHA256'])
        observation = self.confirm_wake_display(reply)
        if self.field.get('scope') == WAKE_RESTORATION_OWNER_SCOPE:
            self.wake_visual_at = observation['continuousNs']
        return True

    def verify_wake_without_reapplication(self):
        gate = self.gate
        waiting = gate.sleep_stop == 'wake-wait'
        target = 'wakeTopologyWaiting' if waiting else 'pauseVerificationFinished'
        expected = 'wakeRecovery' if waiting else 'manualConfiguration'
        while True:
            self.tick()
            stages = {e['stage'] for e in gate.native_events[gate.request_event_start:]
                      if e['role'] == 'controller' and e['continuousNs'] >= gate.wake}
            D.require(not (waiting and 'wakeTopologyReady' in stages)
                      and not stages.intersection({'wakeReapplicationStarted', 'disableStarted'}), 'wake-stop-stage-missed')
            if target in stages:
                reply = gate.control_application('status')
                if reply.get('sessionState') == {expected: {}}:
                    break
            self.wait()
        D.require(reply.get('result') == 'status' and reply.get('requiresExplicitActivation') is False
                  and reply.get('stateMode') == reply.get('selectedMode') == 'externalOnly', 'wake-stop-status-unbound')
        gate.check_app_actions(gate.sleep_stop, reply)
        gate.verify_wake_states(reply)
        self.report['wakeApplication'] = {k: reply[k] for k in (
            'sessionState', 'selectedMode', 'stateMode', 'requiresExplicitActivation', 'actions')}
        if not waiting:
            self.read_C('wake-paused')
        current = D.CLOCK.load_private(self.bundle / 'state/internal-session/recovery-record.json')
        D.require(G.record_key(current) == G.record_key(self.confirmed_before_sleep), 'sleep-stop-record-changed')
        return True

    def confirm_wake_display(self, reply):
        actions = reply.get('actions')
        if (isinstance(actions, list) and len(actions) <= len(APP_ACTIONS)
                and all(isinstance(action, str) and action in APP_ACTIONS for action in actions)
                and len(set(actions)) == len(actions)):
            observation = {key: reply[key] for key in ('sessionState', 'selectedMode', 'stateMode',
                                                      'requiresExplicitActivation', 'actions')}
            self.report['wakeApplication'] = observation
            self.journal.append(dict(event='wake-application', continuousNs=self.now()[0], **observation))
        return self.confirm_active_display_with_resources(
            '请确认：内屏已停用，外屏桌面正常且可操作。异常、已救援或超时将停止本轮。', phase='wake')

    def confirm_active_display_with_resources(self, message, *, phase):
        binding = self.gate.roles['helper']
        resources = dict(measurementAvailable=False)
        first = None
        try:
            first = G.sample_helper_resources(binding)
        except (OSError, RuntimeError):
            resources['reason'] = 'first-sample-unavailable'
        observation = self.visual(message, checkpoint=f'{phase}-active')
        if first is not None:
            try:
                last = G.sample_helper_resources(binding)
                resources = dict(measurementAvailable=True, **G.helper_resource_interval(first, last))
            except (OSError, RuntimeError):
                resources['reason'] = 'interval-unavailable'
        self.report[f'{phase}HelperResources'] = resources
        self.journal.append(dict(event=f'{phase}-helper-resources', **resources))
        return observation

    def fault_status(self):
        return self.handoff_app_control('status')

    def record_fault_permissions(self, reply, start):
        # Keep the App's first rendered restriction even though the status poll is made after restoration.
        first = reply.get('firstBlockedState')
        verified = (isinstance(first, dict) and recovery_is_blocked(first, 'recoveryIncomplete')
                    and first.get('appliedCheckmark') is False and type(first.get('continuousNs')) is int
                    and start <= first['continuousNs'] <= self.now()[0])
        self.report['firstFaultPermissionsVerified'] = verified
        if verified:
            self.report['firstFaultPermissionsUpperNs'] = first['continuousNs'] - start
            self.journal.append(dict(event='first-fault-application', **{k: first[k] for k in (
                'sessionState', 'stateMode', 'selectedMode', 'requiresExplicitActivation',
                'appliedCheckmark', 'actions', 'continuousNs')}))

    def handoff_app_control(self, action):
        D.require(action in ('status', HELPER_EXIT_ACTION)
                  or (action == UNPLUG_EXIT_ACTION and self.field['scope'] == PHYSICAL_UNPLUG_SCOPE)
                  or (action == INITIAL_OWNER_EXIT_ACTION and self.field['scope'] in (*INITIAL_OWNER_SCOPES, *APPLIED_OWNER_PHASES))
                  or (action == WAKE_OWNER_EXIT_ACTION and self.field['scope'] in WAKE_OWNER_SCOPES),
                  'handoff-control-invalid')
        self.tick()
        self.gate.check_roles(('app',))
        app = self.gate.roles['app']
        target = f"{app['pid']}:{app['startSeconds']}:{app['startMicroseconds']}"
        remaining = (self.deadline - self.now()[0]) / D.NS
        D.require(remaining > 0, 'application-status-deadline')
        command = [app['executable'], '--control', action, '--target-process', target]
        response = subprocess.run(command, capture_output=True, timeout=min(3, remaining))
        if action == 'status':
            self.gate.check_roles(('app',))
        self.tick()
        D.require(response.returncode == 0 and len(response.stdout) <= 65536, 'application-status-unconfirmed')
        reply = json.loads(response.stdout)
        D.require(isinstance(reply, dict) and reply.get('result') == ('status' if action == 'status' else 'accepted')
                  and reply.get('selectedMode') == reply.get('stateMode') == 'externalOnly',
                  'application-status-unconfirmed')
        return reply

    def finish_helper_exit(self, deadline, report):
        gate = self.gate
        self.safety_deadline = deadline
        self.helper_loss_started = None
        record = self.bundle / 'state/internal-session/recovery-record.json'

        def require_cleared_record():
            D.require(not os.path.lexists(record), 'helper-exit-record-present')

        def require_live_pipe():
            events, eof, error = gate.stream.take()
            D.require(not events and not eof and error is None, 'helper-exit-pipe-unverified')

        self.tick()
        self.children[gate.roles['app']['pid']] = (None, gate.roles['app']['executable'])
        D.require(gate.application_process.poll() is None and not gate.stream.eof
                  and all(G.process_has_exited(gate.roles[role]) for role in ('owner', 'helper')),
                  'helper-exit-original-app-or-roles-changed')
        require_cleared_record()
        require_live_pipe()
        self.check_records()
        self.check_processes(None)
        self.read_C('helper-exit-before')
        initial = self.handoff_app_control('status')
        D.require(recovery_is_blocked(initial, 'recoveryIncomplete'), 'helper-exit-unexpected-initial-status')
        report['applicationBeforeQuit'] = {key: initial[key] for key in
            ('sessionState', 'actions', 'selectedMode', 'stateMode', 'requiresExplicitActivation')}
        self.check_processes(None)
        self.check_records()
        require_cleared_record()
        require_live_pipe()
        self.journal.append(dict(event='consume-before-cleared-helper-fault-quit'))
        report['normalQuitRequested'] = True
        self.handoff_app_control(HELPER_EXIT_ACTION)
        while gate.application_process.poll() is None or not gate.stream.eof:
            self.wait()
        self.tick()
        events, eof, error = gate.stream.take()
        D.require(not events and eof and error is None and gate.application_process.poll() == 0
                  and all(G.process_has_exited(gate.roles[role]) for role in G.ROLES),
                  'helper-exit-process-or-pipe-unverified')
        report.update(processExitVerified=True, pipeEOF=True)
        self.check_processes(None)
        self.check_records()
        self.read_C('helper-exit-final')
        require_cleared_record()
        D.require(close_gate_evidence(gate), 'helper-exit-connection-evidence-incomplete')
        self.tick()
        report.update(softwareCVerified=True, completed=True, completedAtNanoseconds=self.now()[0])

    def observe_helper_loss(self):
        gate = self.gate
        events, eof, error = gate.stream.take()
        current = self.now()[0]
        D.require(gate.last_time <= current < self.safety_deadline, 'helper-loss-deadline')
        D.require(error is None and not eof and not self.events(), 'helper-loss-observation-interrupted')
        gate.last_time = current
        # Expected process exit is observed separately; native errors or another disable remain disqualifying.
        for event in events:
            gate._record_lifecycle(event, helper_loss_started=self.helper_loss_started)
            D.require(event['continuousNs'] >= self.helper_loss_started
                      and event.get('operation') != 'disable', 'unbound-helper-loss-event')

    def observe_physical_unplug(self):
        gate = self.gate
        current = self.now()[0]
        events, eof, error = gate.stream.take()
        D.require(gate.last_time <= current < self.safety_deadline, 'unplug-observation-deadline')
        D.require(error is None and not self.events() and (not eof or self.unplug_quit_requested_at is not None),
                  'unplug-observation-interrupted')
        gate.last_time = current
        for event in events:
            gate._record_lifecycle(event, unplug_started=self.unplug_observation_start)
            D.require(event['stage'] not in ('disableStarted', 'disableFinished', 'helperFaultExitObserved')
                      and event.get('operation') != 'disable', 'unplug-unexpected-native-action')

    def unplug_readback(self, hardware, inner, *, wait_for_absence):
        def clock():
            c0, c1, a0, _ = D.CLOCK.native_bounds(D.CLOCK.native_sample())
            return dict(bootSession=hardware['bootSession'], continuousBeforeNanoseconds=c0,
                        continuousAfterNanoseconds=c1, awakeNanoseconds=a0)

        while True:
            before = clock()
            snapshot = self.witness('--display-snapshot')
            displays = snapshot['displays']
            if not wait_for_absence or (len(displays) == 1 and
                    D.WIRE.identity_case(displays[0]['identity']) == 'builtIn' and displays[0]['isActive'] is True):
                break
            self.wait()
        sole_internal = len(displays) == 1 and D.WIRE.identity_case(displays[0]['identity']) == 'builtIn'
        hint = displays[0]['id'] if sole_internal else inner['id']
        state = self.witness('--internal-display-snapshot', dict(identity=inner['identityUUID'],
                             numericIDHint=hint, hardwareIdentity=hardware))
        return dict(start=before, end=clock(), snapshot=snapshot, internal=state)

    def collect_physical_unplug(self):
        gate, expected_C = self.gate, self.active_C
        D.require(self.field['scope'] == PHYSICAL_UNPLUG_SCOPE and gate.exit_only
                  and self.field['maximumPhysicalUnplugs'] == 1
                  and gate.next_action == gate.confirmed_requests == gate.native_disable_count == 1
                  and not gate.native_disable_pending and gate.dispatched_controls == {'start'}
                  and self.registered_roles == {'owner', 'helper'}, 'unplug-prefix-incomplete')
        hardware = self.field['internalHardwareIdentity']
        inner = next(d for d in expected_C['displays'] if D.WIRE.identity_case(d['identity']) == 'builtIn')
        expected_inner = D.signature(expected_C)['builtIn']
        owned = self.bundle / 'state/internal-session/recovery-record.json'
        record = D.CLOCK.load_private(owned)
        G.stable_helper_loss_record(expected_C, hardware, record)
        helper = gate.roles['helper']
        try:
            first_resource = G.sample_helper_resources(helper)
        except (OSError, RuntimeError):
            first_resource = None
        self.start_recorder()
        before = self.unplug_readback(hardware, inner, wait_for_absence=False)
        G.stable_helper_loss_displays(expected_C, hardware, before['snapshot'], before['internal'])
        self.report['f5StableHelperResources'] = dict(measurementAvailable=False)
        if first_resource is not None:
            try:
                self.report['f5StableHelperResources'] = dict(measurementAvailable=True,
                    **G.helper_resource_interval(first_resource, G.sample_helper_resources(helper)))
            except (OSError, RuntimeError):
                pass
        D.save_new(self.bundle / 'f5-stable-before.json', before)
        status = self.fault_status()
        D.require(status['sessionState'] == {'applied': {}} and status['requiresExplicitActivation'] is False,
                  'unplug-prefix-not-applied')
        gate.check_app_actions('before-fault', status)
        gate.check_roles(G.ROLES)
        self.tick(force=True)
        D.require(D.CLOCK.load_private(owned) == record and D.digest(self.probe) == self.field['probeSHA256'],
                  'unplug-prefix-changed')
        gate._latch_stop()
        self.journal.append(dict(event='consume-before-unplug-window', count=1))
        self.safety_deadline = gate.deadline
        self.unplug_observation_start = before['end']['continuousAfterNanoseconds']
        self.report['faultHandoffRequired'] = True
        self.observe_unplug_window(expected_C, hardware, inner, expected_inner, before)
        self.finish_physical_unplug(owned, record, expected_C, hardware)

    def observe_unplug_window(self, expected_C, hardware, inner, expected_inner, before):
        with D.CLOCK.private_file(self.bundle / 'f5-markers.jsonl', create=True) as log:
            process = subprocess.Popen([str(self.probe), '--record-connection-timing', '--wait-for-recovery-readback'],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.children[process.pid] = (process, str(self.probe))
            try:
                self.collect_unplug_readbacks(process, log, expected_C, hardware, inner, expected_inner, before)
            finally:
                process.stdin.close()
                process.stdout.close()
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=1)

    def collect_unplug_readbacks(self, process, log, expected_C, hardware, inner, expected_inner, before):
        pending = b''
        fd = process.stdout.fileno()
        os.set_blocking(fd, False)

        def read_event():
            nonlocal pending
            while b'\n' not in pending:
                self.tick()
                if select.select([fd], [], [], .05)[0]:
                    chunk = os.read(fd, 4096)
                    D.require(chunk and len(pending) + len(chunk) <= 4096, 'unplug-window-ended-or-invalid')
                    pending += chunk
            line, pending = pending.split(b'\n', 1)
            event = json.loads(line)
            log.write(json.dumps(event) + '\n')
            log.flush()
            return event

        def marker(action):
            event = read_event()
            D.require(event['type'] == 'manual-connection-marker' and event['clock'] == 'mach_continuous_time/ns'
                      and event['action'] == action and D.CLOCK.uint(event['continuousNs']) <= self.now()[0],
                      'unplug-markers-invalid')
            return event

        def release(instruction):
            self.tick()
            process.stdin.write(instruction)
            process.stdin.flush()

        started = read_event()
        D.require(started == dict(type='manual-connection-session', event='started', clock='mach_continuous_time/ns'),
                  'unplug-window-not-ready')
        arm = marker('unplug-armed')
        armed_at = arm['continuousNs']
        batch_deadline = self.safety_deadline
        D.require(self.unplug_observation_start <= armed_at < batch_deadline, 'unplug-markers-invalid')
        self.safety_deadline = min(batch_deadline, armed_at + 10 * D.NS)
        first = self.unplug_readback(hardware, inner, wait_for_absence=True)
        G.physical_unplug_readback(expected_inner, hardware, first)
        D.save_new(self.bundle / 'f5-detached-before-confirmation.json', first)
        release(b'confirm-unplug\n')
        confirmed = marker('unplug-confirmed')
        second = self.unplug_readback(hardware, inner, wait_for_absence=False)
        G.physical_unplug_readback(expected_inner, hardware, second)
        D.save_new(self.bundle / 'f5-detached-after-confirmation.json', second)
        self.tick()
        self.safety_deadline = batch_deadline
        status = self.fault_status()
        D.save_new(self.bundle / 'f5-detached-application.json', status)
        self.report['f5DetachedApplicationBlocked'] = recovery_is_blocked(
            status, 'recoveryIncomplete', 'quitFailed', 'quitWaitingForDisplays')
        release(b'arm-reconnect\n')
        reconnect = marker('reconnect-armed')
        connected = marker('reconnect-confirmed')
        evidence = dict(expectedC=expected_C, internalHardwareIdentity=hardware, observations=[before, first, second],
                        markers=[arm, confirmed, reconnect, connected])
        D.save_new(self.bundle / 'f5-unplug-evidence.json', evidence)
        self.report['f5Endpoint'] = G.physical_unplug_endpoint(evidence)
        D.require(read_event() == dict(type='manual-connection-session', event='completed'), 'unplug-window-ended-or-invalid')
        self.reap(process)
        self.tick()
        endpoint = self.report['f5Endpoint']
        invalidations = [e for e in self.gate.native_events if e['stage'] == 'firstConnectionInvalidation']
        self.report['f5NativeFaultCorrelated'] = (len(invalidations) == 1 and invalidations[0]['role'] == 'controller'
            and armed_at <= invalidations[0]['continuousNs'] <= endpoint['restorationVerifiedByNs'])
        self.read_C('f5-reconnected')
        self.report['f5ReconnectedCVerified'] = True

    def finish_physical_unplug(self, record_path, original, expected_C, hardware):
        gate = self.gate
        D.require(gate.physical_unplug and gate.stopped and self.unplug_quit_requested_at is None
                  and self.report['f5Endpoint']['endpointVerified'] is True
                  and self.report['f5NativeFaultCorrelated'] is True
                  and self.report['f5DetachedApplicationBlocked'] is True
                  and self.report['f5ReconnectedCVerified'] is True
                  and 'stop' not in gate.dispatched_controls, 'unplug-exit-not-ready')
        while not all(G.process_has_exited(gate.roles[role]) for role in ('owner', 'helper')):
            self.wait()
        while True:
            status = self.fault_status()
            D.require(recovery_is_blocked(status, 'recoveryIncomplete', 'quitFailed', 'quitWaitingForDisplays'),
                      'unplug-reconnected-application-not-blocked')
            if status.get('physicalUnplugQuitReady') is True:
                break
            self.wait()
        with D.CLOCK.private_file(record_path) as stream:
            record_bytes = stream.buffer.read()
        record = json.loads(record_bytes)
        expected_record = dict(original, phase='restored', layoutPending=False, sourceUnresolved=False,
                               independentGuardVerified=True,
                               internalDisplay=dict(original['internalDisplay'], pending=False))

        expected_key = G.record_key(expected_record)
        D.require(G.record_key(record) == expected_key, 'unplug-restored-record-unbound')
        D.save_new(self.bundle / 'f5-reconnected-application.json', status)
        snapshots, _ = self.read_C('f5-before-quit')
        self.check_processes(None)
        self.check_records()
        self.tick()
        app = {key: gate.roles['app'][key] for key in ('pid', 'startSeconds', 'startMicroseconds')}
        requested_at = self.now()[0]
        self.safety_deadline = min(self.safety_deadline, requested_at + 10 * D.NS)
        request = dict(app=app, requestedAtNanoseconds=requested_at, deadlineNanoseconds=self.safety_deadline,
                       recordSHA256=hashlib.sha256(record_bytes).hexdigest(),
                       reconnectedSnapshot=snapshots[-1])
        self.journal.append(dict(event='consume-before-f5-verified-quit', continuousNs=requested_at))
        gate.dispatched_controls.add('stop')
        self.unplug_quit_requested_at = requested_at
        D.save_new(gate.native_budget_directory / 'f5-quit-request.json', request)
        self.initial_owner_quit_request = request
        self.handoff_app_control(UNPLUG_EXIT_ACTION)
        while gate.application_process.poll() is None or not gate.stream.eof:
            self.wait()
        snapshots, internal = self.read_C('f5-after-quit')
        self.check_processes(None)
        self.check_records()
        self.tick()
        D.require(not os.path.lexists(record_path)
                  and D.CLOCK.load_private(gate.native_budget_directory / 'f5-quit-consumed.json') == request
                  and G.record_key(D.CLOCK.load_private(gate.native_budget_directory / 'restoration.json')['record']) == expected_key,
                  'unplug-exit-receipt-unbound')
        if self.initial_owner_quit_worker is not None:
            D.require(G.process_has_exited(self.initial_owner_quit_worker), 'initial-owner-quit-worker-still-running')
        gate.verify_restoration(expected_C, hardware, snapshots, internal, requested_at, self.now()[0])
        self.report['f5ExitVerified'] = True

    def open_initial_owner_visual(self):
        initial = (self.gate.initial_owner_loss or self.gate.initial_owner_complete) and self.gate.next_action == 0
        after_wake = (self.field.get('scope') == WAKE_RESTORATION_OWNER_SCOPE
                      and self.gate.confirmed_requests == 4 and self.wake_visual_at is not None)
        reapplying = (self.field.get('scope') == WAKE_OWNER_COMPLETE_SCOPE
                      and self.gate.confirmed_requests == 3 and self.gate.next_action == 4
                      and self.gate.wake is not None)
        applied = (self.field.get('scope') in APPLIED_OWNER_PHASES
                   and self.gate.confirmed_requests == self.gate.next_action == 1)
        helper = (self.field.get('scope') == STABLE_HELPER_LOSS_SCOPE
                  and self.gate.confirmed_requests == self.gate.next_action == 1)
        D.require((initial or after_wake or reapplying or applied or helper)
                  and self.initial_owner_visual_process is None
                  and D.digest(self.probe) == self.field['probeSHA256'], 'initial-owner-visual-start-invalid')
        started = self.now()[0]
        process = subprocess.Popen([str(self.probe), '--confirm-batch-recovery'], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.initial_owner_visual_process = process
        self.children[process.pid] = (process, str(self.probe))
        os.set_blocking(process.stdout.fileno(), False)
        event = self.read_initial_owner_visual(min(self.deadline, started + 10 * D.NS))
        D.require(event is not None and event['event'] == 'ready' and started <= event['continuousNs'],
                  'initial-owner-visual-not-ready')
        self.journal.append(dict(event='initial-owner-confirmation-probe-ready', continuousNs=event['continuousNs']))

    def read_initial_owner_visual(self, deadline):
        fd = self.initial_owner_visual_process.stdout.fileno()
        while True:
            if self.now()[0] >= deadline:
                return None
            self.tick()
            remaining = deadline - self.now()[0]
            if remaining <= 0:
                return None
            if b'\n' in self.initial_owner_visual_buffer:
                line, self.initial_owner_visual_buffer = self.initial_owner_visual_buffer.split(b'\n', 1)
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    raise RuntimeError('initial-owner-visual-event-invalid') from None
                D.require(isinstance(event, dict) and set(event) == {'event', 'clock', 'continuousNs'}
                          and event['event'] in ('ready', 'presented', 'confirmed', 'cancelled')
                          and event['clock'] == 'mach_continuous_time/ns'
                          and type(event['continuousNs']) is int and 0 <= event['continuousNs'] <= self.now()[0],
                          'initial-owner-visual-event-invalid')
                return event
            if select.select([fd], [], [], min(.05, remaining / D.NS))[0]:
                chunk = os.read(fd, 1024)
                if not chunk:
                    return None
                self.initial_owner_visual_buffer += chunk
                D.require(len(self.initial_owner_visual_buffer) <= 1024, 'initial-owner-visual-event-too-large')

    def require_initial_owner_visual_waiting(self):
        process = self.initial_owner_visual_process
        D.require(process is not None and process.poll() is None and not self.initial_owner_visual_buffer
                  and not select.select([process.stdout.fileno()], [], [], 0)[0], 'initial-owner-visual-ended-before-fault')

    def confirm_initial_owner_visual(self, deadline):
        process = self.initial_owner_visual_process
        released = self.now()[0]
        if released >= deadline:
            self.report['confirmationOutcome'] = 'readback-deadline'
            return None
        try:
            with process.stdin as stream:
                stream.write(f'readback-ready {deadline}\n'.encode('ascii'))
        except BrokenPipeError:
            self.report['confirmationOutcome'] = 'probe-closed'
            return None
        self.journal.append(dict(event='initial-owner-confirmation-window-released', continuousNs=released,
                                 deadlineNs=deadline))
        presented = None
        event = self.read_initial_owner_visual(deadline)
        if event is not None and event['event'] == 'presented':
            presented = event['continuousNs']
            D.require(released <= presented < deadline, 'initial-owner-visual-outside-window')
            self.report['confirmationPresentedAtNs'] = presented
            self.journal.append(dict(event='initial-owner-confirmation-window-presented', continuousNs=presented))
            event = self.read_initial_owner_visual(deadline)
        if event is not None:
            D.require((presented if presented is not None else released) <= event['continuousNs'] < deadline,
                      'initial-owner-visual-outside-window')
            D.require(event['event'] == 'cancelled' or (event['event'] == 'confirmed'
                      and presented is not None and presented < event['continuousNs']), 'initial-owner-visual-order-invalid')
            self.report['confirmationOutcome'] = event['event']
        else:
            self.report['confirmationOutcome'] = 'no-answer' if presented is not None else 'presentation-unverified'
            if process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
        return event

    def initial_owner_preparation(self, name, prefix, confirmed=None):
        gate = self.gate
        applied = name == 'applied-owner'
        if applied:
            D.require(gate.applied_owner_loss == APPLIED_OWNER_PHASES[self.field['scope']]
                      and gate.confirmed_requests == gate.next_action == gate.native_disable_count == 1
                      and not gate.native_disable_pending and gate.dispatched_controls == {'start'},
                      'applied-owner-prefix-incomplete')
        elif confirmed is None:
            D.require(gate.verifying and gate.next_action == 1
                      and gate.confirmed_requests == gate.native_disable_count == 0
                      and gate.dispatched_controls == {'start'}, 'initial-owner-fault-prefix-incomplete')
        else:
            D.require(gate.verifying and gate.next_action == 4 and gate.confirmed_requests == 3
                      and gate.native_disable_count == 1 and not gate.native_disable_pending
                      and gate.dispatched_controls == {'start', 'restore', 'confirm-user'},
                      'wake-owner-fault-prefix-incomplete')
        directory = gate.native_budget_directory
        ready_path = directory / (name + '-ready.json')
        record_path = self.bundle / 'state/internal-session/recovery-record.json'
        while not ready_path.exists():
            self.wait()
        self.tick(force=True)
        with D.CLOCK.private_file(ready_path) as stream:
            preparation_bytes = stream.buffer.read(1_048_577)
        D.require(len(preparation_bytes) <= 1_048_576, 'initial-owner-preparation-too-large')
        preparation = json.loads(preparation_bytes)
        prepared_at = D.CLOCK.uint(preparation['readyAtNanoseconds'])
        D.require(gate.requested_at <= prepared_at <= gate.last_time
                  and set(gate.roles) == set(G.ROLES) and self.registered_roles == {'owner', 'helper'},
                  'initial-owner-preparation-unbound')
        gate.check_roles(G.ROLES)
        for role in G.ROLES:
            D.require(preparation[role] == {key: gate.roles[role][key]
                      for key in ('pid', 'startSeconds', 'startMicroseconds')}, 'initial-owner-preparation-unbound')
        original = preparation['owned' if applied else 'applying']
        if applied:
            first = D.CLOCK.uint(D.CLOCK.load_private(directory / 'initial-consumed.json'))
            D.require(preparation['phase'] == gate.applied_owner_loss and original['generation'] == 1
                      and gate.requested_at <= first <= prepared_at and not os.path.lexists(directory / 'wake-consumed.json'),
                      'applied-owner-preparation-unbound')
            self.check_applied_display(original, prefix + '-active')
        elif confirmed is None:
            G.initial_owner_applying_record(self.active_C, self.field['internalHardwareIdentity'], original)
        else:
            G.wake_owner_applying_record(self.active_C, self.field['internalHardwareIdentity'], original, confirmed)
            gate.verify_wake_preparation(preparation)
            deadline = min(gate.deadline, preparation['configurationReadyAtNanoseconds'] + 10 * D.NS)
            while not gate.verify_wake_states(gate.control_application('status')):
                D.require(self.now()[0] < deadline, 'owner-complete-preparation-expired')
                self.wait()
            D.require(self.now()[0] < deadline, 'owner-complete-preparation-expired')
        if not applied:
            self.read_C(prefix + '-before-fault')
        digest = hashlib.sha256(preparation_bytes).hexdigest()
        D.require(G.record_key(D.CLOCK.load_private(record_path)) == G.record_key(original)
                  and D.digest(ready_path) == digest,
                  'initial-owner-preparation-changed')
        gate.check_roles(G.ROLES)
        self.tick(force=True)
        return preparation, prepared_at, digest

    def initial_owner_fault(self):
        gate = self.gate
        D.require(gate.initial_owner_loss, 'initial-owner-fault-prefix-incomplete')
        preparation, prepared_at, digest = self.initial_owner_preparation('initial-owner-fault', 'f3')
        before = D.CLOCK.native_bounds(D.CLOCK.native_sample())
        D.require(prepared_at <= before[0] and before[1] < min(gate.deadline, prepared_at + 10 * D.NS),
                  'initial-owner-preparation-expired')
        request = self.publish_owner_fault('initial-owner-fault', digest, before)
        return self.verify_owner_exit(preparation, request, before, applied=False)

    def applied_owner_fault(self):
        gate = self.gate
        preparation, ready_at, digest = self.initial_owner_preparation('applied-owner', 'applied-owner')
        stable = gate.applied_owner_loss == 'stable'
        confirmed_at = None
        if stable:
            confirmation = self.confirm_active_display_with_resources(
                '请确认内屏已停用且外屏可操作。确认后执行一次主控失效，双屏恢复后请立即确认。', phase='stable')
            confirmed_at = D.CLOCK.uint(confirmation['continuousNs'])
            D.require(confirmation['answer'] == 'normal' and ready_at <= confirmed_at <= self.now()[0],
                      'applied-owner-confirmation-unbound')
        self.open_initial_owner_visual()
        if stable:
            self.check_applied_display(preparation['owned'], 'applied-owner-stable')

        def dispatch():
            self.tick(force=True)
            original = D.CLOCK.load_private(self.bundle / 'state/internal-session/recovery-record.json')
            D.require(G.record_key(original) == G.record_key(preparation['owned'])
                      and D.digest(gate.native_budget_directory / 'applied-owner-ready.json') == digest
                      and not gate.native_disable_pending and gate.native_disable_count == 1
                      and not any(e['stage'] == 'restorationStarted' for e in gate.native_events),
                      'applied-owner-preparation-changed')
            gate.stop_native_budget(exclusive=True)
            nonlocal before, request
            before = D.CLOCK.native_bounds(D.CLOCK.native_sample())
            D.require((confirmed_at if stable else ready_at) <= before[0], 'applied-owner-phase-missed')
            request = self.publish_owner_fault('applied-owner', digest, before, confirmed_at=confirmed_at)
            return True

        before = request = None
        gate.request('lose-owner', dispatch, lambda: self.verify_owner_exit(preparation, request, before, applied=True))

    def publish_owner_fault(self, name, digest, before, *, confirmed_at=None):
        gate = self.gate
        directory = gate.native_budget_directory
        request = dict(preparationSHA256=digest, requestedAtNanoseconds=before[0])
        if confirmed_at is not None:
            request['stableConfirmedAtNanoseconds'] = confirmed_at
        pending = directory / ('.' + name + '-authorized.pending')
        D.save_new(pending, request)
        self.journal.append(dict(event='consume-before-' + name, continuousLowerNs=before[0]))
        gate.check_roles(G.ROLES)
        self.tick()
        self.require_initial_owner_visual_waiting()
        D.require(self.now()[0] < min(gate.deadline, before[0] + 10 * D.NS), 'owner-fault-publish-expired')
        if name == 'applied-owner':
            gate.complete_fault_at = before[0]
        self.report['faultHandoffRequired'] = True
        os.link(pending, directory / (name + '-authorized.json'), follow_symlinks=False)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

        return request

    def wait_for_helper_recovery(self, stage, requested_at, deadline):
        gate = self.gate
        # waitpid and the pipe reader run independently, even after both processes have exited.
        while not (any(e['stage'] == stage for e in gate.native_events)
                   and any(e['role'] == 'helper' and e['stage'] == 'restorationVerified'
                           and e['continuousNs'] >= requested_at for e in gate.native_events)
                   and all(G.process_has_exited(gate.roles[role]) for role in ('owner', 'helper'))):
            D.require(self.now()[0] < deadline and not gate.stream.eof, 'owner-fault-recovery-expired')
            self.wait()
        self.tick()

    def verify_owner_exit(self, preparation, request, before, *, applied):
        gate = self.gate
        directory = gate.native_budget_directory
        deadline = min(gate.deadline, before[0] + 10 * D.NS)
        name = 'applied-owner' if applied else 'initial-owner-fault'
        stage = 'appliedOwnerFaultExitObserved' if applied else 'initialOwnerFaultExitObserved'
        self.wait_for_helper_recovery(stage, before[0], deadline)
        receipt_name = 'applied-owner-decision.json' if applied else 'initial-owner-fault.json'
        proofs = {name + '-ready.json': request['preparationSHA256'], receipt_name: D.digest(directory / receipt_name)}
        receipt = D.CLOCK.load_private(directory / receipt_name)
        consumed = D.CLOCK.uint(receipt['consumedAtNanoseconds'])
        exits = [event for event in gate.native_events if event['stage'] == stage]
        recovered = [event for event in gate.native_events if event['role'] == 'helper'
                     and event['stage'] in ('restorationStarted', 'restorationVerified')]
        D.require(receipt.get('authorization') == request and receipt.get('deadlineNanoseconds') == deadline
                  and len(exits) == 1 and before[0] <= consumed <= exits[0]['continuousNs'] < deadline
                  and [event['stage'] for event in recovered] == ['restorationStarted', 'restorationVerified']
                  and consumed <= recovered[0]['continuousNs'] <= recovered[1]['continuousNs'] < deadline
                  and not os.path.lexists(directory / 'wake-consumed.json')
                  and (applied or not os.path.lexists(directory / 'initial-consumed.json')),
                  'initial-owner-fault-or-helper-unproved')
        if applied:
            proofs['applied-owner-exit.json'] = D.digest(directory / 'applied-owner-exit.json')
            D.require(D.CLOCK.load_private(directory / 'applied-owner-exit.json')
                      == dict(receipt, exitObservedAtNanoseconds=exits[0]['continuousNs'])
                      and gate.native_disable_count == 1 and not gate.native_disable_pending,
                      'applied-owner-exit-unbound')
        return self.verify_owner_fault_recovery(preparation['owned' if applied else 'applying'], preparation['app'],
                                                name if applied else 'f3', before, deadline, proofs)

    def owner_complete_fault(self, confirmed=None):
        gate = self.gate
        wake = confirmed is not None
        D.require((gate.wake_owner_complete if wake else gate.initial_owner_complete)
                  and self.initial_owner_debugger is not None, 'owner-complete-prefix-incomplete')
        prefix, name, count = ('f2', 'wake-owner-complete', 2) if wake else ('f4', 'initial-owner-complete', 1)
        preparation, prepared_at, ready_digest = self.initial_owner_preparation(name, prefix, confirmed)
        directory = gate.native_budget_directory
        record_path = self.bundle / 'state/internal-session/recovery-record.json'
        original = preparation['applying']
        window_start = preparation['configurationReadyAtNanoseconds'] if wake else prepared_at
        ready_deadline = min(gate.deadline, window_start + 10 * D.NS)
        site = self.owner_complete_site
        owner = gate.roles['owner']
        context = dict(owner=owner, bootSession=self.field['internalHardwareIdentity']['bootSession'],
                       session=original['session'], generation=original['generation'])

        def remaining_stop_time():
            remaining = (ready_deadline - self.now()[0]) / D.NS
            D.require(remaining > 0, 'owner-complete-preparation-expired')
            return time.monotonic() + remaining

        gate.check_roles(G.ROLES)
        # Attaching already suspends the owner. Include that pause in the fault bound.
        before = D.CLOCK.native_bounds(D.CLOCK.native_sample())
        D.require(prepared_at <= before[0] and before[1] < ready_deadline, 'owner-complete-preparation-expired')
        with self.initial_owner_debugger.observe_owner(owner, site) as observer, \
                gate.observe_traced_owner(self.initial_owner_debugger.debugserver):
            try:
                gate.check_roles(G.ROLES)
                self.require_initial_owner_visual_waiting()
                release_at = self.now()[0]
                D.require(prepared_at <= release_at < ready_deadline, 'owner-complete-preparation-expired')
                release = dict(preparationSHA256=ready_digest, requestedAtNanoseconds=release_at)
                pending = directory / ('.' + name + '-authorized.pending')
                D.save_new(pending, release)
                self.journal.append(dict(event='release-observed-wake-disable' if wake else 'release-observed-first-disable', continuousNs=release_at))
                self.tick()
                self.require_initial_owner_visual_waiting()
                gate.check_roles(G.ROLES)
                remaining_stop_time()
                os.link(pending, directory / (name + '-authorized.json'), follow_symlinks=False)
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

                observer.continue_to_stop(remaining_stop_time())
                dispatch = observer.enter_call()
                dispatch_at = self.now()[0]
                observer.continue_to_stop(remaining_stop_time())
                first = observer.inspect_body()
                self.tick()
                while gate.native_disable_count < count:
                    remaining_stop_time()
                    self.wait()
                gate.check_roles(G.ROLES)
                at_stop = D.CLOCK.load_private(record_path)
                released = D.CLOCK.load_private(directory / (name + '-released.json'))
                marker = 'wake-consumed.json' if wake else 'initial-consumed.json'
                consumed = D.CLOCK.uint(D.CLOCK.load_private(directory / marker))
                D.require(G.record_key(at_stop) == G.record_key(original)
                          and D.digest(directory / (name + '-ready.json')) == ready_digest
                          and released.get('authorization') == release
                          and released.get('deadlineNanoseconds') == ready_deadline
                          and release_at <= released['consumedAtNanoseconds'] <= consumed <= dispatch_at
                          and gate.native_disable_count == count and gate.native_disable_pending
                          and (wake or not os.path.lexists(directory / 'wake-consumed.json')),
                          'owner-complete-release-or-record-unbound')
                checked = observer.inspect_body()
                evidence = dict(branch=prefix.upper(), appSHA256=gate.binaries['owner']['sha256'],
                                processes=gate.roles, recordAtStop=at_stop, expectedC=self.active_C,
                                internalHardwareIdentity=self.field['internalHardwareIdentity'],
                                dispatchStop=dict(dispatch, **context),
                                firstStop=dict(first, **context), checkedStop=dict(checked, **context))
                if wake:
                    gate.verify_wake_preparation(preparation, consumed=consumed)
                    evidence.update(recordBeforeSleep=confirmed, wakeAtNanoseconds=preparation['wakeAtNanoseconds'],
                                    configurationReadyAtNanoseconds=window_start, consumedAtNanoseconds=consumed)
                G.owner_native_stop(evidence, site)
                proof = directory / f'{prefix}-stop-evidence.json'
                D.save_new(proof, evidence)
                deadline = min(gate.deadline, before[0] + 10 * D.NS)
                requested_at = self.now()[0]
                D.require(before[1] <= requested_at < min(ready_deadline, deadline),
                          'owner-complete-fault-expired')
                fault = dict(owner=preparation['owner'], preparationSHA256=ready_digest, stopSHA256=D.digest(proof),
                             requestedAtNanoseconds=requested_at, deadlineNanoseconds=deadline)
                self.require_initial_owner_visual_waiting()
                gate.check_roles(G.ROLES)
                self.journal.append(dict(event=f'consume-before-{prefix}-owner-fault', continuousLowerNs=before[0]))
                gate.stop_native_budget(exclusive=True)
                D.save_new(directory / f'{prefix}-owner-termination.json', fault)

                def authorize_current_stop():
                    self.tick()
                    self.require_initial_owner_visual_waiting()
                    gate.check_roles(G.ROLES)
                    D.require(self.now()[0] < min(ready_deadline, deadline), 'owner-complete-fault-expired')
                    gate.complete_fault_at = requested_at
                    self.report['faultHandoffRequired'] = True

                observer.terminate(checked, authorize_current_stop)
            except BaseException:
                gate._latch_stop()
                raise

        event = 'wakeOwnerCompleteFaultExitObserved' if wake else 'initialOwnerCompleteFaultExitObserved'
        return self.wait_owner_complete_recovery(original, prefix, fault, before, deadline,
            event, {name + '-ready.json': ready_digest, proof.name: fault['stopSHA256']})

    def wake_restoration_stop(self):
        gate = self.gate
        D.require(gate.wake_restoration_owner_loss and gate.confirmed_requests == gate.next_action == 4
                  and gate.native_disable_count == 2 and not gate.native_disable_pending
                  and gate.power_event is not None and gate.wake is not None and self.wake_visual_at is not None
                  and self.initial_owner_debugger is not None, 'wake-restoration-prefix-incomplete')
        self.open_initial_owner_visual()
        record_path = self.bundle / 'state/internal-session/recovery-record.json'
        original = D.CLOCK.load_private(record_path)
        hardware = self.field['internalHardwareIdentity']
        G.stable_helper_loss_record(self.active_C, hardware, original)
        consumed = D.CLOCK.uint(D.CLOCK.load_private(gate.native_budget_directory / 'wake-consumed.json'))
        D.require(original['generation'] > 1 and gate.wake <= consumed <= self.wake_visual_at,
                  'wake-restoration-record-unbound')
        active = self.witness('--display-snapshot')
        inner = next(d for d in self.active_C['displays'] if D.WIRE.identity_case(d['identity']) == 'builtIn')
        disabled = self.witness('--internal-display-snapshot', dict(
            identity=inner['identityUUID'], numericIDHint=inner['id'], hardwareIdentity=hardware))
        G.stable_helper_loss_displays(self.active_C, hardware, active, disabled)
        D.save_new(self.bundle / 'f1-wake-stable.private.json', dict(
            record=original, snapshot=active, internal=disabled, visualAtNanoseconds=self.wake_visual_at))
        site = self.owner_complete_site
        self.tick(force=True)
        D.require(D.CLOCK.load_private(record_path) == original, 'wake-restoration-record-changed')
        owner = gate.roles['owner']
        before = D.CLOCK.native_bounds(D.CLOCK.native_sample())
        with ExitStack() as attachment:
            observer = attachment.enter_context(self.initial_owner_debugger.observe_owner(owner, site, 'F1'))
            attachment.enter_context(gate.observe_traced_owner(self.initial_owner_debugger.debugserver))
            self.tick()
            self.require_initial_owner_visual_waiting()
            D.require(self.now()[0] < before[0] + 10 * D.NS, 'wake-restoration-stop-expired')
            gate.request('stop', lambda: gate.control_application('stop')['result'] == 'accepted',
                         lambda: self.wake_restoration_fault(original, site, record_path, observer, attachment, before))

    def wake_restoration_fault(self, original, site, record_path, observer, attachment, before):
        gate = self.gate
        directory = gate.native_budget_directory
        self.require_initial_owner_visual_waiting()
        deadline = min(gate.deadline, before[0] + 10 * D.NS, gate.requested_at + 10 * D.NS)
        remaining = (deadline - self.now()[0]) / D.NS
        D.require(remaining > 0, 'wake-restoration-stop-expired')
        stop_deadline = time.monotonic() + remaining
        observer.continue_to_stop(stop_deadline)
        dispatch = observer.enter_call()
        observer.continue_to_stop(stop_deadline)
        first = observer.inspect_body()
        restoration_stages = {'restorationStarted', 'enableCompleteStarted', 'enableCompleteFinished', 'restorationVerified'}
        while True:
            self.tick()
            restored_in_progress = [e['stage'] for e in gate.native_events[gate.request_event_start:]
                                    if e['role'] == 'controller' and e['stage'] in restoration_stages]
            if len(restored_in_progress) >= 2:
                break
            D.require(self.now()[0] < deadline, 'wake-restoration-stop-expired')
            self.wait()
        D.require(restored_in_progress == ['restorationStarted', 'enableCompleteStarted'],
                  'wake-restoration-stop-unbound')
        current = D.CLOCK.load_private(record_path)
        hardware = self.field['internalHardwareIdentity']
        context = dict(owner=gate.roles['owner'], bootSession=hardware['bootSession'],
                       session=original['session'], generation=original['generation'])
        checked = observer.inspect_body()
        proof = directory / 'f1-stop-evidence.json'
        evidence = dict(branch='F1', appSHA256=gate.binaries['owner']['sha256'], processes=gate.roles,
                        recordAfterWake=original, recordAtStop=current, expectedC=self.active_C,
                        internalHardwareIdentity=hardware, dispatchStop=dict(dispatch, **context),
                        firstStop=dict(first, **context), checkedStop=dict(checked, **context))
        G.owner_native_stop(evidence, site)
        D.save_new(proof, evidence)
        identities = {role: {key: gate.roles[role][key] for key in ('pid', 'startSeconds', 'startMicroseconds')}
                      for role in G.ROLES}
        requested_at = self.now()[0]
        D.require(before[1] <= requested_at < deadline, 'wake-restoration-fault-expired')
        fault = dict(**identities, stopSHA256=D.digest(proof), stopRequestedAtNanoseconds=gate.requested_at,
                     requestedAtNanoseconds=requested_at, deadlineNanoseconds=deadline)
        self.require_initial_owner_visual_waiting()
        gate.check_roles(G.ROLES)
        self.journal.append(dict(event='consume-before-f1-owner-fault', continuousLowerNs=before[0]))
        gate.stop_native_budget(exclusive=True)
        D.save_new(directory / 'f1-owner-termination.json', fault)

        def authorize_current_stop():
            self.tick()
            self.require_initial_owner_visual_waiting()
            gate.check_roles(G.ROLES)
            D.require(self.now()[0] < deadline, 'wake-restoration-fault-expired')
            gate.complete_fault_at = requested_at
            self.report['faultHandoffRequired'] = True

        observer.terminate(checked, authorize_current_stop)
        attachment.close()
        return self.wait_owner_complete_recovery(original, 'f1', fault, before, deadline,
            'wakeRestorationOwnerFaultExitObserved', {proof.name: fault['stopSHA256']})

    def wait_owner_complete_recovery(self, original, prefix, fault, before, deadline, event, proof_digests):
        gate = self.gate
        directory = gate.native_budget_directory
        requested_at = fault['requestedAtNanoseconds']
        self.wait_for_helper_recovery(event, requested_at, deadline)
        exit_file = f'{prefix}-owner-exit.json'
        exit_digest = D.digest(directory / exit_file)
        exit_receipt = D.CLOCK.load_private(directory / exit_file)
        exited_at = D.CLOCK.uint(exit_receipt['exitObservedAtNanoseconds'])
        recovered = [item for item in gate.native_events if item['role'] == 'helper'
                     and item['stage'] in ('restorationStarted', 'restorationVerified')
                     and (prefix == 'f4' or item['continuousNs'] >= requested_at)]
        exits = [item for item in gate.native_events if item['stage'] == event]
        D.require(exit_receipt['authorization'] == fault and len(exits) == 1
                  and requested_at <= exited_at == exits[0]['continuousNs'] < deadline
                  and [item['stage'] for item in recovered] == ['restorationStarted', 'restorationVerified']
                  and requested_at <= recovered[0]['continuousNs'] <= recovered[1]['continuousNs'] < deadline,
                  'owner-complete-fault-or-recovery-unbound')
        app = {key: gate.roles['app'][key] for key in ('pid', 'startSeconds', 'startMicroseconds')}
        return self.verify_owner_fault_recovery(original, app, prefix, before, deadline,
                                                dict(proof_digests, **{exit_file: exit_digest}))

    def confirm_fault_restoration(self, prefix, before, deadline):
        self.report['faultSoftwareRestorationVerified'] = True
        self.report['softwareReadbackUpperNs'] = self.now()[0] - before[0]
        self.report['faultPhysicalEndpointVerified'] = False
        confirmation = after = None
        try:
            confirmation = self.confirm_initial_owner_visual(deadline)
            if confirmation is not None and confirmation['event'] == 'confirmed':
                self.report['confirmationAtNs'] = confirmation['continuousNs']
                self.read_C(prefix + '-final')
                after = D.CLOCK.native_bounds(D.CLOCK.native_sample())
                self.report['confirmedReadbackUpperNs'] = after[1] - before[0]
                if after[1] < deadline and D.CLOCK.sleep_bounds(before, after)[0] == 0:
                    self.report['faultPhysicalEndpointVerified'] = True
                    return after
        except RuntimeError as error:
            if str(error) == 'helper-loss-deadline' and confirmation is None:
                self.report['confirmationOutcome'] = ('no-answer' if 'confirmationPresentedAtNs' in self.report
                                                      else 'presentation-unverified')
            if str(error) not in ('initial-owner-visual-event-invalid', 'initial-owner-visual-event-too-large',
                                  'initial-owner-visual-order-invalid', 'initial-owner-visual-outside-window'):
                raise
            # A bad visual reply fails the round, but cannot replace or bypass the independent exit checks.
            self.report['confirmationOutcome'] = 'invalid-response'
            self.report['confirmationError'] = str(error)
        finally:
            D.save_new(self.bundle / (prefix + '-clock.json'), dict(before=before, confirmation=confirmation, after=after))

    def verify_owner_fault_recovery(self, original, app, prefix, before, deadline, proof_digests):
        gate = self.gate
        directory = gate.native_budget_directory
        record_path = self.bundle / 'state/internal-session/recovery-record.json'
        expected = dict(original, phase='restored', layoutPending=False, independentGuardVerified=True,
                        internalDisplay=dict(original['internalDisplay'], pending=False))
        restored = D.CLOCK.load_private(record_path)
        D.require(G.record_key(restored) == G.record_key(expected), 'initial-owner-restored-record-unbound')
        self.read_C(prefix + '-restored')
        self.check_records()
        D.require(D.CLOCK.load_private(record_path) == restored
                  and all(D.digest(directory / name) == digest for name, digest in proof_digests.items()),
                  'initial-owner-evidence-changed')
        D.save_new(self.bundle / (prefix + '-restored-record.private.json'), restored)
        self.confirm_fault_restoration(prefix, before, deadline)
        ready_key = 'wakeRestorationOwnerFaultQuitReady' if prefix in ('f1', 'f2') else 'initialOwnerFaultQuitReady'
        blocked_state = 'quitFailed' if prefix == 'f1' else 'recoveryIncomplete'
        while True:
            application = gate.control_application('status')
            ready = application.get(ready_key) is True
            exiting = (prefix == 'f1' and not ready and application.get('sessionState') == {'restoringAndQuitting': {}}
                       and application.get('actions') == [] and application.get('requiresExplicitActivation') is False
                       and application.get('selectedMode') == application.get('stateMode') == 'externalOnly')
            D.require(exiting or recovery_is_blocked(application, blocked_state), 'initial-owner-application-not-blocked')
            if ready:
                break
            self.wait()
        self.check_records()
        D.require(D.CLOCK.load_private(record_path) == restored
                  and all(D.digest(directory / name) == digest for name, digest in proof_digests.items()),
                  'initial-owner-evidence-changed')
        D.save_new(self.bundle / (prefix + '-application.json'), application)
        if prefix != 'f1':
            self.record_fault_permissions(application, before[0])
        self.report['faultObservationVerified'] = True

        self.finish_owner_fault_quit(directory, record_path, expected, app, prefix=prefix)
        return True

    def finish_owner_fault_quit(self, directory, record_path, expected, app, prefix):
        gate = self.gate
        wake_fault = prefix in ('f1', 'f2')
        controls = {'start', 'restore', 'confirm-user'} if wake_fault else {'start'}
        if prefix == 'f1':
            controls.add('stop')
        D.require(getattr(gate, {'f1': 'wake_restoration_owner_loss', 'f2': 'wake_owner_complete',
                                 'f3': 'initial_owner_loss', 'f4': 'initial_owner_complete',
                                 'applied-owner': 'applied_owner_loss'}[prefix])
                  and self.report.get('faultObservationVerified') is True
                  and gate.dispatched_controls == controls, 'owner-fault-quit-not-ready')
        with D.CLOCK.private_file(record_path) as stream:
            record_bytes = stream.buffer.read(1_048_577)
        D.require(len(record_bytes) <= 1_048_576 and G.record_key(json.loads(record_bytes)) == G.record_key(expected),
                  'initial-owner-quit-record-unbound')
        snapshots, _ = self.read_C(prefix + '-before-quit')
        self.check_processes(None)
        self.check_records()
        self.tick()
        requested_at = self.now()[0]
        gate.deadline = min(gate.deadline, requested_at + 10 * D.NS)
        request = dict(app=app, requestedAtNanoseconds=requested_at, deadlineNanoseconds=gate.deadline,
                       recordSHA256=hashlib.sha256(record_bytes).hexdigest(), reconnectedSnapshot=snapshots[-1])
        self.journal.append(dict(event=f'consume-before-{prefix}-verified-quit', continuousNs=requested_at))
        gate.dispatched_controls.add('stop')
        D.save_new(directory / (prefix + '-quit-request.json'), request)
        self.initial_owner_quit_request = request
        self.handoff_app_control(WAKE_OWNER_EXIT_ACTION if wake_fault else INITIAL_OWNER_EXIT_ACTION)
        while gate.application_process.poll() is None or not gate.stream.eof:
            self.wait()
        snapshots, internal = self.read_C(prefix + '-after-quit')
        self.check_processes(None)
        self.check_records()
        self.tick()
        D.require(not os.path.lexists(record_path)
                  and D.CLOCK.load_private(directory / (prefix + '-quit-consumed.json')) == request
                  and G.record_key(D.CLOCK.load_private(directory / 'restoration.json')['record']) == G.record_key(expected),
                  'initial-owner-quit-receipt-unbound')
        if self.initial_owner_quit_worker is not None:
            D.require(G.process_has_exited(self.initial_owner_quit_worker), 'initial-owner-quit-worker-still-running')
        gate.verify_restoration(self.active_C, self.field['internalHardwareIdentity'], snapshots, internal,
                                requested_at, self.now()[0])
        self.report[('appliedOwner' if prefix == 'applied-owner' else prefix) + 'ExitVerified'] = True

    def dispatch_helper_fault(self, request):
        directory = self.gate.native_budget_directory
        D.require(self.gate.stable_helper_loss and self.gate.stopped
                  and (directory / 'stopped').is_file(), 'helper-loss-dispatch-not-ready')
        pending = directory / '.helper-fault-request.pending'
        D.save_new(pending, request)
        self.tick()
        self.require_initial_owner_visual_waiting()
        D.require(self.now()[0] < self.safety_deadline, 'helper-loss-deadline')
        self.report['faultHandoffRequired'] = True
        os.link(pending, directory / 'helper-fault-request.json', follow_symlinks=False)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def cancel_unclaimed_helper_fault(self):
        directory = self.gate.native_budget_directory
        decision = ('applied-owner-decision.json' if self.field.get('scope') in APPLIED_OWNER_PHASES
                    else 'helper-fault-decision.json')
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fd = os.open(decision, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory_fd)
            except FileExistsError:
                return False
            try:
                os.fsync(fd)
                os.fsync(directory_fd)
            finally:
                os.close(fd)
            return True
        finally:
            os.close(directory_fd)

    def check_applied_display(self, owned, name):
        hardware = self.field['internalHardwareIdentity']
        G.stable_helper_loss_record(self.active_C, hardware, owned)
        active = self.witness('--display-snapshot')
        inner = next(d for d in self.active_C['displays'] if D.WIRE.identity_case(d['identity']) == 'builtIn')
        disabled = self.witness('--internal-display-snapshot', dict(
            identity=inner['identityUUID'], numericIDHint=inner['id'], hardwareIdentity=hardware))
        G.stable_helper_loss_displays(self.active_C, hardware, active, disabled)
        D.save_new(self.bundle / (name + '.private.json'), dict(
            record=owned, snapshot=active, internal=disabled))
        before = self.fault_status()
        D.require(before['sessionState'] == {'applied': {}} and before['requiresExplicitActivation'] is False,
                  'helper-loss-not-applied')
        self.gate.check_app_actions('before-primary' if self.gate.return_to_primary else 'before-fault', before)

    def return_to_primary(self):
        gate = self.gate
        internal = self.bundle / 'state/internal-session/recovery-record.json'
        primary = self.bundle / 'state/recovery-record.json'
        directory = gate.native_budget_directory
        owned = D.CLOCK.load_private(internal)
        self.check_applied_display(owned, 'primary-prefix')
        self.confirm_active_display_with_resources(
            '请确认内屏已停用，外屏正常可操作。确认后恢复双屏并切回外屏主屏。', phase='stable')

        def switch():
            self.tick(force=True)
            D.require(not os.path.lexists(primary) and D.CLOCK.load_private(internal) == owned
                      and owned['generation'] == 1 and gate.native_disable_count == 1
                      and not gate.native_disable_pending, 'primary-prefix-changed')
            gate.check_roles(G.ROLES)
            gate.primary_request = dict(
                app={k: gate.roles['app'][k] for k in ('pid', 'startSeconds', 'startMicroseconds')},
                session=owned['session'], generation=1, requestedAtNanoseconds=gate.requested_at)
            D.save_new(directory / 'primary-authorized.json', gate.primary_request)
            return gate.control_application('primary')['result'] == 'accepted'

        def verify():
            while True:
                self.tick()
                reply = gate.control_application('status')
                if reply.get('sessionState') == {'applied': {}} and reply.get('stateMode') == 'externalPrimary':
                    break
                D.require(reply.get('sessionState') in ({'applying': {}}, {'waiting': {}}, {'applied': {}}),
                          'primary-handoff-failed')
                self.wait()
            D.require(reply.get('selectedMode') == 'externalPrimary' and reply.get('requiresExplicitActivation') is False,
                      'primary-status-unbound')
            gate.check_app_actions('primary', reply)
            self.report['primaryApplication'] = {key: reply[key] for key in (
                'sessionState', 'selectedMode', 'stateMode', 'requiresExplicitActivation', 'actions')}
            self.tick(force=True)
            D.require(not os.path.lexists(internal) and all(G.process_has_exited(gate.roles[r]) for r in ('owner', 'helper'))
                      and D.CLOCK.load_private(directory / 'primary-consumed.json') == gate.primary_request,
                      'primary-handoff-unverified')
            restored = gate.restored_internal_record(self.active_C, self.field['internalHardwareIdentity'],
                                                     gate.requested_at, gate.last_time)
            D.require(restored['session'] == owned['session'] and restored['generation'] == 1, 'primary-owner-unbound')
            self.primary_record = D.CLOCK.load_private(primary)
            G.primary_return_record(self.active_C, self.primary_record)
            D.require(self.primary_record['session'] != owned['session'], 'primary-session-reused')
            self.read_C('external-primary', external_main=True)
            self.visual('请确认两屏均正常可操作，外屏是主屏。确认后退出并恢复原排列。', checkpoint='external-primary')
            D.require(not os.path.lexists(internal) and D.CLOCK.load_private(primary) == self.primary_record,
                      'primary-handoff-changed')
            D.save_new(self.bundle / 'primary-owned.private.json', self.primary_record)
            return True

        gate.request('primary', switch, verify)

    def stable_helper_fault(self):
        gate = self.gate
        D.require(self.field['scope'] == STABLE_HELPER_LOSS_SCOPE and self.field['maximumHelperFaults'] == 1
                  and gate.stable_helper_loss
                  and gate.confirmed_requests == gate.next_action == gate.native_disable_count == 1
                  and not gate.native_disable_pending and gate.dispatched_controls == {'start'}
                  and self.registered_roles == {'owner', 'helper'} and self.helper_loss_started is None,
                  'helper-loss-prefix-incomplete')
        self.start_recorder()
        self.open_initial_owner_visual()
        record_path = self.bundle / 'state/internal-session/recovery-record.json'
        owned = D.CLOCK.load_private(record_path)
        hardware = self.field['internalHardwareIdentity']
        self.check_applied_display(owned, 'helper-loss-stable')
        self.tick(force=True)
        gate.bind_registered_process('owner')
        helper = gate.bind_registered_process('helper')
        D.require(D.CLOCK.load_private(record_path) == owned, 'helper-loss-record-changed')
        gate.tick()
        gate._latch_stop()
        self.journal.append(dict(event='consume-before-helper-loss', count=1))
        before_clock = D.CLOCK.native_bounds(D.CLOCK.native_sample())
        self.helper_loss_started = before_clock[0]
        self.safety_deadline = min(gate.deadline, self.helper_loss_started + 10 * D.NS)
        self.tick()
        gate.check_roles(G.ROLES)
        D.require(G.process_key(gate.read_process(helper['pid'])) == G.process_key(helper),
                  'helper-loss-target-changed')
        request = dict(target={key: helper[key] for key in ('pid', 'startSeconds', 'startMicroseconds')},
                       session=str(uuid.UUID(owned['session'])).upper(), generation=owned['generation'],
                       requestedAtNanoseconds=self.helper_loss_started)
        self.dispatch_helper_fault(request)
        self.journal.append(dict(event='helper-loss-dispatched', continuousLowerNs=self.helper_loss_started))

        while (not all(G.process_has_exited(gate.roles[role]) for role in ('helper', 'owner'))
               or not any(event['stage'] == 'helperFaultExitObserved' for event in gate.native_events)):
            self.wait()
        self.tick()
        receipt_path = gate.native_budget_directory / 'helper-fault-decision.json'
        D.require(receipt_path.is_file(), 'helper-loss-native-receipt-missing')
        receipt = D.CLOCK.load_private(receipt_path)
        consumed = receipt.get('consumedAtNanoseconds')
        D.require(receipt.get('request') == request and type(consumed) is int
                  and self.helper_loss_started <= consumed <= gate.last_time, 'helper-loss-native-receipt-unbound')
        exits = [e for e in gate.native_events if e['role'] == 'controller' and e['stage'] == 'helperFaultExitObserved']
        D.require(len(exits) == 1 and exits[0]['continuousNs'] >= consumed,
                  'helper-loss-kernel-exit-unconfirmed')
        events = [e for e in gate.native_events if e['role'] == 'controller'
                  and e['continuousNs'] >= self.helper_loss_started
                  and e['stage'] in ('enableFinished', 'restorationVerified')]
        D.require([e['stage'] for e in events] == ['enableFinished', 'restorationVerified']
                  and consumed <= events[0]['continuousNs'] <= events[1]['continuousNs'] <= exits[0]['continuousNs'],
                  'helper-loss-owner-restoration-unverified')
        self.journal.append(dict(event='helper-loss-native-consumed', continuousNs=consumed))
        restored = D.CLOCK.load_private(record_path)
        G.stable_helper_loss_record(self.active_C, hardware, restored, owned_record=owned)
        proof_path = gate.native_budget_directory / 'helper-fault-owner-restoration.json'
        staged_proof = proof_path.with_name('.helper-fault-owner-restoration.pending')

        def read_owner_proof():
            try:
                with D.CLOCK.private_file(proof_path) as published, D.CLOCK.private_file(staged_proof) as staged:
                    actual, original = os.fstat(published.fileno()), os.fstat(staged.fileno())
                    identity = (actual.st_dev, actual.st_ino)
                    D.require(identity == (original.st_dev, original.st_ino), 'helper-loss-owner-proof-changed')
                    return identity, json.load(published)
            except FileNotFoundError:
                raise RuntimeError('helper-loss-owner-proof-missing') from None

        proof_identity, proof = read_owner_proof()
        owner = {key: gate.roles['owner'][key] for key in ('pid', 'startSeconds', 'startMicroseconds')}
        verified_at = proof.get('verifiedAtNanoseconds')
        D.require(type(proof.get('version')) is int and proof['version'] == 1
                  and proof.get('owner') == owner and proof.get('decision') == receipt
                  and proof.get('record') == restored and type(verified_at) is int
                  and 0 <= verified_at <= 2**64 - 1
                  and events[1]['continuousNs'] <= verified_at <= exits[0]['continuousNs']
                  and verified_at <= gate.last_time, 'helper-loss-owner-proof-unbound')
        D.save_new(self.bundle / 'helper-loss-restored-record.private.json', restored)
        self.read_C('helper-loss-restored')
        self.check_processes(None)
        self.check_records()
        gate.check_roles(('app',))
        D.require(read_owner_proof() == (proof_identity, proof)
                  and D.CLOCK.load_private(record_path) == restored
                  and not (gate.native_budget_directory / 'restoration.json').exists()
                  and all(G.process_has_exited(gate.roles[role]) for role in ('helper', 'owner')),
                  'helper-loss-restoration-changed')
        after_clock = self.confirm_fault_restoration('helper-loss', before_clock, self.safety_deadline)
        D.require(after_clock is not None, 'helper-loss-clock-window')
        self.tick()
        self.report['faultConservativeElapsedNs'] = after_clock[1] - self.helper_loss_started
        self.safety_deadline = min(gate.deadline, after_clock[1] + 10 * D.NS)
        after = self.fault_status()
        self.report['faultApplication'] = {key: after[key] for key in
            ('sessionState', 'actions', 'selectedMode', 'stateMode', 'requiresExplicitActivation')}
        D.require(recovery_is_blocked(after, 'recoveryIncomplete'), 'helper-loss-application-not-blocked')
        self.record_fault_permissions(after, before_clock[0])
        self.check_processes(None)
        self.check_records()
        D.require(read_owner_proof() == (proof_identity, proof), 'helper-loss-owner-proof-changed')
        D.require(all(G.process_has_exited(gate.roles[role]) for role in ('helper', 'owner'))
                  and D.CLOCK.load_private(record_path) == restored
                  and not (gate.native_budget_directory / 'restoration.json').exists(),
                  'helper-loss-restoration-changed')
        self.tick()
        invalidations = [event for event in gate.native_events if event['stage'] == 'firstConnectionInvalidation']
        D.require(not invalidations or (len(invalidations) == 1
                  and consumed <= invalidations[0]['continuousNs'] <= events[0]['continuousNs']),
                  'helper-loss-invalidation-unbound')
        self.journal.append(dict(event='helper-loss-observation-verified', continuousNs=self.now()[0]))
        self.report['faultObservationVerified'] = True

    def exit_and_verify(self):
        while (self.gate.application_process.poll() is None or not self.gate.stream.eof
               or not all(G.process_has_exited(binding) for binding in self.gate.roles.values())):
            self.wait()
        snapshots, internal = self.read_C('exit')
        self.gate.verify_exit(self.active_C, self.field['internalHardwareIdentity'], snapshots, internal)
        self.check_exit_records()
        return True

    def check_exit_records(self):
        D.require(not os.path.lexists(self.bundle / 'state/internal-session/recovery-record.json'),
                  'internal-responsibility-remains')
        layout = self.bundle / 'state/recovery-record.json'
        if 'primary' in self.gate.dispatched_controls:
            D.require(hasattr(self, 'primary_record'), 'primary-ownership-unverified')
            G.primary_return_record(self.active_C, D.CLOCK.load_private(layout), self.primary_record)
        else:
            D.require(not os.path.lexists(layout), 'unexpected-layout-responsibility')

    def safety_handoff(self):
        """失败后只消费尚未派发的正常退出；不重试已派发的quit或终止控制进程。"""
        gate = self.gate
        gate._latch_stop()
        if self.safety_deadline is None:
            self.safety_deadline = self.now()[0] + 10 * D.NS
            self.safety_requested_at = gate.requested_at
        report = dict(normalQuitRequested=False, pipeEOF=gate.stream is None,
                      recoveryVerified=False, userHandoffRequired=True)
        try:
            self.tick()
            if 'app' in gate.roles and not G.process_has_exited(gate.roles['app']) and 'stop' not in gate.dispatched_controls:
                gate.dispatched_controls.add('stop')
                self.safety_requested_at = self.now()[0]
                self.journal.append(dict(event='consume-before-safety-quit', continuousNs=self.safety_requested_at))
                gate.check_roles(('app',))
                app = gate.roles['app']
                target = f"{app['pid']}:{app['startSeconds']}:{app['startMicroseconds']}"
                remaining = (self.safety_deadline - self.now()[0]) / D.NS
                D.require(remaining > 0, 'safety-observation-deadline')
                report['normalQuitRequested'] = True
                subprocess.run([app['executable'], '--control', 'quit', '--allow-display-write',
                                '--target-process', target], capture_output=True, timeout=remaining, check=False)
            while gate.application_process is not None and gate.application_process.poll() is None:
                self.wait()
            if gate.stream is not None:
                while not gate.stream.eof:
                    self.wait()
                report['pipeEOF'] = True
            while any(not G.process_has_exited(binding) for binding in gate.roles.values()):
                self.wait()
            self.tick()
            self.check_processes(None)
            self.check_records()
            # A failure remains a failure even if the allowed safety quit restores the desktop.
            snapshots, internal = self.read_C('handoff')
            report['softwareCVerified'] = True
            self.check_processes(None)
            self.check_records()
            start = (gate.primary_request['requestedAtNanoseconds'] if 'primary' in gate.dispatched_controls
                     else self.safety_requested_at)
            gate.verify_restoration(self.active_C, self.field['internalHardwareIdentity'], snapshots, internal,
                                    start, self.now()[0], G.process_has_exited)
            self.check_exit_records()
            self.tick()
            report['recoveryVerified'] = True
        except Exception:
            report.setdefault('softwareCVerified', False)
        self.journal.append(dict(event='safety-handoff', result=report))
        return report

    def close(self):
        # Dg1 owns only readers; bound display controllers are registered with a nil process handle.
        if self.initial_owner_visual_process is not None:
            self.initial_owner_visual_process.stdin.close()
        self.children = {pid: child for pid, child in self.children.items() if child[0] is not None}
        complete = super().close()
        if self.initial_owner_visual_process is not None:
            self.initial_owner_visual_process.stdout.close()
        return complete


def close_gate_evidence(gate):
    try:
        gate.close()
    except RuntimeError as error:
        if str(error) != 'connection-evidence-incomplete':
            raise
        return False
    return gate.stream is None or (gate.stream.eof and not getattr(gate.stream, 'connection_error', False))


def execute(backend, gate, unattended=False, scope=None):
    D.require(not unattended or gate.exit_only, 'unattended-requires-exit-only')
    scope = scope or (UNATTENDED_EXIT_SCOPE if unattended else EXIT_SCOPE if gate.exit_only else SCOPE)
    new_layout = scope in CONFIRMED_C_SCOPES
    helper_loss = scope == STABLE_HELPER_LOSS_SCOPE
    physical_unplug = scope == PHYSICAL_UNPLUG_SCOPE
    initial_owner_loss = scope in INITIAL_OWNER_SCOPES
    applied_owner = scope in APPLIED_OWNER_PHASES
    owner_fault = scope in OWNER_PREFIXES
    initial_owner_complete = scope == INITIAL_OWNER_COMPLETE_SCOPE
    wake_restoration_owner_loss = scope == WAKE_RESTORATION_OWNER_SCOPE
    wake_complete = scope == WAKE_OWNER_COMPLETE_SCOPE
    sleep_stop = SLEEP_STOPS.get(scope)
    primary = scope == PRIMARY_RETURN_SCOPE
    D.require(not primary or (gate.return_to_primary and not unattended), 'primary-scope-invalid')
    D.require(not sleep_stop or (gate.sleep_stop == sleep_stop and not unattended), 'sleep-stop-scope-invalid')
    D.require(not wake_complete or (gate.wake_owner_complete and not unattended), 'wake-owner-scope-invalid')
    D.require(not helper_loss or gate.stable_helper_loss, 'helper-loss-dispatch-not-ready')
    D.require(not applied_owner or (gate.applied_owner_loss == APPLIED_OWNER_PHASES[scope] and not unattended),
              'applied-owner-scope-invalid')
    D.require(not physical_unplug or (gate.exit_only and not unattended), 'unplug-scope-invalid')
    D.require(not initial_owner_loss or ((gate.initial_owner_complete if initial_owner_complete
                  else gate.initial_owner_loss) and not unattended), 'initial-owner-scope-invalid')
    sleep = 'sleep' in SCOPE_ACTIONS[scope]
    result = dict(scope=scope, passed=False, hardwareAcceptance=False, automaticRetry=False,
                  processObservation='one-second-known-image-polling-with-transient-blind-spots')
    if unattended:
        result['physicalObservationPending'] = True
    try:
        backend.tick(force=True)
        backend.read_C('preflight')
        if not unattended and not initial_owner_loss:
            message = '请确认开盖、已解锁，双屏画面正常且可操作。'
            if helper_loss:
                message += '本轮最多停用内屏一次、仅对候选的 helper 模拟一次失效，不请求睡眠。'
            elif primary:
                message += '本轮停用内屏一次，再切回外屏主屏并退出恢复原排列。无睡眠和故障。'
            elif applied_owner:
                moment = '首次停用成功并独立读回后' if scope == FIRST_SUCCESS_OWNER_SCOPE else '确认外屏可操作并复核后'
                message += f'本轮停用内屏一次，{moment}验证一次主控失效，双屏恢复后请立即确认。不请求睡眠。'
            elif physical_unplug:
                message += '本轮最多停用内屏一次。请只在拔插窗口提示时操作 HDMI，不请求睡眠。'
            elif wake_complete:
                message += '本轮沿用当前排列，最多停用内屏两次、睡眠一次。醒后重新停用时验证一次 owner 失效，双屏恢复后请立即确认。'
            elif wake_restoration_owner_loss:
                message += '本轮最多停用内屏两次、睡眠一次。醒后仅外屏可用确认后，才在退出恢复中验证一次原 owner 失效。'
            elif sleep_stop:
                when = '手动暂停，醒后核对双屏再退出' if scope == PAUSED_SLEEP_SCOPE else '确认当前排列，在醒后等待外屏时退出'
                message += f'本轮仅首次停用一次，恢复双屏后{when}。请在一次睡眠后唤醒，不需调整排列。'
            elif sleep:
                message += '本轮最多两次停用、一次睡眠和一次正常退出；异常即停止。'
            else:
                message += '本轮最多一次停用和一次正常退出，不请求睡眠；异常即停止。'
            if (new_layout or wake_complete) and sleep:
                message += '进入睡眠时请按本轮约定唤醒；若刚熄屏，请继续等待。'
            backend.visual(message)
        if initial_owner_loss:
            backend.open_initial_owner_visual()
        gate.launch_application(backend.bundle / 'state', backend.field['bootSession'])
        gate.wait_for_standby(wait=backend.wait)
        if initial_owner_loss or applied_owner:
            backend.start_recorder()
        if initial_owner_complete:
            verify_start = backend.owner_complete_fault
        elif initial_owner_loss:
            verify_start = backend.initial_owner_fault
        else:
            verify_start = lambda: gate.verify_application('start', backend.wait_application('start'))
        gate.request('start', lambda: gate.control_application('start')['result'] == 'accepted',
                     verify_start)
        if applied_owner:
            backend.applied_owner_fault()
        elif gate.exit_only and not initial_owner_loss:
            if not unattended:
                if helper_loss:
                    backend.confirm_active_display_with_resources(
                        '请确认内屏已停用，外屏画面正常且可操作。确认后模拟一次 helper 失效。双屏恢复后请立即确认画面。',
                        phase='stable')
                    backend.stable_helper_fault()
                elif physical_unplug:
                    backend.collect_physical_unplug()
                elif primary:
                    backend.return_to_primary()
                else:
                    backend.visual('请确认内屏已停用，外屏画面正常且可操作；确认后仅请求一次正常退出。')
        elif not initial_owner_loss:
            gate.request('restore', lambda: gate.control_application('restore')['result'] == 'accepted',
                         lambda: gate.verify_application('restore', backend.wait_application('restore')))
            if new_layout:
                backend.read_C('restored-initial-C')
                backend.visual('请在系统显示器设置中调整外屏排列，保持原主屏和显示模式。调整完成后点「已调整」。',
                               normal_button='已调整')
                expected_C = (backend.observe_adjusted_C() if scope in OBSERVED_C_SCOPES
                              else backend.field['expectedC'])
                backend.read_C('confirmed-C', expected=expected_C)
                gate.confirm_configuration_visual(wait=backend.wait, new_layout=True)
                backend.read_C('ready-to-confirm-C', expected=expected_C)
                if scope in OBSERVED_C_SCOPES:
                    backend.observed_C = expected_C
            elif scope != PAUSED_SLEEP_SCOPE:
                backend.read_C('confirmed-C')
                gate.confirm_configuration_visual(wait=backend.wait)
            if scope != PAUSED_SLEEP_SCOPE:
                gate.request('confirm-user', lambda: gate.control_application('confirm-user')['result'] == 'accepted',
                             lambda: gate.verify_application('confirm-user', backend.wait_application('confirm-user')))
            if new_layout or wake_complete or sleep_stop:
                backend.read_C('post-confirmed-C')
            if wake_complete or sleep_stop:
                record = D.CLOCK.load_private(backend.bundle / 'state/internal-session/recovery-record.json')
                G.wake_confirmed_record(backend.active_C, backend.field['internalHardwareIdentity'], record)
                backend.confirmed_before_sleep = record
                D.save_new(backend.bundle / ('f2-confirmed.private.json' if wake_complete else 'before-sleep.private.json'), record)
        if sleep:
            backend.preflight()
            before = backend.capture('before')
            backend.start_recorder()
            gate.request('sleep', lambda: backend.sleep_once() is None, lambda: backend.sleep_and_verify(before))
        if owner_fault:
            if wake_restoration_owner_loss:
                backend.wake_restoration_stop()
            exit_key = 'appliedOwnerExitVerified' if applied_owner else OWNER_PREFIXES[scope] + 'ExitVerified'
            result['passed'] = backend.report.get(exit_key) is True and backend.report.get('faultPhysicalEndpointVerified') is True
            if not result['passed']:
                result['stopReason'] = 'physical-anomaly-or-unconfirmed'
        elif not helper_loss and not physical_unplug:
            gate.request('stop', lambda: gate.control_application('stop')['result'] == 'accepted', backend.exit_and_verify)
            if sleep_stop:
                result['sleepStopVerified'] = gate.verify_sleep_stop(backend.confirmed_before_sleep)
            if primary:
                result['primaryReturnVerified'] = True
            if not unattended:
                backend.visual('请确认退出后内外两屏均正常、可操作，且未采取救援措施。',
                               checkpoint='after-normal-exit')
            backend.tick(force=True)
            result['passed'] = True
        elif physical_unplug:
            result['passed'] = backend.report.get('f5ExitVerified') is True
    except BaseException as error:
        code = str(error) if type(error) is RuntimeError else ''
        result['stopReason'] = code if code and all(c in 'abcdefghijklmnopqrstuvwxyz-' for c in code) else 'evidence-or-command-failed'
        if (helper_loss or applied_owner) and backend.report.get('faultHandoffRequired'):
            try:
                result['unclaimedFaultCancelled'] = backend.cancel_unclaimed_helper_fault()
            except OSError:
                result['unclaimedFaultCancelled'] = False
        elif not ((physical_unplug or owner_fault)
                  and backend.report.get('faultHandoffRequired')):
            if helper_loss and backend.helper_loss_started is not None:
                backend.helper_loss_started = backend.safety_deadline = None
            try:
                result['safetyHandoff'] = backend.safety_handoff()
            except BaseException:
                result['safetyHandoff'] = dict(userHandoffRequired=True, recoveryVerified=False)
    finally:
        if ((physical_unplug or owner_fault)
                and backend.report.get('faultHandoffRequired') and not result['passed']
                and not any(backend.report.get(prefix + 'ExitVerified')
                            for prefix in ('f1', 'f2', 'f3', 'f4', 'f5', 'appliedOwner'))):
            result.setdefault('safetyHandoff', dict(userHandoffRequired=True, recoveryVerified=False))
        result.update(getattr(backend, 'report', {}))
        if result.get('faultPhysicalEndpointVerified') is False:
            result.setdefault('safetyHandoff', {}).update(userHandoffRequired=True, recoveryVerified=False)
        try:
            result['observerCleanupComplete'] = backend.close()
        except Exception:
            result['observerCleanupComplete'] = False
        result['consumedRequests'] = gate.next_action
        result['confirmedRequests'] = gate.confirmed_requests
        result['nativeDisableObserved'] = gate.native_disable_count
        result['connectionEvidenceComplete'] = close_gate_evidence(gate)
        result['pipeEOF'] = gate.stream is None or gate.stream.eof
        result['passed'] = (result['passed'] and result['observerCleanupComplete'] and result['pipeEOF']
                            and result['connectionEvidenceComplete'])
        if physical_unplug and result['passed']:
            try:
                with D.CLOCK.private_file(gate.journal.path.with_suffix('.connections.jsonl')) as evidence:
                    events = [json.loads(line) for line in evidence]
                D.require(len(events) == gate.stream.connection_count, 'connection-evidence-incomplete')
                result['s7InformationBeforeNegative'] = G.unplug_information_before_negative(
                    events, gate.native_events, gate.started, result['f5Endpoint'])
            except (OSError, KeyError, TypeError, ValueError, RuntimeError, AttributeError):
                result.update(passed=False, connectionEvidenceComplete=False, stopReason='connection-evidence-incomplete')
    return result


def source_bindings(repo):
    paths = [repo / 'Package.swift']
    paths += [path for name in ('Sources', 'Tests', 'scripts') for path in (repo / name).rglob('*')
              if path.is_file() and '__pycache__' not in path.parts]
    return {str(path.relative_to(repo)): D.digest(path) for path in paths}


def verification_root(bundle, repo=None):
    # The frozen runner lives in the bundle. A manifest must never select a second ledger.
    roots = [p for p in bundle.parents if p.name == 'verification' and p.parent.name == '.local']
    D.require(len(roots) == 1 and bundle == bundle.resolve()
              and (repo is None or roots[0] == repo / '.local/verification'), 'invalid-shared-budget')
    return D.private_directory(roots[0])


def prepare(directory, exit_only=False, unattended=False, scope=None, owner_complete_site=None, batch=1):
    D.require(not unattended or exit_only, 'unattended-requires-exit-only')
    D.require(scope is None or (scope in (*CONFIRMED_C_SCOPES, *SHARED_BRANCHES.values())
                                and not exit_only and not unattended), 'invalid-prepare-scope')
    scope = scope or (UNATTENDED_EXIT_SCOPE if unattended else EXIT_SCOPE if exit_only else SCOPE)
    D.require((owner_complete_site is not None) == (scope in OWNER_COMPLETE_SCOPES),
              'owner-complete-site-required')
    D.require(type(batch) is int and batch in batches_for(scope),
              'invalid-shared-batch')
    repo = Path(__file__).resolve().parents[1]
    bundle = Path(directory).absolute()
    if scope in SHARED_BRANCHES.values():
        verification_root(bundle, repo)
    bundle.mkdir(mode=0o700)
    D.private_directory(bundle)
    bindings = source_bindings(repo)
    for name in ('scripts', 'bin', 'state'):
        (bundle / name).mkdir(mode=0o700)
    with D.CLOCK.private_file(bundle / 'build.log', create=True) as log:
        subprocess.run([sys.executable, str(repo / 'scripts/build-menu-bar-app.py'),
                        '--output', str(bundle / 'Extilume.app'), '-c', 'release'],
                       cwd=repo, stdout=log, stderr=log, check=True)
        subprocess.run(['swift', 'build', '-c', 'release', '--product', 'extilume-probe'],
                       cwd=repo, stdout=log, stderr=log, check=True)
    binary_directory = subprocess.check_output(['swift', 'build', '-c', 'release', '--show-bin-path'],
                                               cwd=repo, text=True).strip()
    probe = bundle / 'bin/extilume-probe'
    shutil.copy2(Path(binary_directory) / 'extilume-probe', probe)
    probe.chmod(0o700)
    D.require(source_bindings(repo) == bindings, 'source-changed-during-build')
    for name, digest in bindings.items():
        path = bundle / 'source' / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes((repo / name).read_bytes())
        path.chmod(0o600)
        D.require(D.digest(path) == digest, 'source-changed-during-freeze')
    for name in TOOLS:
        target = bundle / 'scripts' / name
        target.write_bytes((bundle / 'source/scripts' / name).read_bytes())
        target.chmod(0o600)
    return freeze_candidate(bundle, repo, bindings, scope, owner_complete_site, batch)


def freeze_candidate(bundle, repo, bindings, scope, owner_complete_site, batch):
    actions = SCOPE_ACTIONS[scope]
    sleep = 'sleep' in actions
    probe = bundle / 'bin/extilume-probe'
    if owner_complete_site is not None:
        site = D.CLOCK.load_private(owner_complete_site)
        validate_owner_complete_site(bundle, site, 'F1' if scope == WAKE_RESTORATION_OWNER_SCOPE else 'F4')
        target = bundle / OWNER_COMPLETE_TOOL
        target.write_bytes((bundle / 'source' / OWNER_COMPLETE_TOOL).read_bytes())
        target.chmod(0o600)
        D.save_new(bundle / OWNER_COMPLETE_MAP, site)
    budget = repo / '.local/verification' / ('normal-recovery-budgets' if sleep else 'exit-provenance-budgets')
    shared = scope in SHARED_BRANCHES.values()
    if shared:
        budget = verification_root(bundle, repo) / 'shared-recovery-budgets' / D.digest(bundle / APP_IMAGE)
        budget.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        D.private_directory(budget.parent)
        D.save_new(bundle / 'matrix.json', shared_matrix(budget.name, D.digest(probe), bindings))
    budget.mkdir(mode=0o700, parents=True, exist_ok=True)
    D.private_directory(budget)
    files = {str(path.relative_to(bundle)): D.digest(path) for path in bundle.rglob('*')
             if path.is_file()}
    manifest = dict(version=1, scope=scope, candidate=str(uuid.uuid4()), budgetDirectory=str(budget),
                    files=files, sources=bindings, macOS=platform.mac_ver()[0], architecture=platform.machine())
    if shared:
        branch = next(name for name, value in SHARED_BRANCHES.items() if value == scope)
        manifest.update(batch=batch, branch=branch, candidate=slot_id(files[APP_IMAGE], branch, batch))
    D.save_new(bundle / 'manifest.json', manifest)
    template = dict(approved=False, scope=scope, candidate=manifest['candidate'],
        manifestSHA256=D.digest(bundle / 'manifest.json'), probeSHA256=D.digest(probe),
        macOS=manifest['macOS'], architecture=manifest['architecture'], bootSession=None,
        expectedC=None, internalHardwareIdentity=None, records=[], daily=None,
        calibrationApplicable=False, lidOpenAndUnlocked=False, rescueOperator='user',
        rescueActions=list(SCOPE_RESCUE_ACTIONS.get(scope, DEFAULT_RESCUE_ACTIONS)), actions=list(actions),
        maximumNativeDisableAttempts=native_disable_limit(scope),
        maximumSleepRequests=1 if sleep else 0,
        confirmationMethod='machine-evidence' if scope == UNATTENDED_EXIT_SCOPE else 'local-dialog', normalWakeReadiness=sleep)
    if shared:
        template.update(batch=batch, branch=branch, matrixSHA256=files['matrix.json'])
    if scope in CONFIRMED_C_SCOPES:
        template['expectedInitialC'] = None
    template.update({key: 1 for key, (scopes, _) in SPECIAL_LIMITS.items() if scope in scopes})
    D.save_new(bundle / 'field.template.json', template)
    return dict(prepared=True, fieldReady=False, scope=scope)


def native_disable_limit(scope):
    if scope == INITIAL_OWNER_LOSS_SCOPE:
        return 0
    return 2 if 'sleep' in SCOPE_ACTIONS[scope] and scope not in SLEEP_STOPS else 1


def batches_for(scope):
    return SHARED_BATCHES if scope in SHARED_BRANCHES.values() and scope != PRIMARY_RETURN_SCOPE else (1,)


def slot_id(app_digest, branch, batch):
    # A new directory, tool copy or field file cannot create a fourth attempt for this image.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'extilume/recovery/{app_digest}/{branch}/{batch}'))


def json_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def shared_matrix(app_digest, probe_digest, sources):
    rows = {}
    for branch, scope in SHARED_BRANCHES.items():
        rows[branch] = dict(scope=scope, actions=list(SCOPE_ACTIONS[scope]),
            nativeDisables=native_disable_limit(scope), sleepRequests=int('sleep' in SCOPE_ACTIONS[scope]),
            ownerFaults=int(scope in OWNER_PREFIXES), helperFaults=int(scope == STABLE_HELPER_LOSS_SCOPE),
            physicalUnplugs=int(scope == PHYSICAL_UNPLUG_SCOPE), debuggerRequired=scope in OWNER_COMPLETE_SCOPES,
            primaryReturns=int(scope == PRIMARY_RETURN_SCOPE),
            slots=[slot_id(app_digest, branch, n) for n in batches_for(scope)])
    return dict(version=1, appSHA256=app_digest, probeSHA256=probe_digest, sourcesSHA256=json_digest(sources),
        architecture=platform.machine(),
        macOS=platform.mac_ver()[0], build=subprocess.check_output(['/usr/bin/sw_vers', '-buildVersion'], text=True).strip(),
        model=subprocess.check_output(['/usr/sbin/sysctl', '-n', 'hw.model'], text=True).strip(),
        branches=rows, pending=list(PENDING_BRANCHES), requiredPerCriticalBranch=len(SHARED_BATCHES),
        historicalCredit=0, automaticRetry=False, hardwareAcceptance=False)


def prepare_matrix(directory, site_map, batch):
    """Build once, then give each single session its own immutable input and empty state."""
    root = Path(directory).absolute()
    repo = Path(__file__).resolve().parents[1]
    verification_root(root, repo)
    root.mkdir(mode=0o700)
    first = next(iter(SHARED_BRANCHES))
    base = root / first
    prepare(base, scope=SHARED_BRANCHES[first], batch=batch)
    manifest = D.CLOCK.load_private(base / 'manifest.json')
    for branch, scope in SHARED_BRANCHES.items():
        if branch == first or batch not in batches_for(scope):
            continue
        target = root / branch
        shutil.copytree(base, target, ignore=lambda path, names: (
            {'matrix.json', 'manifest.json', 'field.template.json', 'state'} if Path(path) == base else set()))
        (target / 'state').mkdir(mode=0o700)
        freeze_candidate(target, repo, manifest['sources'], scope,
                         site_map if scope in OWNER_COMPLETE_SCOPES else None, batch)
        copy = D.CLOCK.load_private(target / 'manifest.json')
        D.require(all(copy['files'].get(key) == value for key, value in manifest['files'].items()),
                  'shared-candidate-changed')
    D.require(source_bindings(repo) == manifest['sources'], 'source-changed-during-freeze')
    shutil.copy2(base / 'matrix.json', root / 'matrix.json')
    return dict(prepared=True, fieldReady=False, batch=batch, branches=[b for b, scope in SHARED_BRANCHES.items() if batch in batches_for(scope)],
                pending=len(PENDING_BRANCHES))


def check_shared_slot(bundle, manifest, field, stack):
    scope, files = manifest['scope'], manifest['files']
    if scope not in SHARED_BRANCHES.values():
        D.require(all(key not in field for key in ('batch', 'branch', 'matrixSHA256')), 'unexpected-shared-slot')
        return None
    branch, batch = field.get('branch'), field.get('batch')
    image = files[APP_IMAGE]
    matrix = shared_matrix(image, files['bin/extilume-probe'], manifest['sources'])
    D.require(type(batch) is int and batch in batches_for(scope) and type(manifest.get('batch')) is int
              and batch == manifest['batch'] and branch == manifest.get('branch')
              and SHARED_BRANCHES.get(branch) == scope and manifest['candidate'] == slot_id(image, branch, batch)
              and files['matrix.json'] == field.get('matrixSHA256') == D.digest(bundle / 'matrix.json')
              and json_digest(D.CLOCK.load_private(bundle / 'matrix.json')) == json_digest(matrix), 'shared-slot-unbound')
    budget = verification_root(bundle) / 'shared-recovery-budgets' / image
    D.require(str(budget) == manifest['budgetDirectory'], 'invalid-shared-budget')
    D.private_directory(budget.parent)
    D.private_directory(budget)
    fd = os.open(budget, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError('shared-batch-busy') from None
    signature = D.signature(field.get('expectedInitialC') or field['expectedC'])
    environment = dict(matrixSHA256=files['matrix.json'],
                       displayBindingSHA256=json_digest([signature, field['internalHardwareIdentity']]))
    site = files.get(OWNER_COMPLETE_MAP)
    for name, row in matrix['branches'].items():
        for index, key in enumerate(row['slots'], 1):
            journal = budget / (key + '.jsonl')
            settled = budget / (key + '.settled.json')
            if not os.path.lexists(journal):
                D.require(not any(os.path.lexists(journal.with_suffix(ext))
                                  for ext in ('.settled.json', '.native', '.connections.jsonl'))
                          and not (name == branch and index < batch),
                          'shared-slot-history-incomplete')
                continue
            D.require(key != manifest['candidate'], 'shared-slot-used')
            D.require(os.path.lexists(settled), 'shared-batch-stopped')
            receipt = D.CLOCK.load_private(settled)
            previous = D.private_directory(receipt['bundle'])
            D.require(verification_root(previous) == budget.parent.parent
                      and receipt == settlement(previous, journal, environment, row['scope']), 'shared-batch-stopped')
            if row['debuggerRequired']:
                previous_site = D.digest(previous / OWNER_COMPLETE_MAP)
                D.require(site is None or previous_site == site, 'shared-debugger-site-changed')
                site = previous_site
    return environment


def settlement_files(scope):
    files = {'manifest.json', 'matrix.json', 'result.json'}
    native = {'policy.json', 'stopped', *(role + '-process.json' for role in G.ROLES)}
    if scope != INITIAL_OWNER_LOSS_SCOPE:
        native.add('initial-consumed.json')
    if 'sleep' in SCOPE_ACTIONS[scope]:
        files.update(('before-clock.json', 'after-clock.json', 'suspension.json'))
    if scope in WAKE_OWNER_SCOPES:
        native.add('wake-consumed.json')
    if scope in OWNER_PREFIXES:
        prefix = OWNER_PREFIXES[scope]
        files.update((prefix + '-clock.json', prefix + '-application.json', prefix + '-restored-record.private.json'))
        native.add(prefix + '-quit-consumed.json')
        if scope in OWNER_COMPLETE_SCOPES:
            files.add(OWNER_COMPLETE_MAP)
            native.update((prefix + '-stop-evidence.json', prefix + '-owner-exit.json', prefix + '-owner-termination.json'))
        elif scope in APPLIED_OWNER_PHASES:
            native.update(('applied-owner-exit.json', 'applied-owner-decision.json'))
        else:
            native.add('initial-owner-fault.json')
        final = prefix + '-after-quit'
    elif scope == PHYSICAL_UNPLUG_SCOPE:
        files.update(('f5-unplug-evidence.json', 'f5-markers.jsonl',
                      'f5-detached-application.json', 'f5-reconnected-application.json'))
        native.add('f5-quit-consumed.json')
        final = 'f5-after-quit'
    elif scope == STABLE_HELPER_LOSS_SCOPE:
        files.update(('helper-loss-closeout-record.backup.json', 'helper-loss-closeout-complete.json',
                      'helper-loss-clock.json', 'helper-loss-exit-result.json', 'handoff-pipe-eof.json'))
        native.update(('helper-fault-owner-restoration.json', 'helper-fault-decision.json'))
        final = 'helper-exit-final'
    else:
        final = 'exit'
    if scope != STABLE_HELPER_LOSS_SCOPE:
        native.add('restoration.json')
    if scope == PRIMARY_RETURN_SCOPE:
        files.update(('primary-owned.private.json', 'state/recovery-record.json'))
        native.add('primary-consumed.json')
    files.update(f'{phase}-{part}.json' for phase in ('preflight', final) for part in ('1', '2', 'internal'))
    return files, native


def evidence_digest(path):
    with D.CLOCK.private_file(path) as stream:
        return hashlib.sha256(stream.buffer.read()).hexdigest()


def settlement(bundle, journal, environment, scope):
    D.require(not os.path.lexists(bundle / 'state/internal-session/recovery-record.json'),
              'shared-internal-responsibility-pending')
    if scope == PRIMARY_RETURN_SCOPE:
        D.restored(D.CLOCK.load_private(bundle / 'state/recovery-record.json'))
    else:
        D.require(not os.path.lexists(bundle / 'state/recovery-record.json'), 'shared-layout-responsibility-pending')
    # Check required originals at settlement, then pin every extra readback and receipt as well.
    files, receipts = settlement_files(scope)
    try:
        native = D.private_directory(journal.with_suffix('.native'))
        files.update(p.name for p in bundle.iterdir() if p.suffix in ('.json', '.jsonl'))
        receipts.update(p.name for p in native.iterdir() if p.suffix == '.json')
        return dict(environment, journalSHA256=evidence_digest(journal), bundle=str(bundle),
                    connectionsSHA256=evidence_digest(journal.with_suffix('.connections.jsonl')),
                    native={name: evidence_digest(native / name) for name in sorted(receipts)},
                    evidence={name: evidence_digest(bundle / name) for name in sorted(files)})
    except (OSError, ValueError) as error:
        raise RuntimeError('shared-evidence-incomplete') from error


def helper_restoration_verified(result):
    return (result.get('scope') == STABLE_HELPER_LOSS_SCOPE
            and all(result.get(key) is True for key in ('faultObservationVerified',
                    'faultSoftwareRestorationVerified', 'faultPhysicalEndpointVerified'))
            and type(result.get('nativeDisableObserved')) is int and result['nativeDisableObserved'] == 1
            and result.get('confirmationOutcome') == 'confirmed' and 'stopReason' not in result)


def settle_shared_slot(bundle, gate, environment, result, exit_report):
    if environment is None:
        return
    complete = (helper_restoration_verified(result) and exit_report.get('completed') is True
                if gate.stable_helper_loss else result['passed'] is True)
    # Keep safety closeout independent. A final blocked status alone cannot release the next joint trial.
    # F1 already has a pending quit, so its menu is deliberately suppressed.
    if result.get('scope') in (*APPLIED_OWNER_PHASES, *INITIAL_OWNER_SCOPES, WAKE_OWNER_COMPLETE_SCOPE,
                               STABLE_HELPER_LOSS_SCOPE) and result.get('firstFaultPermissionsVerified') is not True:
        return False
    if complete and gate.stream.eof and not gate.stream.connection_error and gate.stream.error is None:
        path = gate.journal.path
        D.require(D.CLOCK.load_private(bundle / 'result.json') == result, 'shared-result-changed')
        if gate.stable_helper_loss:
            D.require(D.CLOCK.load_private(bundle / 'helper-loss-exit-result.json') == exit_report
                      and D.CLOCK.load_private(bundle / 'handoff-pipe-eof.json')['connectionEvidenceComplete'] is True,
                      'shared-helper-closeout-unverified')
        D.save_new(path.with_suffix('.settled.json'), settlement(bundle, path, environment, result['scope']))
        return True
    return False


def validate_field(bundle, manifest, field):
    scope = manifest['scope']
    D.require(manifest['version'] == 1 and scope in SCOPE_ACTIONS and scope == field['scope']
              and field['approved'] is True and field['candidate'] == manifest['candidate']
              and field['manifestSHA256'] == D.digest(bundle / 'manifest.json'), 'field-authorization-required')
    actions = SCOPE_ACTIONS[scope]
    sleep = 'sleep' in actions
    disable_limit = native_disable_limit(scope)
    D.require(field['actions'] == list(actions)
              and type(field['maximumNativeDisableAttempts']) is int and field['maximumNativeDisableAttempts'] == disable_limit
              and type(field['maximumSleepRequests']) is int and field['maximumSleepRequests'] == (1 if sleep else 0)
              and field['confirmationMethod'] == ('machine-evidence' if scope == UNATTENDED_EXIT_SCOPE else 'local-dialog')
              and field['rescueOperator'] == 'user'
              and field['rescueActions'] == list(SCOPE_RESCUE_ACTIONS.get(scope, DEFAULT_RESCUE_ACTIONS))
              and field['calibrationApplicable'] is True and field['lidOpenAndUnlocked'] is True
              and field['daily'] is None and field.get('normalWakeReadiness') is sleep, 'field-handoff-or-limits-missing')
    for key, (scopes, error) in SPECIAL_LIMITS.items():
        D.require((type(field.get(key)) is int and field[key] == 1) if scope in scopes else key not in field, error)
    D.require(not any(key.startswith('maximum') and key not in SPECIAL_LIMITS
                      and key not in ('maximumNativeDisableAttempts', 'maximumSleepRequests') for key in field),
              'unknown-action-limit')
    D.require(field['macOS'] == manifest['macOS'] == platform.mac_ver()[0]
              and field['architecture'] == manifest['architecture'] == platform.machine(), 'environment-changed')
    D.require(uuid.UUID(field['bootSession']).int != 0
              and str(uuid.UUID(field['internalHardwareIdentity']['bootSession'])) == str(uuid.UUID(field['bootSession']))
              and type(field['internalHardwareIdentity']['registryEntryID']) is int
              and field['internalHardwareIdentity']['registryEntryID'] > 0, 'invalid-internal-proof')
    D.validate_record_inventory(field)
    if scope in OBSERVED_C_SCOPES:
        D.require('expectedC' in field and field['expectedC'] is None
                  and isinstance(field.get('expectedInitialC'), dict), 'observed-c-field-required')
        D.signature(field['expectedInitialC'])
    elif scope in CONFIRMED_C_SCOPES:
        D.require(isinstance(field.get('expectedInitialC'), dict), 'distinct-confirmed-c-required')
        validate_new_layout(field['expectedInitialC'], field['expectedC'])
    else:
        D.require('expectedInitialC' not in field, 'unapproved-initial-c')
        D.signature(field['expectedC'])
    D.require(all('..' not in Path(name).parts and not Path(name).is_absolute() for name in manifest['files']),
              'invalid-candidate-path')
    required = {'Extilume.app/Contents/MacOS/Extilume', 'bin/extilume-probe'} | {'scripts/' + name for name in TOOLS}
    if scope in OWNER_COMPLETE_SCOPES:
        required |= {OWNER_COMPLETE_TOOL, OWNER_COMPLETE_MAP}
    D.require(required <= set(manifest['files']) and manifest['sources'], 'incomplete-candidate')
    for name, expected in manifest['files'].items():
        path = bundle / name
        D.require(not any(parent.is_symlink() for parent in (path, *path.parents))
                  and D.digest(path) == expected, 'frozen-tool-changed')
    for name, digest in manifest['sources'].items():
        D.require(manifest['files'].get('source/' + name) == digest, 'source-binding-mismatch')
    if scope in SHARED_BRANCHES.values():
        D.require(all(manifest['sources'].get('scripts/' + tool) == manifest['files']['scripts/' + tool]
                      for tool in TOOLS), 'tool-source-binding-mismatch')
    D.require(field['probeSHA256'] == manifest['files']['bin/extilume-probe'], 'probe-binding-mismatch')
    if scope in OWNER_COMPLETE_SCOPES:
        D.require(manifest['files'][OWNER_COMPLETE_TOOL] == manifest['sources'][OWNER_COMPLETE_TOOL],
                  'owner-complete-tool-source-unbound')
        site = frozen_owner_site(bundle / OWNER_COMPLETE_MAP, manifest)
        validate_owner_complete_site(bundle, site, 'F1' if scope == WAKE_RESTORATION_OWNER_SCOPE else 'F4')
        return site


def describe_helper_closeout(bundle, *, use_backup=False):
    bundle = D.private_directory(Path(bundle).absolute())
    D.require(Path(__file__).resolve() == bundle / 'scripts/run-recovery-batch.py', 'run-frozen-copy-required')
    manifest = D.CLOCK.load_private(bundle / 'manifest.json')
    D.require(manifest['version'] == 1 and manifest['scope'] == STABLE_HELPER_LOSS_SCOPE
              and uuid.UUID(manifest['candidate']).int != 0, 'helper-closeout-candidate-invalid')
    files = manifest['files']
    for name in ['bin/extilume-probe', 'Extilume.app/Contents/MacOS/Extilume', *('scripts/' + tool for tool in TOOLS)]:
        path = bundle / name
        D.require(name in files and not any(parent.is_symlink() for parent in (path, *path.parents))
                  and D.digest(path) == files[name], 'frozen-tool-changed')
    result_path = bundle / 'result.json'
    result = D.CLOCK.load_private(result_path)
    D.require(helper_restoration_verified(result), 'helper-closeout-result-unverified')
    budget = D.private_directory(Path(manifest['budgetDirectory']))
    native = budget / (manifest['candidate'] + '.native')
    proof = native / 'helper-fault-owner-restoration.json'
    D.CLOCK.load_private(proof)
    app_registration = native / 'app-process.json'
    D.CLOCK.load_private(app_registration)
    record = bundle / ('helper-loss-closeout-record.backup.json' if use_backup else 'state/internal-session/recovery-record.json')
    D.CLOCK.load_private(record)
    expected_c = bundle / 'helper-loss-final-2.json'
    D.CLOCK.load_private(expected_c)
    return dict(scope=HELPER_CLOSEOUT_SCOPE, approved=False, authorizedAtNanoseconds=None,
                candidate=manifest['candidate'], manifestSHA256=D.digest(bundle / 'manifest.json'),
                resultSHA256=D.digest(result_path), ownerProofSHA256=D.digest(proof),
                appRegistrationSHA256=D.digest(app_registration),
                recordSHA256=D.digest(record), expectedCSHA256=D.digest(expected_c))


def verify_helper_authorization(template, authorization, observed):
    authorized_at = authorization.get('authorizedAtNanoseconds')
    D.require(set(authorization) == set(template) and authorization.get('approved') is True
              and type(authorized_at) is int and 0 < authorized_at <= observed and observed - authorized_at < 30 * D.NS
              and all(authorization[key] == value for key, value in template.items()
                      if key not in ('approved', 'authorizedAtNanoseconds')), 'helper-closeout-authorization-invalid')


def verify_helper_clearance_receipt(bundle, template, authorization, receipt):
    record = bundle / 'state/internal-session/recovery-record.json'
    completed = receipt.get('completedAtNanoseconds')
    observed = D.CLOCK.native_bounds(D.CLOCK.native_sample())[1]
    backup = bundle / 'helper-loss-closeout-record.backup.json'
    D.CLOCK.load_private(backup)
    D.require(isinstance(receipt.get('candidate'), str)
              and uuid.UUID(receipt['candidate']) == uuid.UUID(template['candidate'])
              and receipt.get('recordSHA256') == template['recordSHA256']
              and receipt.get('recordAbsent') is True and type(completed) is int
              and completed <= observed
              and not os.path.lexists(record) and D.digest(backup) == template['recordSHA256'],
              'helper-closeout-receipt-invalid')
    verify_helper_authorization(template, authorization, completed)


def closeout_helper_record(bundle):
    bundle = D.private_directory(Path(bundle).absolute())
    template = describe_helper_closeout(bundle)
    authorization_path = bundle / 'helper-loss-closeout.authorized.json'
    authorization = D.CLOCK.load_private(authorization_path)
    verify_helper_authorization(template, authorization, D.CLOCK.native_bounds(D.CLOCK.native_sample())[1])
    subprocess.run([str(bundle / 'bin/extilume-probe'), '--closeout-stable-helper-loss',
                    '--allow-record-write', str(authorization_path)], check=True, timeout=30,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    receipt = D.CLOCK.load_private(bundle / 'helper-loss-closeout-complete.json')
    verify_helper_clearance_receipt(bundle, template, authorization, receipt)
    return dict(completed=True, candidate=template['candidate'], recordAbsent=True)


def describe_helper_exit(bundle):
    bundle = D.private_directory(Path(bundle).absolute())
    closeout = describe_helper_closeout(bundle, use_backup=True)
    authorization_path = bundle / 'helper-loss-closeout.authorized.json'
    receipt_path = bundle / 'helper-loss-closeout-complete.json'
    with D.CLOCK.private_file(authorization_path) as stream:
        authorization_bytes = stream.buffer.read()
    with D.CLOCK.private_file(receipt_path) as stream:
        receipt_bytes = stream.buffer.read()
    authorization, receipt = json.loads(authorization_bytes), json.loads(receipt_bytes)
    verify_helper_clearance_receipt(bundle, closeout, authorization, receipt)
    return dict(closeout, scope=HELPER_EXIT_SCOPE,
                closeoutAuthorizationSHA256=hashlib.sha256(authorization_bytes).hexdigest(),
                closeoutReceiptSHA256=hashlib.sha256(receipt_bytes).hexdigest())


def run_authorized_helper_exit(backend, manifest_digest, result_digest):
    bundle, gate = backend.bundle, backend.gate
    template = describe_helper_exit(bundle)
    D.require(gate.stable_helper_loss and gate.closed and gate.stopped
              and template['manifestSHA256'] == manifest_digest and template['resultSHA256'] == result_digest
              and D.CLOCK.load_private(bundle / 'result.json').get('observerCleanupComplete') is True,
              'helper-exit-original-batch-unbound')
    app = {key: gate.roles['app'][key] for key in ('pid', 'startSeconds', 'startMicroseconds')}
    registration = gate.native_budget_directory / 'app-process.json'
    D.require(D.CLOCK.load_private(registration) == app
              and D.digest(registration) == template['appRegistrationSHA256'], 'helper-exit-original-app-unbound')
    with D.CLOCK.private_file(gate.native_budget_directory / 'stopped') as stopped:
        D.require(not stopped.read() and not os.path.lexists(gate.native_budget_directory / 'wake-consumed.json'),
                  'helper-exit-stop-markers-changed')
    path = bundle / 'helper-loss-exit.authorized.json'
    with D.CLOCK.private_file(path) as stream:
        authorization_bytes = stream.buffer.read()
    authorization = json.loads(authorization_bytes)
    verify_helper_authorization(template, authorization, backend.now()[0])
    deadline = authorization['authorizedAtNanoseconds'] + 30 * D.NS
    report = dict(scope=HELPER_EXIT_SCOPE, completed=False, normalQuitRequested=False)
    original_journal = backend.journal
    journal = D.Journal(bundle, template['candidate'], hashlib.sha256(authorization_bytes).hexdigest())
    try:
        backend.journal = journal
        backend.finish_helper_exit(deadline, report)
    except Exception as error:
        code = str(error) if type(error) is RuntimeError else ''
        report['stopReason'] = code if code and all(c in 'abcdefghijklmnopqrstuvwxyz-' for c in code) else 'helper-exit-evidence-failed'
    finally:
        backend.journal = original_journal
        journal.close()
        D.save_new(bundle / 'helper-loss-exit-result.json', report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prep = commands.add_parser('prepare', help='构建并冻结隔离候选，不启动App或改变显示')
    prep.add_argument('--directory', required=True)
    prep.add_argument('--batch', type=int, choices=SHARED_BATCHES, help='共享验收中的批次，默认第一批')
    matrix = commands.add_parser('prepare-matrix', help='用同一签名构建冻结一批独立模板，不启动或授权')
    matrix.add_argument('--directory', required=True)
    matrix.add_argument('--site-map', required=True)
    matrix.add_argument('--batch', type=int, choices=SHARED_BATCHES, default=1)
    scopes = prep.add_mutually_exclusive_group()
    scopes.add_argument('--exit-only', action='store_true', help='独立冻结一次停用、一次正常退出、零睡眠的诊断候选')
    scopes.add_argument('--confirmed-c-sleep', dest='scope', action='store_const', const=CONFIRMED_C_SLEEP_SCOPE,
                        help='冻结确认新C、睡眠唤醒后正常退出的候选')
    scopes.add_argument('--observed-c-sleep', dest='scope', action='store_const', const=OBSERVED_C_SLEEP_SCOPE,
                        help='冻结按用户实测排列确认新C的睡眠候选')
    scopes.add_argument('--confirmed-c-exit', dest='scope', action='store_const', const=CONFIRMED_C_EXIT_SCOPE,
                        help='冻结确认新C后直接退出、零睡眠的候选')
    scopes.add_argument('--stable-helper-loss', dest='scope', action='store_const', const=STABLE_HELPER_LOSS_SCOPE,
                        help='冻结稳定仅外屏时一次候选helper失效、零睡眠的候选')
    scopes.add_argument('--physical-unplug', dest='scope', action='store_const', const=PHYSICAL_UNPLUG_SCOPE,
                        help='冻结一次停用、一次人工 HDMI 拔插、零睡眠的 F5 候选')
    scopes.add_argument('--initial-owner-loss', dest='scope', action='store_const', const=INITIAL_OWNER_LOSS_SCOPE,
                        help='冻结首次显示提交前一次候选 owner 失效、零停用和零睡眠的 F3 候选')
    scopes.add_argument('--first-success-owner-loss', dest='scope', action='store_const', const=FIRST_SUCCESS_OWNER_SCOPE,
                        help='冻结首次停用成功并独立读回后一次主控失效，零睡眠')
    scopes.add_argument('--stable-owner-loss', dest='scope', action='store_const', const=STABLE_OWNER_SCOPE,
                        help='冻结稳定仅外屏且可交互后一次主控失效，零睡眠')
    scopes.add_argument('--return-to-primary', dest='scope', action='store_const', const=PRIMARY_RETURN_SCOPE,
                        help='冻结一次停用、切回外屏主屏及退出恢复的联合收尾，无睡眠或故障')
    scopes.add_argument('--manual-pause-sleep', dest='scope', action='store_const', const=PAUSED_SLEEP_SCOPE,
                        help='冻结一次手动恢复双屏、保持暂停跨睡眠后退出的候选')
    scopes.add_argument('--wake-wait-stop', dest='scope', action='store_const', const=WAITING_STOP_SCOPE,
                        help='冻结一次睡眠、醒后等待外屏期间退出的候选，禁止再次停用')
    scopes.add_argument('--initial-owner-complete', dest='scope', action='store_const', const=INITIAL_OWNER_COMPLETE_SCOPE,
                        help='冻结首次内屏停用提交在途的一次候选 owner 失效，零睡眠')
    scopes.add_argument('--wake-restoration-owner-loss', dest='scope', action='store_const', const=WAKE_RESTORATION_OWNER_SCOPE,
                        help='冻结正常睡眠及重应用后，在退出恢复中的一次候选 owner 失效')
    scopes.add_argument('--wake-owner-complete', dest='scope', action='store_const', const=WAKE_OWNER_COMPLETE_SCOPE,
                        help='冻结确认当前排列后一次睡眠、醒后重新停用提交在途的一次 owner 失效')
    prep.add_argument('--site-map', help='F1、F2 或 F4 当前签名映像与系统 Complete 的已核验停点表')
    prep.add_argument('--unattended', action='store_true', help='仅用于零睡眠退出机器证据，不记录人工画面确认')
    run = commands.add_parser('run', help='执行已授权的固定单轮，按冻结清单限制动作')
    run.add_argument('--bundle', required=True)
    run.add_argument('--field', required=True)
    describe = commands.add_parser('describe-helper-closeout', help='只读输出记录结清授权模板')
    describe.add_argument('--bundle', required=True)
    closeout = commands.add_parser('closeout-helper-record', help='执行单独授权的辅助失效记录结清')
    closeout.add_argument('--bundle', required=True)
    describe_exit = commands.add_parser('describe-helper-exit', help='只读输出原候选 App 正常退出的授权模板')
    describe_exit.add_argument('--bundle', required=True)
    unplug = commands.add_parser('verify-f5-unplug', help='离线核对拔线后、插回前的内屏恢复端点及保守时限')
    unplug.add_argument('--evidence', required=True)
    owner_stop = commands.add_parser('verify-owner-stop', help='离线核对 F1／F2／F4 当次停点、调用者及恢复责任')
    owner_stop.add_argument('--bundle', required=True)
    owner_stop.add_argument('--site-map', required=True)
    owner_stop.add_argument('--evidence', required=True)
    args = parser.parse_args(argv)
    gate = None
    lock = ExitStack()
    try:
        if args.command == 'prepare-matrix':
            print(json.dumps(prepare_matrix(args.directory, args.site_map, args.batch)))
            return 0
        if args.command == 'prepare':
            D.require(not args.unattended or args.exit_only, 'unattended-requires-exit-only')
            options = {}
            if args.scope is not None:
                options['scope'] = args.scope
            if args.exit_only:
                options['exit_only'] = True
            if args.unattended:
                options['unattended'] = True
            if args.site_map is not None:
                options['owner_complete_site'] = args.site_map
            if args.batch is not None:
                options['batch'] = args.batch
            print(json.dumps(prepare(args.directory, **options)))
            return 0
        if args.command == 'describe-helper-closeout':
            print(json.dumps(describe_helper_closeout(args.bundle), ensure_ascii=False))
            return 0
        if args.command == 'closeout-helper-record':
            print(json.dumps(closeout_helper_record(args.bundle), ensure_ascii=False))
            return 0
        if args.command == 'describe-helper-exit':
            print(json.dumps(describe_helper_exit(args.bundle), ensure_ascii=False))
            return 0
        if args.command == 'verify-f5-unplug':
            try:
                endpoint = G.physical_unplug_endpoint(D.CLOCK.load_private(args.evidence))
            except (OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError) as error:
                reason = str(error) if type(error) is RuntimeError and str(error).startswith('unplug-') else 'unplug-evidence-invalid'
                print(json.dumps(dict(endpointVerified=False, reason=reason)))
                return 1
            print(json.dumps(endpoint))
            return 0
        if args.command == 'verify-owner-stop':
            bundle = D.private_directory(Path(args.bundle).absolute())
            evidence = D.CLOCK.load_private(args.evidence)
            app_path = 'Extilume.app/Contents/MacOS/Extilume'
            manifest = D.CLOCK.load_private(bundle / 'manifest.json')
            if OWNER_COMPLETE_MAP in manifest['files']:
                site = frozen_owner_site(args.site_map, manifest)
                D.require(manifest['scope'] in OWNER_COMPLETE_SCOPES
                          and OWNER_PREFIXES[manifest['scope']].upper() == evidence['branch'], 'owner-stop-scope-unbound')
            else:
                D.require(manifest.get('scope') not in OWNER_COMPLETE_SCOPES, 'owner-stop-map-missing')
                site = D.CLOCK.load_private(args.site_map)
            D.require(manifest['architecture'] == 'arm64' and site['macOS'] == manifest['macOS']
                      and site['appSHA256'] == manifest['files'][app_path] == D.digest(bundle / app_path)
                      and evidence['processes']['owner']['executable'] == str(bundle / app_path),
                      'owner-stop-image-unbound')
            print(json.dumps(G.owner_native_stop(evidence, site)))
            return 0
        if not sys.stdin.isatty():
            print('现场执行需要保持开启的交互终端；未领取额度或执行动作。', file=sys.stderr)
            return 1
        bundle = D.private_directory(Path(args.bundle).absolute())
        D.require(Path(__file__).resolve() == bundle / 'scripts/run-recovery-batch.py', 'run-frozen-copy-required')
        field_digest = D.digest(args.field)
        manifest_digest = D.digest(bundle / 'manifest.json')
        field = D.CLOCK.load_private(args.field)
        manifest = D.CLOCK.load_private(bundle / 'manifest.json')
        site = validate_field(bundle, manifest, field)
        D.require(D.digest(args.field) == field_digest and field['manifestSHA256'] == manifest_digest
                  == D.digest(bundle / 'manifest.json'), 'input-changed-during-validation')
        boot = subprocess.check_output(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'], text=True).strip()
        D.require(str(uuid.UUID(boot)) == str(uuid.UUID(field['bootSession'])), 'boot-changed')
        app = bundle / 'Extilume.app/Contents/MacOS/Extilume'
        binaries = {role: dict(executable=str(app), sha256=manifest['files']['Extilume.app/Contents/MacOS/Extilume'])
                    for role in G.ROLES}
        scope = manifest['scope']
        if scope in OWNER_COMPLETE_SCOPES and argv is None and not sys.flags.isolated:
            # The selected developer tools ship LLDB for system Python. Revalidate before taking the lock.
            os.execv('/usr/bin/python3', ['/usr/bin/python3', '-I', '-B', str(Path(__file__).resolve()), *sys.argv[1:]])
        environment = check_shared_slot(bundle, manifest, field, lock)
        debugger = None
        if scope in OWNER_COMPLETE_SCOPES:
            debugger = preflight_owner_debugger(bundle, manifest_digest, manifest['files'][OWNER_COMPLETE_TOOL])
            D.require(D.digest(args.field) == field_digest and D.digest(bundle / 'manifest.json') == manifest_digest,
                      'input-changed-during-validation')
        gate = G.RecoveryBatchGate(manifest['budgetDirectory'], manifest['candidate'], field_digest, binaries,
                                  lambda: D.CLOCK.native_bounds(D.CLOCK.native_sample())[1],
                                  normal_wake_readiness=field['normalWakeReadiness'], exit_only=scope in EXIT_SCOPES,
                                  confirmed_c_exit=scope == CONFIRMED_C_EXIT_SCOPE,
                                  stable_helper_loss=scope == STABLE_HELPER_LOSS_SCOPE,
                                  physical_unplug=scope == PHYSICAL_UNPLUG_SCOPE,
                                  initial_owner_loss=scope == INITIAL_OWNER_LOSS_SCOPE,
                                  initial_owner_complete=scope == INITIAL_OWNER_COMPLETE_SCOPE,
                                  wake_restoration_owner_loss=scope == WAKE_RESTORATION_OWNER_SCOPE,
                                  wake_owner_complete=scope == WAKE_OWNER_COMPLETE_SCOPE,
                                  applied_owner_loss=APPLIED_OWNER_PHASES.get(scope), sleep_stop=SLEEP_STOPS.get(scope),
                                  return_to_primary=scope == PRIMARY_RETURN_SCOPE)
        backend = BatchMac(bundle, field, gate)
        backend.initial_owner_debugger = debugger
        backend.owner_complete_site = site
        result = execute(backend, gate, unattended=scope == UNATTENDED_EXIT_SCOPE, scope=scope)
        D.save_new(bundle / 'result.json', result)
        result_digest = D.digest(bundle / 'result.json')
        print(json.dumps(result, ensure_ascii=False), flush=True)
        exit_report = {}
        if result.get('faultPhysicalEndpointVerified') is False:
            print('双屏可用性未通过核验。请保留内屏，确认外屏能显示和操作后再决定是否切回仅外屏。', file=sys.stderr, flush=True)
        if not result['pipeEOF']:
            handoff = '已停止本轮；保留采集管道等待用户安全交接。'
            if scope == PHYSICAL_UNPLUG_SCOPE and result.get('faultHandoffRequired'):
                handoff += '若 HDMI 仍断开，请接回原端口。'
            print(handoff, file=sys.stderr, flush=True)
            exit_pending = scope == STABLE_HELPER_LOSS_SCOPE and helper_restoration_verified(result)
            while not gate.stream.eof:
                try:
                    if exit_pending and os.path.lexists(bundle / 'helper-loss-exit.authorized.json'):
                        exit_pending = False
                        try:
                            exit_report = run_authorized_helper_exit(backend, manifest_digest, result_digest)
                            print(json.dumps(exit_report, ensure_ascii=False), flush=True)
                        except Exception:
                            print('原候选退出授权未通过核验；等待人工交接。', file=sys.stderr, flush=True)
                    time.sleep(.1)
                except KeyboardInterrupt:
                    continue
            complete = close_gate_evidence(gate)
            D.save_new(bundle / 'handoff-pipe-eof.json', dict(pipeEOF=True, passed=False, connectionEvidenceComplete=complete))
        settled = settle_shared_slot(bundle, gate, environment, result, exit_report)
        if settled is not None:
            print(json.dumps(dict(slotSettled=settled, originalPassed=result['passed'], hardwareAcceptance=False)),
                  flush=True)
            return 0 if settled else 1
        return 0 if result['passed'] else 1
    except Exception as error:
        if gate is None and type(error) is RuntimeError and str(error).startswith(('shared-', 'invalid-shared-')):
            print(f'共享批次未通过核对，未领取额度或启动显示会话。（{error}）', file=sys.stderr)
            return 1
        if gate is None and type(error) is RuntimeError and str(error) in {
            'owner-complete-debugger-unavailable', 'owner-complete-check-timeout', 'owner-complete-check-failed'
        }:
            print('调试预检未通过，未领取额度或启动显示会话。请核对 /usr/bin/python3、LLDB 和当前附加条件。'
                  f'（{error}）', file=sys.stderr)
            return 1
        print('候选未就绪或本轮已停止；检查私有回执和已消费额度。', file=sys.stderr)
        return 1
    finally:
        try:
            if gate is not None:
                close_gate_evidence(gate)
        finally:
            lock.close()


if __name__ == '__main__':
    raise SystemExit(main())
