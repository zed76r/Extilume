"""固定恢复或退出诊断单轮；prepare只构建隔离候选，run须绑定现场清单及已有授权。"""
import argparse
from contextlib import ExitStack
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
INITIAL_OWNER_SCOPES = (INITIAL_OWNER_LOSS_SCOPE, INITIAL_OWNER_COMPLETE_SCOPE)
OWNER_COMPLETE_SCOPES = (INITIAL_OWNER_COMPLETE_SCOPE, WAKE_RESTORATION_OWNER_SCOPE)
UNPLUG_EXIT_ACTION = 'quit-restored-unplug'
INITIAL_OWNER_EXIT_ACTION = 'quit-restored-initial-owner'
WAKE_OWNER_EXIT_ACTION = 'quit-restored-wake-owner'
HELPER_CLOSEOUT_SCOPE = 'stable-helper-loss-record-closeout-v1'
HELPER_EXIT_SCOPE = 'stable-helper-loss-app-exit-v1'
HELPER_EXIT_ACTION = 'quit-cleared-helper-fault'
OBSERVED_C_SCOPES = (OBSERVED_C_SLEEP_SCOPE, WAKE_RESTORATION_OWNER_SCOPE)
CONFIRMED_C_SCOPES = (CONFIRMED_C_SLEEP_SCOPE, CONFIRMED_C_EXIT_SCOPE, *OBSERVED_C_SCOPES)
EXIT_SCOPES = (EXIT_SCOPE, UNATTENDED_EXIT_SCOPE, STABLE_HELPER_LOSS_SCOPE, PHYSICAL_UNPLUG_SCOPE,
               *INITIAL_OWNER_SCOPES)
SCOPE_ACTIONS = {SCOPE: G.ACTIONS, EXIT_SCOPE: G.EXIT_ACTIONS, UNATTENDED_EXIT_SCOPE: G.EXIT_ACTIONS,
                 CONFIRMED_C_SLEEP_SCOPE: G.ACTIONS, CONFIRMED_C_EXIT_SCOPE: G.CONFIRMED_C_EXIT_ACTIONS,
                 OBSERVED_C_SLEEP_SCOPE: G.ACTIONS, STABLE_HELPER_LOSS_SCOPE: ('start', 'lose-helper'),
                 PHYSICAL_UNPLUG_SCOPE: ('start', 'observe-unplug', UNPLUG_EXIT_ACTION),
                 INITIAL_OWNER_LOSS_SCOPE: ('start',), INITIAL_OWNER_COMPLETE_SCOPE: ('start',),
                 WAKE_RESTORATION_OWNER_SCOPE: G.ACTIONS}
DEFAULT_RESCUE_ACTIONS = ('normal-quit-once', 'user-takes-over')
SCOPE_RESCUE_ACTIONS = {
    STABLE_HELPER_LOSS_SCOPE: ('normal-quit-once-before-fault', 'user-takes-over'),
    PHYSICAL_UNPLUG_SCOPE: ('normal-quit-once-before-fault', 'verified-quit-once-after-reconnect', 'user-takes-over'),
    INITIAL_OWNER_LOSS_SCOPE: ('normal-quit-once-before-fault', 'verified-quit-once-after-initial-owner-fault', 'user-takes-over'),
    INITIAL_OWNER_COMPLETE_SCOPE: ('normal-quit-once-before-fault', 'verified-quit-once-after-initial-owner-fault', 'user-takes-over'),
    WAKE_RESTORATION_OWNER_SCOPE: ('normal-quit-once-before-fault', 'verified-quit-once-after-wake-owner-fault', 'user-takes-over'),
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


def validate_new_layout(initial, proposed):
    initial, proposed = D.signature(initial), D.signature(proposed)
    D.require(initial != proposed, 'distinct-confirmed-c-required')
    D.require(all(initial[role][key] == proposed[role][key] for role in initial
                  for key in ('identity', 'main', 'mode', 'rotation')), 'confirmed-c-identity-or-mode-changed')


def load_owner_complete_debugger(bundle):
    package = Path(subprocess.check_output(['/usr/bin/xcrun', 'lldb', '-P'], text=True, timeout=5).strip()).resolve()
    D.require(package.is_dir(), 'owner-complete-debugger-unavailable')
    sys.path.insert(0, str(package))
    try:
        spec = importlib.util.spec_from_file_location('owner_complete', bundle / OWNER_COMPLETE_TOOL)
        observer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(observer)
        D.require(Path(observer.lldb.__file__).resolve().is_relative_to(package), 'owner-complete-debugger-unbound')
        observer.debugserver = package.parent / 'debugserver'
        D.require(observer.debugserver.is_file(), 'owner-complete-debugserver-unavailable')
        return observer
    finally:
        sys.path.remove(str(package))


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
                continue
            if not any(name in arguments for name in ('Extilume', 'extilume-probe', 'native-primary-preparation')):
                continue
            image = self.pid_path(pid)
            if image is None or Path(image).name not in ('Extilume', 'extilume-probe', 'native-primary-preparation'):
                continue
            parents = [role for role, binding in self.gate.roles.items() if binding['pid'] == parent]
            D.require(len(parents) == 1, 'unexpected-controller')
            binding = self.gate.roles[parents[0]]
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
                prefix = 'f1' if self.field['scope'] == WAKE_RESTORATION_OWNER_SCOPE else (
                    'f4' if self.gate.initial_owner_complete else 'f3')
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
            if self.gate.next_action < len(self.gate.actions):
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

    def read_C(self, phase, expected=None):
        expected = D.signature(self.active_C if expected is None else expected)
        snapshots = []
        for index in (1, 2):
            self.tick(force=True)
            value = self.witness('--display-snapshot')
            D.save_new(self.bundle / f'{phase}-{index}.json', value)
            D.require(D.signature(value) == expected, 'c-or-mode-mismatch')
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
        reply = self.wait_application('sleep')
        self.gate.verify_sleep(before, after, evidence, reply, self.field['probeSHA256'])
        observation = self.confirm_wake_display(reply)
        if self.field.get('scope') == WAKE_RESTORATION_OWNER_SCOPE:
            self.wake_visual_at = observation['continuousNs']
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

    def handoff_app_control(self, action):
        D.require(action in ('status', HELPER_EXIT_ACTION)
                  or (action == UNPLUG_EXIT_ACTION and self.field['scope'] == PHYSICAL_UNPLUG_SCOPE)
                  or (action == INITIAL_OWNER_EXIT_ACTION and self.field['scope'] in INITIAL_OWNER_SCOPES)
                  or (action == WAKE_OWNER_EXIT_ACTION and self.field['scope'] == WAKE_RESTORATION_OWNER_SCOPE),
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
        D.require(initial.get('sessionState') == {'recoveryIncomplete': {}}
                  and initial.get('actions') == ['retry-recovery'], 'helper-exit-unexpected-initial-status')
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
        self.report['f5DetachedApplicationBlocked'] = (status.get('sessionState') in (
            {'recoveryIncomplete': {}}, {'quitFailed': {}}, {'quitWaitingForDisplays': {}})
            and status.get('actions') == ['retry-recovery'])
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
        status = self.fault_status()
        while status.get('physicalUnplugQuitReady') is not True:
            self.wait()
            status = self.fault_status()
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
        gate.verify_restoration(expected_C, hardware, snapshots, internal, requested_at, self.now()[0])
        self.report['f5ExitVerified'] = True

    def open_initial_owner_visual(self):
        initial = (self.gate.initial_owner_loss or self.gate.initial_owner_complete) and self.gate.next_action == 0
        after_wake = (self.field.get('scope') == WAKE_RESTORATION_OWNER_SCOPE
                      and self.gate.confirmed_requests == 4 and self.wake_visual_at is not None)
        D.require((initial or after_wake)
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
        self.journal.append(dict(event='initial-owner-confirmation-window-ready', continuousNs=event['continuousNs']))

    def read_initial_owner_visual(self, deadline):
        fd = self.initial_owner_visual_process.stdout.fileno()
        while True:
            self.tick()
            remaining = deadline - self.now()[0]
            if remaining <= 0:
                return None
            if b'\n' in self.initial_owner_visual_buffer:
                line, self.initial_owner_visual_buffer = self.initial_owner_visual_buffer.split(b'\n', 1)
                event = json.loads(line)
                D.require(set(event) == {'event', 'clock', 'continuousNs'}
                          and event['event'] in ('ready', 'confirmed', 'cancelled')
                          and event['clock'] == 'mach_continuous_time/ns'
                          and D.CLOCK.uint(event['continuousNs']) <= self.now()[0], 'initial-owner-visual-event-invalid')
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
            return None
        try:
            with process.stdin as stream:
                stream.write(b'readback-ready\n')
        except BrokenPipeError:
            return None
        self.journal.append(dict(event='initial-owner-confirmation-window-released', continuousNs=released))
        event = self.read_initial_owner_visual(deadline)
        if event is not None:
            D.require(event['event'] != 'ready', 'initial-owner-visual-duplicate-ready')
            if event['event'] == 'confirmed':
                D.require(released <= event['continuousNs'] < deadline, 'initial-owner-visual-outside-window')
        elif process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        return event

    def initial_owner_preparation(self, name, prefix):
        gate = self.gate
        D.require(gate.verifying and gate.next_action == 1
                  and gate.confirmed_requests == gate.native_disable_count == 0
                  and gate.dispatched_controls == {'start'}, 'initial-owner-fault-prefix-incomplete')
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
        for name in G.ROLES:
            D.require(preparation[name] == {key: gate.roles[name][key]
                      for key in ('pid', 'startSeconds', 'startMicroseconds')}, 'initial-owner-preparation-unbound')
        original = preparation['applying']
        G.initial_owner_applying_record(self.active_C, self.field['internalHardwareIdentity'], original)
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
        directory = gate.native_budget_directory
        before = D.CLOCK.native_bounds(D.CLOCK.native_sample())
        D.require(prepared_at <= before[0] and before[1] < min(gate.deadline, prepared_at + 10 * D.NS),
                  'initial-owner-preparation-expired')
        request = dict(preparationSHA256=digest, requestedAtNanoseconds=before[0])
        deadline = min(gate.deadline, before[0] + 10 * D.NS)
        pending = directory / '.initial-owner-fault-authorized.pending'
        D.save_new(pending, request)
        self.journal.append(dict(event='consume-before-initial-owner-fault', continuousLowerNs=before[0]))
        gate.check_roles(G.ROLES)
        gate.tick()
        self.require_initial_owner_visual_waiting()
        self.report['faultHandoffRequired'] = True
        os.link(pending, directory / 'initial-owner-fault-authorized.json', follow_symlinks=False)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

        while not (all(G.process_has_exited(gate.roles[role]) for role in ('owner', 'helper'))
                   and any(event['stage'] == 'initialOwnerFaultExitObserved' for event in gate.native_events)):
            self.wait()
        self.tick()
        receipt_digest = D.digest(directory / 'initial-owner-fault.json')
        receipt = D.CLOCK.load_private(directory / 'initial-owner-fault.json')
        consumed = D.CLOCK.uint(receipt['consumedAtNanoseconds'])
        exits = [event for event in gate.native_events if event['stage'] == 'initialOwnerFaultExitObserved']
        recovered = [event for event in gate.native_events if event['role'] == 'helper'
                     and event['stage'] in ('restorationStarted', 'restorationVerified')]
        D.require(receipt.get('authorization') == request and receipt.get('deadlineNanoseconds') == deadline
                  and len(exits) == 1 and before[0] <= consumed <= exits[0]['continuousNs'] < deadline
                  and [event['stage'] for event in recovered] == ['restorationStarted', 'restorationVerified']
                  and consumed <= recovered[0]['continuousNs'] <= recovered[1]['continuousNs'] < deadline
                  and not any(os.path.lexists(directory / name) for name in ('initial-consumed.json', 'wake-consumed.json')),
                  'initial-owner-fault-or-helper-unproved')
        return self.verify_owner_fault_recovery(preparation['applying'], preparation['app'], 'f3', before, deadline, {
            'initial-owner-fault-ready.json': digest,
            'initial-owner-fault.json': receipt_digest,
        })

    def initial_owner_complete_fault(self):
        gate = self.gate
        D.require(gate.initial_owner_complete and self.initial_owner_debugger is not None,
                  'owner-complete-prefix-incomplete')
        name = 'initial-owner-complete'
        preparation, prepared_at, ready_digest = self.initial_owner_preparation(name, 'f4')
        directory = gate.native_budget_directory
        record_path = self.bundle / 'state/internal-session/recovery-record.json'
        original = preparation['applying']
        ready_deadline = min(gate.deadline, prepared_at + 10 * D.NS)
        site = D.CLOCK.load_private(self.bundle / OWNER_COMPLETE_MAP)
        owner = gate.roles['owner']
        context = dict(owner=owner, bootSession=self.field['internalHardwareIdentity']['bootSession'],
                       session=original['session'], generation=original['generation'])

        def remaining_stop_time():
            remaining = (ready_deadline - self.now()[0]) / D.NS
            D.require(remaining > 0, 'owner-complete-preparation-expired')
            return time.monotonic() + remaining

        gate.check_roles(G.ROLES)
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
                self.journal.append(dict(event='release-observed-first-disable', continuousNs=release_at))
                os.link(pending, directory / (name + '-authorized.json'), follow_symlinks=False)
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

                before = D.CLOCK.native_bounds(D.CLOCK.native_sample())
                observer.continue_to_stop(remaining_stop_time())
                dispatch = observer.enter_call()
                dispatch_at = self.now()[0]
                observer.continue_to_stop(remaining_stop_time())
                first = observer.inspect_body()
                self.tick()
                while gate.native_disable_count == 0:
                    remaining_stop_time()
                    self.wait()
                gate.check_roles(G.ROLES)
                at_stop = D.CLOCK.load_private(record_path)
                released = D.CLOCK.load_private(directory / (name + '-released.json'))
                consumed = D.CLOCK.uint(D.CLOCK.load_private(directory / 'initial-consumed.json'))
                D.require(G.record_key(at_stop) == G.record_key(original)
                          and D.digest(directory / (name + '-ready.json')) == ready_digest
                          and released.get('authorization') == release
                          and released.get('deadlineNanoseconds') == ready_deadline
                          and release_at <= released['consumedAtNanoseconds'] <= consumed <= dispatch_at
                          and gate.native_disable_count == 1 and gate.native_disable_pending
                          and not os.path.lexists(directory / 'wake-consumed.json'),
                          'owner-complete-release-or-record-unbound')
                checked = observer.inspect_body()
                evidence = dict(branch='F4', appSHA256=gate.binaries['owner']['sha256'],
                                processes=gate.roles, recordAtStop=at_stop, expectedC=self.active_C,
                                internalHardwareIdentity=self.field['internalHardwareIdentity'],
                                dispatchStop=dict(dispatch, **context),
                                firstStop=dict(first, **context), checkedStop=dict(checked, **context))
                G.owner_native_stop(evidence, site)
                proof = directory / 'f4-stop-evidence.json'
                D.save_new(proof, evidence)
                deadline = min(gate.deadline, before[0] + 10 * D.NS)
                requested_at = self.now()[0]
                D.require(before[1] <= requested_at < min(ready_deadline, deadline),
                          'owner-complete-fault-expired')
                fault = dict(owner=preparation['owner'], preparationSHA256=ready_digest, stopSHA256=D.digest(proof),
                             requestedAtNanoseconds=requested_at, deadlineNanoseconds=deadline)
                self.require_initial_owner_visual_waiting()
                gate.check_roles(G.ROLES)
                self.journal.append(dict(event='consume-before-f4-owner-fault', continuousLowerNs=before[0]))
                gate.stop_native_budget(exclusive=True)
                D.save_new(directory / 'f4-owner-termination.json', fault)

                def authorize_current_stop():
                    gate.check_roles(G.ROLES)
                    D.require(self.now()[0] < min(ready_deadline, deadline), 'owner-complete-fault-expired')
                    gate.complete_fault_at = requested_at
                    self.report['faultHandoffRequired'] = True

                observer.terminate(checked, authorize_current_stop)
            except BaseException:
                gate._latch_stop()
                raise

        return self.wait_owner_complete_recovery(original, 'f4', fault, before, deadline,
            'initialOwnerCompleteFaultExitObserved', {name + '-ready.json': ready_digest, proof.name: fault['stopSHA256']})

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
        site = D.CLOCK.load_private(self.bundle / OWNER_COMPLETE_MAP)
        self.tick(force=True)
        D.require(D.CLOCK.load_private(record_path) == original, 'wake-restoration-record-changed')
        owner = gate.roles['owner']
        with ExitStack() as attachment:
            observer = attachment.enter_context(self.initial_owner_debugger.observe_owner(owner, site, 'F1'))
            attachment.enter_context(gate.observe_traced_owner(self.initial_owner_debugger.debugserver))
            gate.request('stop', lambda: gate.control_application('stop')['result'] == 'accepted',
                         lambda: self.wake_restoration_fault(original, site, record_path, observer, attachment))

    def wake_restoration_fault(self, original, site, record_path, observer, attachment):
        gate = self.gate
        directory = gate.native_budget_directory
        self.require_initial_owner_visual_waiting()
        before = D.CLOCK.native_bounds(D.CLOCK.native_sample())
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
        while not (all(G.process_has_exited(gate.roles[role]) for role in ('owner', 'helper'))
                   and any(item['stage'] == event for item in gate.native_events)):
            D.require(self.now()[0] < deadline, 'owner-complete-recovery-expired')
            self.wait()
        self.tick()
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
        self.report['faultSoftwareRestorationVerified'] = True
        confirmation = self.confirm_initial_owner_visual(deadline)
        physical_endpoint = False
        after = None
        if confirmation is not None and confirmation['event'] == 'confirmed':
            self.read_C(prefix + '-final')
            after = D.CLOCK.native_bounds(D.CLOCK.native_sample())
            physical_endpoint = after[1] < deadline and D.CLOCK.sleep_bounds(before, after)[0] == 0
        D.save_new(self.bundle / (prefix + '-clock.json'), dict(before=before, confirmation=confirmation, after=after))
        self.report['faultPhysicalEndpointVerified'] = physical_endpoint
        ready_key = 'wakeRestorationOwnerFaultQuitReady' if prefix == 'f1' else 'initialOwnerFaultQuitReady'
        blocked_state = 'quitFailed' if prefix == 'f1' else 'recoveryIncomplete'
        application = gate.control_application('status')
        while application.get(ready_key) is not True:
            self.wait()
            application = gate.control_application('status')
        D.require(application.get('sessionState') == {blocked_state: {}}
                  and application.get('actions') == ['retry-recovery']
                  and application.get('selectedMode') == application.get('stateMode') == 'externalOnly'
                  and application.get('requiresExplicitActivation') is False,
                  'initial-owner-application-not-blocked')
        self.check_records()
        D.require(D.CLOCK.load_private(record_path) == restored
                  and all(D.digest(directory / name) == digest for name, digest in proof_digests.items()),
                  'initial-owner-evidence-changed')
        D.save_new(self.bundle / (prefix + '-application.json'), application)
        self.report['faultObservationVerified'] = True

        self.finish_owner_fault_quit(directory, record_path, expected, app, prefix=prefix)
        return True

    def finish_owner_fault_quit(self, directory, record_path, expected, app, prefix):
        gate = self.gate
        wake_restoration = prefix == 'f1'
        D.require((gate.wake_restoration_owner_loss if wake_restoration else
                   (gate.initial_owner_loss or gate.initial_owner_complete))
                  and self.report.get('faultObservationVerified') is True
                  and gate.dispatched_controls == ({'start', 'restore', 'confirm-user', 'stop'} if wake_restoration
                                                   else {'start'}), 'owner-fault-quit-not-ready')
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
        self.handoff_app_control(WAKE_OWNER_EXIT_ACTION if wake_restoration else INITIAL_OWNER_EXIT_ACTION)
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
        self.report[prefix + 'ExitVerified'] = True

    def dispatch_helper_fault(self, request):
        directory = self.gate.native_budget_directory
        D.require(self.gate.stable_helper_loss and self.gate.stopped
                  and (directory / 'stopped').is_file(), 'helper-loss-dispatch-not-ready')
        pending = directory / '.helper-fault-request.pending'
        D.save_new(pending, request)
        self.tick()
        self.report['faultHandoffRequired'] = True
        os.link(pending, directory / 'helper-fault-request.json', follow_symlinks=False)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def cancel_unclaimed_helper_fault(self):
        directory = self.gate.native_budget_directory
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fd = os.open('helper-fault-decision.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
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

    def stable_helper_fault(self):
        gate = self.gate
        D.require(self.field['scope'] == STABLE_HELPER_LOSS_SCOPE and self.field['maximumHelperFaults'] == 1
                  and gate.stable_helper_loss
                  and gate.confirmed_requests == gate.next_action == gate.native_disable_count == 1
                  and not gate.native_disable_pending and not gate.dispatched_controls - {'start'}
                  and self.registered_roles == {'owner', 'helper'} and self.helper_loss_started is None,
                  'helper-loss-prefix-incomplete')
        self.start_recorder()
        record_path = self.bundle / 'state/internal-session/recovery-record.json'
        owned = D.CLOCK.load_private(record_path)
        hardware = self.field['internalHardwareIdentity']
        G.stable_helper_loss_record(self.active_C, hardware, owned)
        active = self.witness('--display-snapshot')
        inner = next(d for d in self.active_C['displays'] if D.WIRE.identity_case(d['identity']) == 'builtIn')
        disabled = self.witness('--internal-display-snapshot', dict(
            identity=inner['identityUUID'], numericIDHint=inner['id'], hardwareIdentity=hardware))
        G.stable_helper_loss_displays(self.active_C, hardware, active, disabled)
        D.save_new(self.bundle / 'helper-loss-stable.private.json', dict(
            record=owned, snapshot=active, internal=disabled))
        before = self.fault_status()
        D.require(before['sessionState'] == {'applied': {}} and before['requiresExplicitActivation'] is False,
                  'helper-loss-not-applied')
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
        self.report['faultSoftwareRestorationVerified'] = True
        self.visual('仅在内外两屏均正常且可操作、未采取救援时点「正常」。', checkpoint='after-helper-loss')
        after_clock = D.CLOCK.native_bounds(D.CLOCK.native_sample())
        D.require(after_clock[1] < self.safety_deadline
                  and D.CLOCK.sleep_bounds(before_clock, after_clock)[0] == 0, 'helper-loss-clock-window')
        self.tick()
        D.save_new(self.bundle / 'helper-loss-clock.json', dict(before=before_clock, after=after_clock))
        self.report.update(faultPhysicalEndpointVerified=True,
                           faultConservativeElapsedNs=after_clock[1] - self.helper_loss_started)
        self.safety_deadline = min(gate.deadline, after_clock[1] + 10 * D.NS)
        after = self.fault_status()
        self.report['faultApplication'] = {key: after[key] for key in
            ('sessionState', 'actions', 'selectedMode', 'stateMode', 'requiresExplicitActivation')}
        D.require(after['sessionState'] == {'recoveryIncomplete': {}} and after['actions'] == ['retry-recovery'],
                  'helper-loss-application-not-blocked')
        self.read_C('helper-loss-final')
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
        return self.gate.verify_exit(self.active_C, self.field['internalHardwareIdentity'], snapshots, internal)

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
            gate.verify_restoration(self.active_C, self.field['internalHardwareIdentity'], snapshots, internal,
                                    self.safety_requested_at, self.now()[0], G.process_has_exited)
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
    initial_owner_complete = scope == INITIAL_OWNER_COMPLETE_SCOPE
    wake_restoration_owner_loss = scope == WAKE_RESTORATION_OWNER_SCOPE
    D.require(not helper_loss or gate.stable_helper_loss, 'helper-loss-dispatch-not-ready')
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
            elif physical_unplug:
                message += '本轮最多停用内屏一次。请只在拔插窗口提示时操作 HDMI，不请求睡眠。'
            elif wake_restoration_owner_loss:
                message += '本轮最多停用内屏两次、睡眠一次。醒后仅外屏可用确认后，才在退出恢复中验证一次原 owner 失效。'
            elif sleep:
                message += '本轮最多两次停用、一次睡眠和一次正常退出；异常即停止。'
            else:
                message += '本轮最多一次停用和一次正常退出，不请求睡眠；异常即停止。'
            if new_layout and sleep:
                message += '进入睡眠时请按本轮约定唤醒；若刚熄屏，请继续等待。'
            backend.visual(message)
        if initial_owner_loss:
            backend.open_initial_owner_visual()
        gate.launch_application(backend.bundle / 'state', backend.field['bootSession'])
        gate.wait_for_standby(wait=backend.wait)
        if initial_owner_loss:
            backend.start_recorder()
        if initial_owner_complete:
            verify_start = backend.initial_owner_complete_fault
        elif initial_owner_loss:
            verify_start = backend.initial_owner_fault
        else:
            verify_start = lambda: gate.verify_application('start', backend.wait_application('start'))
        gate.request('start', lambda: gate.control_application('start')['result'] == 'accepted',
                     verify_start)
        if initial_owner_loss:
            if backend.report.get('f4ExitVerified' if initial_owner_complete else 'f3ExitVerified') is True:
                result['passed'] = backend.report.get('faultPhysicalEndpointVerified') is True
                if not result['passed']:
                    result['stopReason'] = 'physical-anomaly-or-unconfirmed'
        elif gate.exit_only:
            if not unattended:
                if helper_loss:
                    backend.confirm_active_display_with_resources(
                        '请确认内屏已停用，外屏画面正常且可操作。确认后模拟一次 helper 失效。双屏恢复后请立即确认画面。',
                        phase='stable')
                    backend.stable_helper_fault()
                elif physical_unplug:
                    backend.collect_physical_unplug()
                else:
                    backend.visual('请确认内屏已停用，外屏画面正常且可操作；确认后仅请求一次正常退出。')
        else:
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
            else:
                backend.read_C('confirmed-C')
                gate.confirm_configuration_visual(wait=backend.wait)
            gate.request('confirm-user', lambda: gate.control_application('confirm-user')['result'] == 'accepted',
                         lambda: gate.verify_application('confirm-user', backend.wait_application('confirm-user')))
            if new_layout:
                backend.read_C('post-confirmed-C')
        if sleep:
            backend.preflight()
            before = backend.capture('before')
            backend.start_recorder()
            gate.request('sleep', lambda: backend.sleep_once() is None, lambda: backend.sleep_and_verify(before))
        if wake_restoration_owner_loss:
            backend.wake_restoration_stop()
            result['passed'] = backend.report.get('f1ExitVerified') is True and backend.report.get('faultPhysicalEndpointVerified') is True
            if not result['passed']:
                result['stopReason'] = 'physical-anomaly-or-unconfirmed'
        elif not helper_loss and not physical_unplug and not initial_owner_loss:
            gate.request('stop', lambda: gate.control_application('stop')['result'] == 'accepted', backend.exit_and_verify)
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
        if helper_loss and backend.report.get('faultHandoffRequired'):
            try:
                result['unclaimedFaultCancelled'] = backend.cancel_unclaimed_helper_fault()
            except OSError:
                result['unclaimedFaultCancelled'] = False
        elif not ((physical_unplug or initial_owner_loss or wake_restoration_owner_loss)
                  and backend.report.get('faultHandoffRequired')):
            if helper_loss and backend.helper_loss_started is not None:
                backend.helper_loss_started = backend.safety_deadline = None
            try:
                result['safetyHandoff'] = backend.safety_handoff()
            except BaseException:
                result['safetyHandoff'] = dict(userHandoffRequired=True, recoveryVerified=False)
    finally:
        if ((physical_unplug or initial_owner_loss or wake_restoration_owner_loss)
                and backend.report.get('faultHandoffRequired') and not result['passed']
                and not backend.report.get('f1ExitVerified')):
            result.setdefault('safetyHandoff', dict(userHandoffRequired=True, recoveryVerified=False))
        result.update(getattr(backend, 'report', {}))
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
    return result


def source_bindings(repo):
    paths = [repo / 'Package.swift']
    paths += [path for name in ('Sources', 'Tests', 'scripts') for path in (repo / name).rglob('*')
              if path.is_file() and '__pycache__' not in path.parts]
    return {str(path.relative_to(repo)): D.digest(path) for path in paths}


def prepare(directory, exit_only=False, unattended=False, scope=None, owner_complete_site=None):
    D.require(not unattended or exit_only, 'unattended-requires-exit-only')
    D.require(scope is None or (scope in (*CONFIRMED_C_SCOPES, STABLE_HELPER_LOSS_SCOPE, PHYSICAL_UNPLUG_SCOPE,
                                         *INITIAL_OWNER_SCOPES)
                                and not exit_only and not unattended), 'invalid-prepare-scope')
    scope = scope or (UNATTENDED_EXIT_SCOPE if unattended else EXIT_SCOPE if exit_only else SCOPE)
    D.require((owner_complete_site is not None) == (scope in OWNER_COMPLETE_SCOPES),
              'owner-complete-site-required')
    actions = SCOPE_ACTIONS[scope]
    sleep = 'sleep' in actions
    repo = Path(__file__).resolve().parents[1]
    bundle = Path(directory).absolute()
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
    if owner_complete_site is not None:
        site = D.CLOCK.load_private(owner_complete_site)
        validate_owner_complete_site(bundle, site, 'F1' if scope == WAKE_RESTORATION_OWNER_SCOPE else 'F4')
        target = bundle / OWNER_COMPLETE_TOOL
        target.write_bytes((bundle / 'source' / OWNER_COMPLETE_TOOL).read_bytes())
        target.chmod(0o600)
        D.save_new(bundle / OWNER_COMPLETE_MAP, site)
    budget = repo / '.local/verification' / ('normal-recovery-budgets' if sleep else 'exit-provenance-budgets')
    budget.mkdir(mode=0o700, parents=True, exist_ok=True)
    D.private_directory(budget)
    files = {str(path.relative_to(bundle)): D.digest(path) for path in bundle.rglob('*')
             if path.is_file()}
    manifest = dict(version=1, scope=scope, candidate=str(uuid.uuid4()), budgetDirectory=str(budget),
                    files=files, sources=bindings, macOS=platform.mac_ver()[0], architecture=platform.machine())
    D.save_new(bundle / 'manifest.json', manifest)
    template = dict(approved=False, scope=scope, candidate=manifest['candidate'],
        manifestSHA256=D.digest(bundle / 'manifest.json'), probeSHA256=D.digest(probe),
        macOS=manifest['macOS'], architecture=manifest['architecture'], bootSession=None,
        expectedC=None, internalHardwareIdentity=None, records=[], daily=None,
        calibrationApplicable=False, lidOpenAndUnlocked=False, rescueOperator='user',
        rescueActions=list(SCOPE_RESCUE_ACTIONS.get(scope, DEFAULT_RESCUE_ACTIONS)), actions=list(actions),
        maximumNativeDisableAttempts=0 if scope == INITIAL_OWNER_LOSS_SCOPE else 2 if sleep else 1,
        maximumSleepRequests=1 if sleep else 0,
        confirmationMethod='machine-evidence' if unattended else 'local-dialog', normalWakeReadiness=sleep)
    if scope in CONFIRMED_C_SCOPES:
        template['expectedInitialC'] = None
    if scope == STABLE_HELPER_LOSS_SCOPE:
        template['maximumHelperFaults'] = 1
    if scope == PHYSICAL_UNPLUG_SCOPE:
        template['maximumPhysicalUnplugs'] = 1
    if scope == INITIAL_OWNER_LOSS_SCOPE:
        template['maximumInitialOwnerFaults'] = 1
    if scope == INITIAL_OWNER_COMPLETE_SCOPE:
        template['maximumInitialOwnerCompleteFaults'] = 1
    if scope == WAKE_RESTORATION_OWNER_SCOPE:
        template['maximumWakeRestorationOwnerFaults'] = 1
    D.save_new(bundle / 'field.template.json', template)
    return dict(prepared=True, fieldReady=False, scope=scope)


def validate_field(bundle, manifest, field):
    scope = manifest['scope']
    D.require(manifest['version'] == 1 and scope in SCOPE_ACTIONS and scope == field['scope']
              and field['approved'] is True and field['candidate'] == manifest['candidate']
              and field['manifestSHA256'] == D.digest(bundle / 'manifest.json'), 'field-authorization-required')
    actions = SCOPE_ACTIONS[scope]
    sleep = 'sleep' in actions
    disable_limit = 0 if scope == INITIAL_OWNER_LOSS_SCOPE else 2 if sleep else 1
    D.require(field['actions'] == list(actions)
              and type(field['maximumNativeDisableAttempts']) is int and field['maximumNativeDisableAttempts'] == disable_limit
              and type(field['maximumSleepRequests']) is int and field['maximumSleepRequests'] == (1 if sleep else 0)
              and field['confirmationMethod'] == ('machine-evidence' if scope == UNATTENDED_EXIT_SCOPE else 'local-dialog')
              and field['rescueOperator'] == 'user'
              and field['rescueActions'] == list(SCOPE_RESCUE_ACTIONS.get(scope, DEFAULT_RESCUE_ACTIONS))
              and field['calibrationApplicable'] is True and field['lidOpenAndUnlocked'] is True
              and field['daily'] is None and field.get('normalWakeReadiness') is sleep, 'field-handoff-or-limits-missing')
    D.require((type(field.get('maximumHelperFaults')) is int and field['maximumHelperFaults'] == 1)
              if scope == STABLE_HELPER_LOSS_SCOPE else 'maximumHelperFaults' not in field,
              'helper-loss-limit-mismatch')
    D.require((type(field.get('maximumPhysicalUnplugs')) is int and field['maximumPhysicalUnplugs'] == 1)
              if scope == PHYSICAL_UNPLUG_SCOPE else 'maximumPhysicalUnplugs' not in field,
              'unplug-limit-mismatch')
    D.require((type(field.get('maximumInitialOwnerFaults')) is int and field['maximumInitialOwnerFaults'] == 1)
              if scope == INITIAL_OWNER_LOSS_SCOPE else 'maximumInitialOwnerFaults' not in field,
              'initial-owner-fault-limit-mismatch')
    D.require((type(field.get('maximumInitialOwnerCompleteFaults')) is int and field['maximumInitialOwnerCompleteFaults'] == 1)
              if scope == INITIAL_OWNER_COMPLETE_SCOPE else 'maximumInitialOwnerCompleteFaults' not in field,
              'owner-complete-fault-limit-mismatch')
    D.require((type(field.get('maximumWakeRestorationOwnerFaults')) is int and field['maximumWakeRestorationOwnerFaults'] == 1)
              if scope == WAKE_RESTORATION_OWNER_SCOPE else 'maximumWakeRestorationOwnerFaults' not in field,
              'wake-restoration-owner-fault-limit-mismatch')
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
    D.require(field['probeSHA256'] == manifest['files']['bin/extilume-probe'], 'probe-binding-mismatch')
    if scope in OWNER_COMPLETE_SCOPES:
        D.require(manifest['files'][OWNER_COMPLETE_TOOL] == manifest['sources'][OWNER_COMPLETE_TOOL],
                  'owner-complete-tool-source-unbound')
        validate_owner_complete_site(bundle, D.CLOCK.load_private(bundle / OWNER_COMPLETE_MAP),
                                     'F1' if scope == WAKE_RESTORATION_OWNER_SCOPE else 'F4')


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
    D.require(result.get('scope') == STABLE_HELPER_LOSS_SCOPE
              and all(result.get(key) is True for key in ('faultObservationVerified',
                      'faultSoftwareRestorationVerified', 'faultPhysicalEndpointVerified'))
              and type(result.get('nativeDisableObserved')) is int and result['nativeDisableObserved'] == 1
              and 'stopReason' not in result, 'helper-closeout-result-unverified')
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
    scopes.add_argument('--initial-owner-complete', dest='scope', action='store_const', const=INITIAL_OWNER_COMPLETE_SCOPE,
                        help='冻结首次内屏停用提交在途的一次候选 owner 失效，零睡眠')
    scopes.add_argument('--wake-restoration-owner-loss', dest='scope', action='store_const', const=WAKE_RESTORATION_OWNER_SCOPE,
                        help='冻结正常睡眠及重应用后，在退出恢复中的一次候选 owner 失效')
    prep.add_argument('--site-map', help='F1 或 F4 当前签名映像与系统 Complete 的已核验停点表')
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
    owner_stop = commands.add_parser('verify-owner-stop', help='离线核对 F1／F4 当次停点、调用者及恢复责任')
    owner_stop.add_argument('--bundle', required=True)
    owner_stop.add_argument('--site-map', required=True)
    owner_stop.add_argument('--evidence', required=True)
    args = parser.parse_args(argv)
    gate = None
    try:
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
            site = D.CLOCK.load_private(args.site_map)
            evidence = D.CLOCK.load_private(args.evidence)
            app_path = 'Extilume.app/Contents/MacOS/Extilume'
            manifest = D.CLOCK.load_private(bundle / 'manifest.json')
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
        validate_field(bundle, manifest, field)
        D.require(D.digest(args.field) == field_digest and field['manifestSHA256'] == manifest_digest
                  == D.digest(bundle / 'manifest.json'), 'input-changed-during-validation')
        boot = subprocess.check_output(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'], text=True).strip()
        D.require(str(uuid.UUID(boot)) == str(uuid.UUID(field['bootSession'])), 'boot-changed')
        app = bundle / 'Extilume.app/Contents/MacOS/Extilume'
        binaries = {role: dict(executable=str(app), sha256=manifest['files']['Extilume.app/Contents/MacOS/Extilume'])
                    for role in G.ROLES}
        scope = manifest['scope']
        debugger = load_owner_complete_debugger(bundle) if scope in OWNER_COMPLETE_SCOPES else None
        gate = G.RecoveryBatchGate(manifest['budgetDirectory'], manifest['candidate'], field_digest, binaries,
                                  lambda: D.CLOCK.native_bounds(D.CLOCK.native_sample())[1],
                                  normal_wake_readiness=field['normalWakeReadiness'], exit_only=scope in EXIT_SCOPES,
                                  confirmed_c_exit=scope == CONFIRMED_C_EXIT_SCOPE,
                                  stable_helper_loss=scope == STABLE_HELPER_LOSS_SCOPE,
                                  physical_unplug=scope == PHYSICAL_UNPLUG_SCOPE,
                                  initial_owner_loss=scope == INITIAL_OWNER_LOSS_SCOPE,
                                  initial_owner_complete=scope == INITIAL_OWNER_COMPLETE_SCOPE,
                                  wake_restoration_owner_loss=scope == WAKE_RESTORATION_OWNER_SCOPE)
        backend = BatchMac(bundle, field, gate)
        backend.initial_owner_debugger = debugger
        result = execute(backend, gate, unattended=scope == UNATTENDED_EXIT_SCOPE, scope=scope)
        D.save_new(bundle / 'result.json', result)
        result_digest = D.digest(bundle / 'result.json')
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if not result['pipeEOF']:
            handoff = '已停止本轮；保留采集管道等待用户安全交接。'
            if scope == PHYSICAL_UNPLUG_SCOPE and result.get('faultHandoffRequired'):
                handoff += '若 HDMI 仍断开，请接回原端口。'
            print(handoff, file=sys.stderr, flush=True)
            exit_pending = scope == STABLE_HELPER_LOSS_SCOPE and result.get('faultObservationVerified') is True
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
        return 0 if result['passed'] else 1
    except Exception:
        print('候选未就绪或本轮已停止；检查私有回执和已消费额度。', file=sys.stderr)
        return 1
    finally:
        if gate is not None:
            close_gate_evidence(gate)


if __name__ == '__main__':
    raise SystemExit(main())
