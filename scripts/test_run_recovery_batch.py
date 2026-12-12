import copy
from contextlib import nullcontext
import importlib.util
import io
import json
import os
import pty
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

spec = importlib.util.spec_from_file_location('runner', Path(__file__).with_name('run-recovery-batch.py'))
R = importlib.util.module_from_spec(spec)
spec.loader.exec_module(R)
G = R.G
FIX = G.D.load_tool('test_calibrate_recovery_clock')
SNAP = G.D.load_tool('test_diagnose_recovery_baseline')


def wake_reply(*times):
    states = [('wakeRecovery', ['quit']),
              ('manualConfiguration', ['apply-externalOnly', 'quit', 'confirm-configuration', 'retry']),
              ('applying', ['quit']), ('applied', ['apply-externalOnly', 'quit', 'restore-for-configuration'])]
    history = [dict(continuousNs=at, sessionState={status: {}}, actions=actions, appliedCheckmark=status == 'applied',
               selectedMode='externalOnly', stateMode='externalOnly', requiresExplicitActivation=False)
               for at, (status, actions) in zip(times, states)]
    return dict({k: v for k, v in history[-1].items() if k not in ('continuousNs', 'appliedCheckmark')},
                result='status', wakeStates=history)


class InitialOwnerFaultCollectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.directory = root / 'native'
        self.directory.mkdir(mode=0o700)
        self.record_path = root / 'state/internal-session/recovery-record.json'
        self.record_path.parent.mkdir(parents=True, mode=0o700)
        snapshot = SNAP.snapshot()
        displays = G.D.signature(snapshot)
        inner, external = displays['builtIn'], displays['physical']
        hardware = dict(bootSession=FIX.SESSION, registryEntryID=1)
        original = dict(version=3, session=FIX.SESSION, generation=1, phase='applying', layoutPending=True,
            sourceUnresolved=False, baseline=dict(main=inner['identity'], origins=[inner['identity'], dict(x=0, y=0),
                external['identity'], dict(x=external['x'], y=external['y'])]),
            applied=dict(main=external['identity'], origins=[inner['identity'], dict(x=-external['x'], y=-external['y']),
                external['identity'], dict(x=0, y=0)]),
            internalDisplay=dict(identity=inner['identity'], baseline=True, applied=False, pending=True,
                                 hardwareIdentity=hardware))
        self.restored = dict(original, phase='restored', layoutPending=False, independentGuardVerified=True,
                             internalDisplay=dict(original['internalDisplay'], pending=False))
        G.D.save_new(self.record_path, original)
        self.time = G.D.NS
        roles = {role: dict(pid=pid, startSeconds=1, startMicroseconds=1)
                 for role, pid in zip(G.ROLES, (41, 42, 43))}
        self.ready = dict(**copy.deepcopy(roles), applying=original, readyAtNanoseconds=self.time)
        self.ready_path = self.directory / 'initial-owner-fault-ready.json'
        G.D.save_new(self.ready_path, self.ready)
        self.gate = SimpleNamespace(initial_owner_loss=True, verifying=True, next_action=1, confirmed_requests=0,
            native_disable_count=0, dispatched_controls={'start'}, native_budget_directory=self.directory,
            requested_at=self.time, last_time=self.time, deadline=180*G.D.NS, roles=roles, native_events=[],
            stream=SimpleNamespace(eof=False), application_process=SimpleNamespace(poll=lambda: self.quit_code),
            check_roles=lambda _roles: None, tick=lambda: None, verify_restoration=self.verify_restoration,
            control_application=lambda action: dict(initialOwnerFaultQuitReady=True, selectedMode='externalOnly',
                stateMode='externalOnly', requiresExplicitActivation=False, sessionState={'recoveryIncomplete': {}},
                actions=['retry-recovery']))
        self.backend = R.BatchMac.__new__(R.BatchMac)
        self.backend.bundle = root
        self.backend.gate = self.gate
        self.backend.field = dict(expectedC=snapshot, internalHardwareIdentity=hardware, scope=R.INITIAL_OWNER_LOSS_SCOPE)
        self.backend.registered_roles = {'owner', 'helper'}
        self.backend.report = {}
        self.backend.journal = []
        self.backend.initial_owner_quit_worker = None
        self.backend.tick = self.tick
        self.backend.wait = self.tick
        self.backend.now = lambda: (self.time, self.time)
        self.backend.read_C = lambda phase: ([snapshot, snapshot], dict())
        self.backend.require_initial_owner_visual_waiting = lambda: None
        self.backend.confirm_initial_owner_visual = self.confirm_visual
        self.backend.check_records = lambda: None
        self.backend.check_processes = lambda daily: None
        self.backend.handoff_app_control = self.quit
        self.injected = False
        self.quit_code = None
        self.observations = []
        self.visual_answer = 'confirmed'
        self.quit_actions = []
        self.terminal_verified = False
        self.quit_prefix = 'f3'

    def tick(self, force=False):
        self.time += 20
        self.gate.last_time = self.time
        path = self.directory / 'initial-owner-fault-authorized.json'
        if self.injected or not path.exists():
            return
        request = G.D.CLOCK.load_private(path)
        self.assertEqual(request['preparationSHA256'], G.D.digest(self.ready_path))
        self.injected = True
        self.record_path.write_text(json.dumps(self.restored))
        G.D.save_new(self.directory / 'initial-owner-fault.json', dict(authorization=request,
            consumedAtNanoseconds=self.time,
            deadlineNanoseconds=min(self.gate.deadline, request['requestedAtNanoseconds'] + 10 * G.D.NS)))
        self.gate.native_events.extend(dict(stage=stage, role=role, continuousNs=self.time) for stage, role in (
            ('initialOwnerFaultExitObserved', 'controller'), ('restorationStarted', 'helper'),
            ('restorationVerified', 'helper')))

    def confirm_visual(self, deadline):
        self.assertTrue(self.injected)
        self.assertLess(self.time, deadline)
        self.observations.append('after-initial-owner-fault')
        if self.visual_answer is not None:
            return dict(event=self.visual_answer, continuousNs=self.time)

    def quit(self, action):
        self.assertEqual(action, R.WAKE_OWNER_EXIT_ACTION if self.quit_prefix in ('f1', 'f2') else R.INITIAL_OWNER_EXIT_ACTION)
        self.quit_actions.append(action)
        request = G.D.CLOCK.load_private(self.directory / (self.quit_prefix + '-quit-request.json'))
        self.assertEqual(request['recordSHA256'], G.D.digest(self.record_path))
        G.D.save_new(self.directory / (self.quit_prefix + '-quit-consumed.json'), request)
        G.D.save_new(self.directory / 'restoration.json', dict(record=self.restored))
        self.record_path.unlink()
        self.quit_code = 0
        self.gate.stream.eof = True

    def verify_restoration(self, _C, _hardware, snapshots, _internal, requested_at, ended_at):
        self.assertEqual(len(snapshots), 2)
        self.assertLess(requested_at, ended_at)
        self.terminal_verified = True

    def run_fault(self):
        def sample():
            self.tick()
            return self.time, self.time + 1, self.time, self.time + 1
        with patch.object(G, 'process_has_exited', side_effect=lambda _role: self.injected), \
             patch.object(G.D.CLOCK, 'native_bounds', side_effect=lambda bounds: bounds), \
             patch.object(G.D.CLOCK, 'native_sample', side_effect=sample):
            return self.backend.initial_owner_fault()

    def test_fault_observation_and_only_one_read_only_exit_share_one_candidate(self):
        self.assertTrue(self.run_fault())
        self.assertTrue(self.backend.report['faultPhysicalEndpointVerified'])
        self.assertTrue(self.backend.report['f3ExitVerified'])
        self.assertEqual(self.observations, ['after-initial-owner-fault'])
        self.assertEqual(self.quit_actions, [R.INITIAL_OWNER_EXIT_ACTION])
        self.assertTrue(self.terminal_verified)

    def test_an_unsafe_intermediate_status_cannot_be_hidden_by_later_readiness(self):
        ready = self.gate.control_application('status')
        unsafe = dict(ready, initialOwnerFaultQuitReady=False, actions=['apply-externalOnly'])
        with patch.object(self.gate, 'control_application', side_effect=[unsafe, ready]) as status:
            with self.assertRaisesRegex(RuntimeError, 'initial-owner-application-not-blocked'):
                self.run_fault()
        status.assert_called_once_with('status')
        self.assertEqual(self.quit_actions, [])
        self.assertTrue(self.record_path.exists())

    def test_exit_can_precede_pipe_delivery_of_current_helper_verification(self):
        self.gate.native_events = [
            dict(role='helper', stage='restorationVerified', continuousNs=6),
            dict(role='controller', stage='wakeOwnerCompleteFaultExitObserved', continuousNs=9)]
        def deliver():
            self.gate.native_events.append(dict(role='helper', stage='restorationVerified', continuousNs=11))
        self.backend.wait = deliver
        with patch.object(G, 'process_has_exited', return_value=True):
            self.backend.wait_for_helper_recovery('wakeOwnerCompleteFaultExitObserved', 8, self.time + 100)
        self.assertEqual(len(self.gate.native_events), 3)

    def test_stale_preparation_does_not_dispatch_the_fault(self):
        self.ready['owner']['startSeconds'] += 2
        self.ready_path.write_text(json.dumps(self.ready))
        with self.assertRaisesRegex(RuntimeError, 'initial-owner-preparation-unbound'):
            self.run_fault()
        self.assertFalse(self.injected)
        self.assertEqual(self.quit_actions, [])

    def test_closed_pending_window_never_publishes_fault_permission(self):
        def cancelled():
            raise RuntimeError('initial-owner-visual-ended-before-fault')

        self.backend.require_initial_owner_visual_waiting = cancelled
        with self.assertRaisesRegex(RuntimeError, 'initial-owner-visual-ended-before-fault'):
            self.run_fault()
        self.assertFalse((self.directory / 'initial-owner-fault-authorized.json').exists())
        self.assertNotIn('faultHandoffRequired', self.backend.report)

    def test_rescue_at_final_stop_prevents_termination_even_after_durable_proof(self):
        def rescue(force=False):
            self.tick()
            if (self.directory / 'f4-owner-termination.json').exists():
                raise RuntimeError('rescue')
        self.backend.tick = rescue
        with self.assertRaisesRegex(RuntimeError, 'rescue'):
            self.run_complete_fault()
        self.assertFalse(self.injected)
        self.assertNotIn('faultHandoffRequired', self.backend.report)

    def test_cancel_before_releasing_first_disable_keeps_it_unconsumed(self):
        def cancel():
            if (self.directory / '.initial-owner-complete-authorized.pending').exists():
                raise RuntimeError('cancel')
        self.backend.require_initial_owner_visual_waiting = cancel
        with self.assertRaisesRegex(RuntimeError, 'cancel'):
            self.run_complete_fault()
        self.assertFalse((self.directory / 'initial-owner-complete-authorized.json').exists())
        self.assertEqual(self.gate.native_disable_count, 0)

    def test_missing_independent_helper_proof_keeps_record_and_skips_quit(self):
        del self.restored['independentGuardVerified']
        with self.assertRaisesRegex(RuntimeError, 'initial-owner-restored-record-unbound'):
            self.run_fault()
        self.assertTrue(self.injected)
        self.assertEqual(self.quit_actions, [])
        self.assertTrue(self.record_path.exists())

    def test_cancel_or_timeout_preserves_software_proof_and_only_quits_read_only(self):
        self.visual_answer = None
        self.assertTrue(self.run_fault())
        self.assertTrue(self.backend.report['faultSoftwareRestorationVerified'])
        self.assertFalse(self.backend.report['faultPhysicalEndpointVerified'])
        self.assertTrue(self.backend.report['f3ExitVerified'])
        self.assertIsNone(G.D.CLOCK.load_private(self.backend.bundle / 'f3-clock.json')['confirmation'])
        self.assertIn('softwareReadbackUpperNs', self.backend.report)
        self.assertNotIn('confirmedReadbackUpperNs', self.backend.report)
        self.assertEqual(self.quit_actions, [R.INITIAL_OWNER_EXIT_ACTION])

    def test_bad_visual_reply_preserves_only_independently_verified_exit(self):
        with patch.object(self.backend, 'confirm_initial_owner_visual',
                          side_effect=RuntimeError('initial-owner-visual-order-invalid')):
            self.assertTrue(self.run_fault())
        self.assertEqual(self.backend.report['confirmationOutcome'], 'invalid-response')
        self.assertFalse(self.backend.report['faultPhysicalEndpointVerified'])
        self.assertTrue(self.terminal_verified)
        self.assertEqual(self.quit_actions, [R.INITIAL_OWNER_EXIT_ACTION])

    def test_on_time_click_does_not_cover_a_late_second_readback(self):
        read = self.backend.read_C
        def late_read(phase):
            if phase == 'f3-final':
                self.time += 10 * G.D.NS
            return read(phase)
        self.backend.read_C = late_read
        self.assertTrue(self.run_fault())
        self.assertGreaterEqual(self.backend.report['confirmedReadbackUpperNs'], 10 * G.D.NS)
        self.assertFalse(self.backend.report['faultPhysicalEndpointVerified'])
        self.assertTrue(self.terminal_verified)
        self.assertEqual(self.quit_actions, [R.INITIAL_OWNER_EXIT_ACTION])

    def test_rescue_during_visual_wait_does_not_continue_to_verified_quit(self):
        with patch.object(self.backend, 'confirm_initial_owner_visual', side_effect=RuntimeError('rescue')):
            with self.assertRaisesRegex(RuntimeError, 'rescue'):
                self.run_fault()
        self.assertEqual(self.quit_actions, [])
        self.assertTrue(self.record_path.exists())

    def run_complete_fault(self, *, wake=False, stale=False, change_stop=False, missing_exit=False, late_dispatch=False,
                           unsafe_actions=False):
        prefix = self.quit_prefix = 'f2' if wake else 'f4'
        name = 'wake-owner-complete' if wake else 'initial-owner-complete'
        confirmed = None
        if wake:
            record = self.ready['applying']
            confirmed = dict(record, phase='owned', layoutPending=False, preDisableLayout=record['applied'],
                applied=dict(record['applied'], origins=record['applied']['origins'][2:]),
                internalDisplay=dict(record['internalDisplay'], pending=False))
            record['generation'] = 2
            self.restored['generation'] = 2
            self.record_path.write_text(json.dumps(record))
            self.ready.update(wakeAtNanoseconds=self.time - 3, configurationReadyAtNanoseconds=self.time)
            self.ready_path.write_text(json.dumps(self.ready))
            self.backend.field['scope'] = R.WAKE_OWNER_COMPLETE_SCOPE
            self.gate.wake_owner_complete = True
            self.gate.next_action, self.gate.confirmed_requests, self.gate.native_disable_count = 4, 3, 1
            self.gate.dispatched_controls = {'start', 'restore', 'confirm-user'}
            self.gate.request_event_start, self.gate.requested_at = 0, self.time - 5
            self.gate.wake, self.gate.power_event = self.time - 3 + int(stale), {}
            self.gate.native_events = [dict(role='controller', stage=stage, continuousNs=at)
                for at, stage in zip((self.time - 4, self.time - 3, self.time - 2, self.time),
                    ('sleepRequested', 'systemHasPoweredOn', 'wakeTopologyReady', 'pauseVerificationFinished'))]
            self.gate.verify_wake_preparation = lambda *args, **kw: G.RecoveryBatchGate.verify_wake_preparation(
                self.gate, *args, **kw)
            self.gate.native_events.append(dict(role='controller', stage='wakeReapplicationStarted', continuousNs=self.time))
            self.gate.sleep_stop, self.gate.return_to_primary, self.gate.journal = None, False, self.backend.journal
            self.gate.require_app_actions = lambda *args: G.RecoveryBatchGate.require_app_actions(self.gate, *args)
            self.gate.verify_wake_states = lambda reply: G.RecoveryBatchGate.verify_wake_states(self.gate, reply)
            preparing = wake_reply(self.time - 4, self.time, self.time)
            if unsafe_actions:
                preparing['wakeStates'][0]['actions'].append('apply-externalOnly')
            replies = iter([wake_reply(self.time - 4), wake_reply(self.time - 4, self.time), preparing])
            self.gate.control_application = lambda _: next(replies) if not self.injected else dict(wakeRestorationOwnerFaultQuitReady=True,
                sessionState={'recoveryIncomplete': {}}, actions=['retry-recovery'], selectedMode='externalOnly',
                stateMode='externalOnly', requiresExplicitActivation=False)
        self.ready_path.rename(self.directory / (name + '-ready.json'))
        self.gate.initial_owner_loss = False
        self.gate.initial_owner_complete = not wake
        self.gate.native_disable_pending = False
        self.gate.complete_fault_at = None
        self.gate.binaries = {'owner': {'sha256': 'a' * 64}}
        for role, parent in zip(G.ROLES, (40, 41, 42)):
            self.gate.roles[role].update(uid=os.getuid(), executable='/fixture/Extilume', parentPID=parent)

        def seal(exclusive):
            self.assertTrue(exclusive)
            G.D.save_new(self.directory / 'stopped', '')

        self.gate.stop_native_budget = seal
        self.gate._latch_stop = lambda: (self.directory / 'stopped').touch(exist_ok=True)
        site = dict(appSHA256='a' * 64, arm64ImageUUID='app', nativeImageUUID='native',
                    nativeBodyOffset=0x19C9A8, nativeEntryOffset=0x166BBC, callerOffsets=dict(F4=0x5C0CC),
                    f4DispatchInstruction=0xD63F0120, nativeInstruction=0x6DB923E9)
        G.D.save_new(self.backend.bundle / R.OWNER_COMPLETE_MAP, site)
        self.backend.owner_complete_site = site
        body = dict(processUniqueID=1, stopID=3, threadID=42, breakpointID=2, locationID=1,
                    hardwareBreakpoint=True, instruction=site['nativeInstruction'], bodyImageUUID='native',
                    bodyOffset=site['nativeBodyOffset'], callerImageUUID='app', callerOffset=site['callerOffsets']['F4'],
                    unwoundCallerOffset=site['callerOffsets']['F4'])
        dispatch = dict(processUniqueID=1, stopID=2, threadID=42, breakpointID=1, locationID=1,
                        hardwareBreakpoint=True, instruction=site['f4DispatchInstruction'], imageUUID='app',
                        offset=site['callerOffsets']['F4'] - 4, destinationImageUUID='native',
                        destinationOffset=site['nativeEntryOffset'])
        def advance(_deadline):
            if self.gate.native_disable_pending:
                return
            release = G.D.CLOCK.load_private(self.directory / (name + '-authorized.json'))
            self.tick()
            G.D.save_new(self.directory / (name + '-released.json'),
                dict(authorization=release, consumedAtNanoseconds=self.time, deadlineNanoseconds=11 * G.D.NS))
            G.D.save_new(self.directory / ('wake-consumed.json' if wake else 'initial-consumed.json'), self.time)
            self.gate.native_disable_count += 1
            self.gate.native_events.append(dict(stage='disableStarted', role='controller', continuousNs=self.time))
            self.gate.native_disable_pending = True

        visits = 0
        def inspect():
            nonlocal visits
            visits += 1
            return dict(body, stopID=body['stopID'] + int(change_stop and visits == 2))

        def terminate(checked, authorize):
            self.assertEqual(checked, body)
            self.assertFalse(self.injected)
            self.assertTrue((self.directory / 'stopped').is_file())
            fault = G.D.CLOCK.load_private(self.directory / f'{prefix}-owner-termination.json')
            self.assertEqual(fault['stopSHA256'], G.D.digest(self.directory / f'{prefix}-stop-evidence.json'))
            if late_dispatch:
                self.time = 11 * G.D.NS
            authorize()
            self.assertEqual(fault['requestedAtNanoseconds'], self.gate.complete_fault_at)
            self.injected = True
            self.record_path.write_text(json.dumps(self.restored))
            if not missing_exit:
                G.D.save_new(self.directory / f'{prefix}-owner-exit.json',
                    dict(authorization=fault, exitObservedAtNanoseconds=self.time))
            self.gate.native_events.extend(dict(stage=stage, role=role, continuousNs=self.time) for stage, role in (
                ('wakeOwnerCompleteFaultExitObserved' if wake else 'initialOwnerCompleteFaultExitObserved', 'controller'), ('restorationStarted', 'helper'),
                ('restorationVerified', 'helper')))

        debugserver = Path('/fixture/debugserver')

        def observe_trace(image):
            self.assertEqual(image, debugserver)
            return nullcontext()

        self.gate.observe_traced_owner = observe_trace
        self.backend.initial_owner_debugger = SimpleNamespace(debugserver=debugserver, observe_owner=Mock(return_value=nullcontext(
            SimpleNamespace(continue_to_stop=advance, enter_call=lambda: dispatch, inspect_body=inspect,
                            terminate=terminate))))

        def sample():
            self.tick()
            return self.time, self.time + 1, self.time, self.time + 1
        with patch.object(G, 'process_has_exited', side_effect=lambda _role: self.injected), \
             patch.object(G.D.CLOCK, 'native_bounds', side_effect=lambda bounds: bounds), \
             patch.object(G.D.CLOCK, 'native_sample', side_effect=sample):
            return self.backend.owner_complete_fault(confirmed)

    def run_wake_restoration_fault(self, *, stage='enableCompleteStarted', expire=False):
        self.quit_prefix = 'f1'
        self.backend.field['scope'] = R.WAKE_RESTORATION_OWNER_SCOPE
        self.backend.observed_C = self.backend.field['expectedC']
        self.gate.wake_restoration_owner_loss = True
        self.gate.dispatched_controls = {'start', 'restore', 'confirm-user', 'stop'}
        self.gate.request_event_start = 0
        ready = dict(
            wakeRestorationOwnerFaultQuitReady=True, sessionState={'quitFailed': {}}, actions=['retry-recovery'],
            selectedMode='externalOnly', stateMode='externalOnly', requiresExplicitActivation=False)
        statuses = iter((dict(ready, wakeRestorationOwnerFaultQuitReady=False,
                              sessionState={'restoringAndQuitting': {}}, actions=[]), ready))
        self.gate.control_application = lambda _action: next(statuses)
        for role, parent in zip(G.ROLES, (40, 41, 42)):
            self.gate.roles[role].update(uid=os.getuid(), executable='/fixture/Extilume', parentPID=parent)
        self.gate.binaries = {'owner': {'sha256': 'a' * 64}}
        original = copy.deepcopy(self.ready['applying'])
        original.update(phase='owned', generation=2)
        original['applied']['origins'] = original['applied']['origins'][2:]
        self.record_path.write_text(json.dumps(dict(original, phase='restoring')))
        self.restored.update(generation=2, applied=original['applied'])
        self.gate.native_events.extend(dict(stage=name, role='controller', continuousNs=self.time)
                                       for name in ('restorationStarted', stage))
        self.gate.stop_native_budget = lambda exclusive: G.D.save_new(self.directory / 'stopped', '')
        site = dict(appSHA256='a' * 64, arm64ImageUUID='app', nativeImageUUID='native',
                    nativeBodyOffset=0x19C9A8, nativeEntryOffset=0x166BBC, callerOffsets={'F1': 0x5E0DC},
                    f1DispatchInstruction=0xD63F0100, nativeInstruction=0x6DB923E9)
        body = dict(processUniqueID=1, stopID=3, threadID=42, breakpointID=2, locationID=1,
                    hardwareBreakpoint=True, instruction=site['nativeInstruction'], bodyImageUUID='native',
                    bodyOffset=site['nativeBodyOffset'], callerImageUUID='app', callerOffset=site['callerOffsets']['F1'],
                    unwoundCallerOffset=site['callerOffsets']['F1'])
        dispatch = dict(processUniqueID=1, stopID=2, threadID=42, breakpointID=1, locationID=1,
                        hardwareBreakpoint=True, instruction=site['f1DispatchInstruction'], imageUUID='app',
                        offset=site['callerOffsets']['F1'] - 4, destinationImageUUID='native',
                        destinationOffset=site['nativeEntryOffset'])

        def terminate(checked, authorize):
            self.assertEqual(checked, body)
            request = G.D.CLOCK.load_private(self.directory / 'f1-owner-termination.json')
            self.assertEqual(request['stopSHA256'], G.D.digest(self.directory / 'f1-stop-evidence.json'))
            self.assertEqual(request['stopRequestedAtNanoseconds'], self.gate.requested_at)
            if expire:
                self.time = request['deadlineNanoseconds']
            authorize()
            self.injected = True
            self.record_path.write_text(json.dumps(self.restored))
            G.D.save_new(self.directory / 'f1-owner-exit.json',
                dict(authorization=request, exitObservedAtNanoseconds=self.time))
            self.gate.native_events.extend(dict(stage=name, role=role, continuousNs=self.time) for name, role in (
                ('wakeRestorationOwnerFaultExitObserved', 'controller'), ('restorationStarted', 'helper'),
                ('restorationVerified', 'helper')))

        observer = SimpleNamespace(continue_to_stop=lambda _deadline: None, enter_call=lambda: dispatch,
                                   inspect_body=lambda: body, terminate=terminate)
        attachment = SimpleNamespace(close=lambda: None)

        def sample():
            self.tick()
            return self.time, self.time + 1, self.time, self.time + 1

        with patch.object(G, 'process_has_exited', side_effect=lambda _role: self.injected), \
             patch.object(G.D.CLOCK, 'native_bounds', side_effect=lambda bounds: bounds), \
             patch.object(G.D.CLOCK, 'native_sample', side_effect=sample):
            return self.backend.wake_restoration_fault(original, site, self.record_path, observer, attachment, sample())

    def test_wake_restoration_fault_binds_real_stop_evidence_and_read_only_exit(self):
        self.assertTrue(self.run_wake_restoration_fault())
        self.assertTrue(self.backend.report['faultPhysicalEndpointVerified'])
        self.assertTrue(self.backend.report['f1ExitVerified'])
        self.assertEqual(self.quit_actions, [R.WAKE_OWNER_EXIT_ACTION])
        self.assertTrue(self.terminal_verified)

    def test_completed_restore_cannot_consume_wake_restoration_fault(self):
        with self.assertRaisesRegex(RuntimeError, 'wake-restoration-stop-unbound'):
            self.run_wake_restoration_fault(stage='enableCompleteFinished')
        self.assertFalse(self.injected)
        self.assertFalse((self.directory / 'f1-owner-termination.json').exists())

    def test_wake_restoration_fault_expiry_prevents_dispatch(self):
        with self.assertRaisesRegex(RuntimeError, 'wake-restoration-fault-expired'):
            self.run_wake_restoration_fault(expire=True)
        self.assertFalse(self.injected)
        self.assertEqual(self.quit_actions, [])

    def test_wake_complete_uses_second_disable_and_only_one_verified_quit(self):
        self.assertTrue(self.run_complete_fault(wake=True))
        self.assertTrue(self.backend.report['f2ExitVerified'])
        self.assertLessEqual(self.backend.report['softwareReadbackUpperNs'], self.backend.report['confirmedReadbackUpperNs'])
        self.assertTrue(self.backend.report['faultPhysicalEndpointVerified'])
        self.assertEqual(self.quit_actions, [R.WAKE_OWNER_EXIT_ACTION])
        evidence = G.D.CLOCK.load_private(self.directory / 'f2-stop-evidence.json')
        site = G.D.CLOCK.load_private(self.backend.bundle / R.OWNER_COMPLETE_MAP)
        self.assertEqual(G.owner_native_stop(evidence, site)['branch'], 'F2')
        for key, value in (('generation', 2), ('session', str(uuid.uuid4())), ('layoutPending', True)):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                G.owner_native_stop(dict(evidence, recordBeforeSleep=dict(evidence['recordBeforeSleep'], **{key: value})), site)
        with self.assertRaises(RuntimeError):
            G.owner_native_stop(dict(evidence, branch='F4'), site)

    def test_wake_complete_stale_wake_stops_before_release(self):
        with self.assertRaisesRegex(RuntimeError, 'wake-owner-preparation-unbound'):
            self.run_complete_fault(wake=True, stale=True)
        self.assertFalse((self.directory / 'wake-owner-complete-authorized.json').exists())
        self.assertFalse(self.injected)

    def test_wake_complete_unsafe_wait_stops_before_second_disable(self):
        with self.assertRaisesRegex(RuntimeError, 'application-actions-unbound'):
            self.run_complete_fault(wake=True, unsafe_actions=True)
        self.assertFalse((self.directory / 'wake-owner-complete-authorized.json').exists())
        self.assertFalse(self.injected)

    def test_wake_complete_changed_stop_cannot_terminate_owner(self):
        with self.assertRaisesRegex(RuntimeError, 'owner-stop-position-unbound'):
            self.run_complete_fault(wake=True, change_stop=True)
        self.assertFalse((self.directory / 'f2-owner-termination.json').exists())
        self.assertFalse(self.injected)

    def test_wake_complete_without_exit_receipt_does_not_clear(self):
        with self.assertRaises(FileNotFoundError):
            self.run_complete_fault(wake=True, missing_exit=True)
        self.assertTrue(self.record_path.exists())
        self.assertFalse(self.quit_actions)

    def test_complete_fault_and_quit_bind_both_stops_single_permit_and_app_exit(self):
        self.assertTrue(self.run_complete_fault())
        self.assertTrue(self.backend.report['f4ExitVerified'])
        self.assertTrue(self.backend.report['faultPhysicalEndpointVerified'])
        self.assertEqual(self.quit_actions, [R.INITIAL_OWNER_EXIT_ACTION])

    def test_complete_fault_changed_stop_leaves_no_termination_permit(self):
        with self.assertRaisesRegex(RuntimeError, 'owner-stop-position-unbound'):
            self.run_complete_fault(change_stop=True)
        self.assertFalse(self.injected)
        self.assertFalse((self.directory / 'f4-owner-termination.json').exists())
        self.assertTrue((self.directory / 'stopped').is_file())

    def test_complete_fault_missing_app_exit_receipt_preserves_record(self):
        with self.assertRaises(FileNotFoundError):
            self.run_complete_fault(missing_exit=True)
        self.assertTrue(self.injected)
        self.assertTrue(self.record_path.exists())
        self.assertEqual(self.quit_actions, [])

    def test_complete_fault_rechecks_deadline_after_durable_grant(self):
        with self.assertRaisesRegex(RuntimeError, 'owner-complete-fault-expired'):
            self.run_complete_fault(late_dispatch=True)
        self.assertFalse(self.injected)
        self.assertTrue((self.directory / 'f4-owner-termination.json').exists())
        self.assertNotIn('faultHandoffRequired', self.backend.report)

    def test_expired_preparation_does_not_even_suspend_owner(self):
        def late_read(_phase):
            self.time += 10 * G.D.NS
            return [self.backend.field['expectedC']] * 2, {}
        self.backend.read_C = late_read
        with self.assertRaisesRegex(RuntimeError, 'owner-complete-preparation-expired'):
            self.run_complete_fault(wake=True)
        self.backend.initial_owner_debugger.observe_owner.assert_not_called()
        self.assertFalse(self.injected)
        self.assertFalse((self.directory / 'wake-owner-complete-authorized.json').exists())

    def test_missing_or_stale_first_restriction_is_not_app_evidence(self):
        first = dict(sessionState={'recoveryIncomplete': {}}, actions=['retry-recovery'],
                     appliedCheckmark=False, selectedMode='externalOnly', stateMode='externalOnly',
                     requiresExplicitActivation=False, continuousNs=self.time)
        for state in (None, dict(first, continuousNs=self.time - 1), dict(first, continuousNs=self.time + 1),
                      dict(first, actions=['quit']), dict(first, appliedCheckmark=True)):
            self.backend.record_fault_permissions(dict(firstBlockedState=state), self.time)
            self.assertFalse(self.backend.report['firstFaultPermissionsVerified'])
        self.assertEqual(self.backend.journal, [])


class InitialOwnerVisualProtocolTests(unittest.TestCase):
    def setUp(self):
        reader, writer = os.pipe()
        self.events = os.fdopen(reader, 'rb')
        self.sender = os.fdopen(writer, 'wb')
        self.addCleanup(self.events.close)
        self.addCleanup(self.sender.close)
        self.backend = R.BatchMac.__new__(R.BatchMac)
        self.backend.initial_owner_visual_process = SimpleNamespace(stdout=self.events, poll=lambda: None)
        self.backend.initial_owner_visual_buffer = b''
        self.backend.report = {}
        self.backend.tick = lambda: None
        self.backend.now = lambda: (20, 20)
        self.backend.journal = []

    def emit(self, **event):
        self.sender.write((json.dumps(dict(clock='mach_continuous_time/ns', **event)) + '\n').encode())
        self.sender.flush()

    def test_pending_window_closure_prevents_dispatch(self):
        self.backend.require_initial_owner_visual_waiting()
        self.emit(event='cancelled', continuousNs=15)
        with self.assertRaisesRegex(RuntimeError, 'initial-owner-visual-ended-before-fault'):
            self.backend.require_initial_owner_visual_waiting()

    def test_confirmation_before_readback_release_is_rejected(self):
        self.backend.initial_owner_visual_process.stdin = io.BytesIO()
        self.emit(event='confirmed', continuousNs=19)
        with self.assertRaisesRegex(RuntimeError, 'initial-owner-visual-outside-window'):
            self.backend.confirm_initial_owner_visual(30)

    def test_only_matching_fresh_confirmation_is_accepted(self):
        reader, writer = os.pipe()
        self.backend.initial_owner_visual_process.stdin = os.fdopen(writer, 'wb')
        self.backend.now = lambda: (20 + len(self.backend.journal), 20 + len(self.backend.journal))
        self.emit(event='presented', continuousNs=20)
        self.emit(event='confirmed', continuousNs=21)
        with os.fdopen(reader, 'rb') as command:
            self.assertEqual(self.backend.confirm_initial_owner_visual(30)['continuousNs'], 21)
            self.assertEqual(command.read(), b'readback-ready 30\n')
        self.assertEqual(self.backend.report, dict(confirmationPresentedAtNs=20, confirmationOutcome='confirmed'))
        self.assertEqual(self.backend.journal[-1]['event'], 'initial-owner-confirmation-window-presented')

    def test_bad_json_boolean_and_future_timestamps_are_not_presentation_evidence(self):
        self.sender.write(b'invalid\n')
        self.emit(event='presented', continuousNs=True)
        self.emit(event='presented', continuousNs=21)
        for _ in range(3):
            with self.assertRaisesRegex(RuntimeError, 'initial-owner-visual-event-invalid'):
                self.backend.read_initial_owner_visual(30)

    def test_confirmation_without_window_presentation_is_rejected(self):
        self.backend.initial_owner_visual_process.stdin = io.BytesIO()
        self.backend.report['confirmationPresentedAtNs'] = 19
        self.emit(event='confirmed', continuousNs=20)
        with self.assertRaisesRegex(RuntimeError, 'initial-owner-visual-order-invalid'):
            self.backend.confirm_initial_owner_visual(30)

    def test_click_must_be_later_than_presentation(self):
        self.backend.initial_owner_visual_process.stdin = io.BytesIO()
        self.emit(event='presented', continuousNs=20)
        self.emit(event='confirmed', continuousNs=20)
        with self.assertRaisesRegex(RuntimeError, 'initial-owner-visual-order-invalid'):
            self.backend.confirm_initial_owner_visual(30)

    def test_repeated_presentation_cannot_unlock_a_second_window(self):
        self.backend.initial_owner_visual_process.stdin = io.BytesIO()
        for _ in range(2):
            self.emit(event='presented', continuousNs=20)
        with self.assertRaisesRegex(RuntimeError, 'initial-owner-visual-order-invalid'):
            self.backend.confirm_initial_owner_visual(30)

    def test_unseen_window_and_unanswered_prompt_are_distinct_and_neither_passes(self):
        for presented in (False, True):
            self.backend.initial_owner_visual_process.stdin = io.BytesIO()
            self.backend.initial_owner_visual_process.poll = lambda: 1
            events = ([dict(event='presented', continuousNs=20)] if presented else []) + [None]
            with patch.object(self.backend, 'read_initial_owner_visual', side_effect=events) as read:
                self.assertIsNone(self.backend.confirm_initial_owner_visual(30))
                self.assertEqual([args[0] for args, kw in read.call_args_list], [30] * len(events))
            self.assertEqual(self.backend.report['confirmationOutcome'],
                             'no-answer' if presented else 'presentation-unverified')

    def test_early_cancel_does_not_need_a_visible_window_or_create_a_confirmation(self):
        self.backend.initial_owner_visual_process.stdin = io.BytesIO()
        self.emit(event='cancelled', continuousNs=20)
        self.assertEqual(self.backend.confirm_initial_owner_visual(30)['event'], 'cancelled')
        self.assertEqual(self.backend.report, dict(confirmationOutcome='cancelled'))

    def test_deadline_does_not_accept_a_buffered_confirmation(self):
        self.emit(event='confirmed', continuousNs=20)
        self.backend.tick = lambda: self.fail('an expired helper deadline must not be polled')
        self.assertIsNone(self.backend.read_initial_owner_visual(20))

    def test_helper_deadline_during_poll_retains_presentation_without_a_click(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = self.backend
            backend.bundle = Path(directory)
            backend.initial_owner_visual_process.stdin = io.BytesIO()
            self.emit(event='presented', continuousNs=20)
            def tick():
                if 'confirmationPresentedAtNs' in backend.report:
                    raise RuntimeError('helper-loss-deadline')
            backend.tick = tick
            with self.assertRaisesRegex(RuntimeError, 'helper-loss-deadline'):
                backend.confirm_fault_restoration('helper-loss', [10, 11, 10, 11], 30)
            self.assertEqual(backend.report['confirmationOutcome'], 'no-answer')
            self.assertFalse(backend.report['faultPhysicalEndpointVerified'])
            self.assertIsNone(G.D.CLOCK.load_private(backend.bundle / 'helper-loss-clock.json')['confirmation'])


class PhysicalUnplugCollectionTests(unittest.TestCase):
    def test_f5_can_also_capture_prior_information_in_the_same_observer_epoch(self):
        base = dict(role='controller', clock='mach_continuous_time/ns')
        marker = dict(base, stage='firstConnectionInvalidation', continuousNs=125, invalidationSource='io-negative')
        info = dict(base, type='connection-observation', observerStartedAtNanoseconds=45, continuousNs=80,
                    event='interest', candidateOrdinal=1, registryScope='other',
                    candidate=dict(role='registeredExternal', service='DCPAVServiceProxy'),
                    disposition='informational', invalidated=False, messageClassification='protectionChanged',
                    messageType=0xe0115006, messageArgument='one')
        negative = dict(info, continuousNs=126, disposition='revoked', invalidated=True, event='terminated')
        cause = dict(base, type='connection-invalidation', source='io-negative', observedAtNanoseconds=126,
                     recoveryStartedAtNanoseconds=125, connection=negative)
        endpoint = dict(faultEarliestNs=100, restorationVerifiedByNs=190)
        def qualifies(value, loss=cause, first=marker):
            return G.unplug_information_before_negative([value, loss], [first], 20, endpoint)
        self.assertTrue(qualifies(info))
        for key, value in [('observerStartedAtNanoseconds', 44), ('role', 'helper'), ('candidateOrdinal', 2),
                           ('messageArgument', 'other'), ('continuousNs', 101), ('messageType', 0xe0115001),
                           ('disposition', 'unchanged'), ('invalidated', True)]:
            with self.subTest(key=key):
                self.assertFalse(qualifies(dict(info, **{key: value})))
        self.assertFalse(qualifies(info, dict(cause, recoveryStartedAtNanoseconds=98), dict(marker, continuousNs=98)))
        self.assertFalse(qualifies(info, dict(cause, connection=dict(negative, invalidated=False))))
        display = dict(base, type='display-connection-observation', continuousNs=126, observerStartedAtNanoseconds=45,
                       flags=16, scope='other', invalidationReason='cg-remove')
        loss = dict(cause, source='cg-remove', display=display)
        del loss['connection']
        self.assertTrue(qualifies(info, loss, dict(marker, invalidationSource='cg-remove')))
        self.assertFalse(qualifies(info, loss, marker))

    def setUp(self):
        fixture = G.D.load_tool('test_recovery_batch_gate').PhysicalUnplugEndpointTests()
        fixture.setUp()
        self.evidence = fixture.evidence
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backend = R.BatchMac.__new__(R.BatchMac)
        self.backend.bundle = Path(self.temp.name).resolve()
        self.backend.safety_deadline = 180 * G.D.NS
        self.backend.unplug_observation_start = 101 * G.D.NS + 1
        self.backend.now = lambda: (120 * G.D.NS, 120 * G.D.NS)
        self.backend.tick = lambda: None
        self.backend.reap = lambda process: self.assertEqual(process.wait(timeout=2), 0)
        self.backend.report = {}
        self.backend.gate = SimpleNamespace(native_events=[dict(
            stage='firstConnectionInvalidation', role='controller', continuousNs=103 * G.D.NS)])
        self.blocked = dict(sessionState={'recoveryIncomplete': {}}, actions=['retry-recovery'],
                            selectedMode='externalOnly', stateMode='externalOnly', requiresExplicitActivation=False)
        self.backend.fault_status = lambda: self.blocked
        self.backend.read_C = lambda phase: self.assertEqual(phase, 'f5-reconnected')
        self.backend.unplug_readback = lambda *_args, **_kwargs: self.readbacks.pop(0)
        self.readbacks = self.evidence['observations'][1:]

    def run_window(self, process):
        expected_C = self.evidence['expectedC']
        hardware = self.evidence['internalHardwareIdentity']
        expected_inner = G.D.signature(expected_C)['builtIn']
        self.backend.collect_unplug_readbacks(process, io.StringIO(), expected_C, hardware,
            expected_C['displays'][0], expected_inner, self.evidence['observations'][0])

    def test_readbacks_release_only_the_matching_next_window_action(self):
        child = """
import json, sys
markers = json.loads(sys.argv[1])
def emit(event):
    print(json.dumps(event), flush=True)
emit(dict(type='manual-connection-session', event='started', clock='mach_continuous_time/ns'))
emit(markers[0])
assert input() == 'confirm-unplug'
emit(markers[1])
assert input() == 'arm-reconnect'
emit(markers[2])
emit(markers[3])
emit(dict(type='manual-connection-session', event='completed'))
"""
        with subprocess.Popen([sys.executable, '-c', child, json.dumps(self.evidence['markers'])],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            try:
                self.run_window(process)
            finally:
                if process.poll() is None:
                    process.terminate()
        self.assertTrue(self.backend.report['f5Endpoint']['endpointVerified'])
        self.assertTrue(self.backend.report['f5NativeFaultCorrelated'])
        self.assertTrue(self.backend.report['f5ReconnectedCVerified'])

    def test_failed_inner_proof_does_not_unlock_confirmation_or_reconnect(self):
        self.readbacks[0]['internal']['state']['_0']['isActive'] = False
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, 'rb') as source, os.fdopen(write_fd, 'wb') as output:
            output.write((json.dumps(dict(type='manual-connection-session', event='started',
                clock='mach_continuous_time/ns')) + '\n' + json.dumps(self.evidence['markers'][0]) + '\n').encode())
            output.flush()
            acknowledgements = io.BytesIO()
            with self.assertRaisesRegex(RuntimeError, 'unplug-internal-proof-unverified'):
                self.run_window(SimpleNamespace(stdout=source, stdin=acknowledgements))
            self.assertEqual(acknowledgements.getvalue(), b'')
        self.assertNotIn('f5Endpoint', self.backend.report)

    def test_f5_runner_leaves_post_arm_handoff_to_operator(self):
        for abort in (False, True):
            requests = []
            def collect():
                self.backend.report['faultHandoffRequired'] = True
                if abort:
                    raise RuntimeError('unplug-observation-deadline')
            backend = SimpleNamespace(bundle=self.backend.bundle, field=dict(bootSession=FIX.SESSION),
                tick=lambda **_: None, read_C=lambda _: None, visual=lambda _: None, wait=lambda: None,
                collect_physical_unplug=collect, close=lambda: True, report=self.backend.report,
                safety_handoff=lambda: self.fail('no automatic recovery or quit after unplug window opens'))
            gate = SimpleNamespace(exit_only=True, stable_helper_loss=False, stream=None,
                launch_application=lambda *_: None, wait_for_standby=lambda **_: None,
                request=lambda action, *_: requests.append(action),
                next_action=1, confirmed_requests=1, native_disable_count=1, close=lambda: None)
            with self.subTest(abort=abort):
                result = R.execute(backend, gate, scope=R.PHYSICAL_UNPLUG_SCOPE)
                self.assertEqual(requests, ['start'])
                self.assertTrue(result['safetyHandoff']['userHandoffRequired'])
                self.assertFalse(result['passed'])
                self.assertEqual(result.get('stopReason'), 'unplug-observation-deadline' if abort else None)

    def test_quit_only_consumes_a_current_original_record_and_verifies_receipt(self):
        expected_C = self.evidence['expectedC']
        hardware = self.evidence['internalHardwareIdentity']
        native = self.backend.bundle / 'native'
        native.mkdir(mode=0o700)
        record_path = self.backend.bundle / 'recovery-record.json'
        inner, outer = (d['identityUUID'] for d in expected_C['displays'])
        baseline = dict(main=inner, origins=[inner, dict(x=0, y=0), outer, dict(x=1728, y=0)])
        original = dict(session=str(uuid.uuid4()), generation=1, baseline=baseline, phase='owned',
                        layoutPending=True, sourceUnresolved=False,
                        internalDisplay=dict(hardwareIdentity=hardware, pending=True))
        restored = dict(original, baseline=dict(main=inner, origins=baseline['origins'][2:] + baseline['origins'][:2]),
                        phase='restored', layoutPending=False, independentGuardVerified=True,
                        internalDisplay=dict(original['internalDisplay'], pending=False))
        G.D.save_new(record_path, restored)
        self.backend.report.update(f5Endpoint=dict(endpointVerified=True), f5NativeFaultCorrelated=True,
                                   f5DetachedApplicationBlocked=True, f5ReconnectedCVerified=True)
        self.backend.unplug_quit_requested_at = None
        self.backend.check_processes = lambda _: None
        self.backend.check_records = lambda: None
        ready = []
        self.backend.wait = lambda: ready.append(True)
        self.backend.fault_status = lambda: dict(self.blocked, physicalUnplugQuitReady=bool(ready))
        self.backend.initial_owner_quit_worker = None
        self.backend.journal = SimpleNamespace(append=lambda _: None)
        self.backend.read_C = lambda _: ([expected_C, expected_C], dict(proof=True))
        stream = SimpleNamespace(eof=False)
        verified = []
        self.backend.gate = SimpleNamespace(stopped=True, physical_unplug=True, dispatched_controls={'start'},
            native_budget_directory=native, roles={role: dict(pid=pid, startSeconds=1, startMicroseconds=0)
                                                    for role, pid in (('app', 10), ('owner', 11), ('helper', 12))},
            application_process=SimpleNamespace(poll=lambda: 0 if stream.eof else None), stream=stream,
            verify_restoration=lambda *args: verified.append(args))
        actions = []
        def control(action):
            actions.append(action)
            request = G.D.CLOCK.load_private(native / 'f5-quit-request.json')
            self.assertEqual(request['recordSHA256'], G.D.digest(record_path))
            self.assertEqual(request['deadlineNanoseconds'] - request['requestedAtNanoseconds'], 10 * G.D.NS)
            G.D.save_new(native / 'f5-quit-consumed.json', request)
            G.D.save_new(native / 'restoration.json', dict(record=dict(restored, baseline=baseline)))
            record_path.unlink()
            stream.eof = True
        self.backend.handoff_app_control = control
        with patch.object(G, 'process_has_exited', side_effect=lambda binding: binding['pid'] != 10):
            with patch.object(self.backend, 'fault_status', return_value=dict(
                    self.blocked, physicalUnplugQuitReady=True, actions=['apply-externalOnly'])):
                with self.assertRaisesRegex(RuntimeError, 'unplug-reconnected-application-not-blocked'):
                    self.backend.finish_physical_unplug(record_path, original, expected_C, hardware)
            self.assertFalse((native / 'f5-quit-request.json').exists())
            with self.assertRaisesRegex(RuntimeError, 'unplug-restored-record-unbound'):
                self.backend.finish_physical_unplug(record_path, dict(original, generation=2), expected_C, hardware)
            self.assertEqual(actions, [])
            self.backend.finish_physical_unplug(record_path, original, expected_C, hardware)
            with self.assertRaisesRegex(RuntimeError, 'unplug-exit-not-ready'):
                self.backend.finish_physical_unplug(record_path, original, expected_C, hardware)
        self.assertEqual(actions, [R.UNPLUG_EXIT_ACTION])
        self.assertEqual(ready, [True])
        self.assertEqual(len(verified), 1)
        self.assertTrue(self.backend.report['f5ExitVerified'])


class HelperExitHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bundle = Path(self.temp.name).resolve()
        (self.bundle / 'state/internal-session').mkdir(parents=True)
        self.record = self.bundle / 'state/internal-session/recovery-record.json'
        self.roles = {role: dict(pid=pid, uid=os.getuid(), parentPID=pid - 1, startSeconds=1,
                                 startMicroseconds=0, executable='/tmp/fixture')
                      for role, pid in (('app', 10), ('owner', 11), ('helper', 12))}
        self.actions = []
        self.checks = []
        self.exited = False
        self.exit_code = 0
        self.exit_events = []
        self.record_after_quit = False
        self.stream = SimpleNamespace(eof=False, error=None, connection_error=False,
                                      take=lambda: (self.exit_events if self.exited else [], self.exited, self.stream.error))
        self.process = SimpleNamespace(poll=lambda: self.exit_code if self.exited else None)
        self.gate = SimpleNamespace(roles=self.roles, stream=self.stream, native_events=[],
                                    application_process=self.process, deadline=1_000_000)
        self.backend = R.BatchMac.__new__(R.BatchMac)
        self.backend.bundle = self.bundle
        self.backend.gate = self.gate
        self.backend.now = lambda: (100, 100)
        self.backend.safety_deadline = None
        self.backend.helper_loss_started = 1
        self.backend.children = {}
        self.backend.journal = SimpleNamespace(append=lambda value: None)
        self.backend.field = dict(records=[])
        self.backend.read_C = lambda phase: self.checks.append(('C', phase))
        self.backend.check_records = lambda: self.checks.append(('records', None))
        self.backend.check_processes = lambda value: self.checks.append(('processes', value))
        self.backend.wait = lambda: setattr(self.stream, 'eof', self.exited)
        self.initial_status = 'recoveryIncomplete'
        self.backend.handoff_app_control = self.control
        self.report = {}

    def control(self, action):
        self.actions.append(action)
        if action == 'status':
            state = self.initial_status
            actions = ['retry-recovery'] if state == 'recoveryIncomplete' else ['retry', 'quit']
            return dict(result='status', sessionState={state: {}}, actions=actions,
                        selectedMode='externalOnly', stateMode='externalOnly', requiresExplicitActivation=False)
        if action == R.HELPER_EXIT_ACTION:
            self.exited = True
            self.stream.eof = True
            if self.record_after_quit:
                self.record.write_text('{}')
        return dict(result='accepted')

    def run_exit(self):
        with patch.object(G, 'process_has_exited', side_effect=lambda binding:
                          binding['pid'] != 10 or self.exited), \
             patch.object(R, 'close_gate_evidence', return_value=True):
            return self.backend.finish_helper_exit(1_000, self.report)

    def test_completed_handoff_only_quits_once_and_checks_c(self):
        self.run_exit()
        self.assertTrue(self.report['completed'])
        self.assertTrue(R.recovery_is_blocked(self.report['applicationBeforeQuit'], 'recoveryIncomplete'))
        self.assertEqual(self.actions, ['status', R.HELPER_EXIT_ACTION])
        self.assertGreaterEqual(sum(item[0] == 'C' for item in self.checks), 2)
        self.assertIn(('records', None), self.checks)
        self.assertIn(('processes', None), self.checks)
        self.assertIsNone(self.backend.helper_loss_started)
        self.assertEqual(self.backend.safety_deadline, 1_000)

    def test_handoff_control_targets_exact_app_without_display_write_permission(self):
        self.backend.safety_deadline = 1_000_000_000
        self.backend.helper_loss_started = None
        self.gate.check_roles = lambda roles: self.assertEqual(roles, ('app',))
        reply = dict(result='accepted', selectedMode='externalOnly', stateMode='externalOnly')
        with patch.object(R.subprocess, 'run', return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps(reply).encode())) as run:
            self.assertEqual(R.BatchMac.handoff_app_control(self.backend, R.HELPER_EXIT_ACTION), reply)
        self.assertEqual(run.call_args.args[0],
                         ['/tmp/fixture', '--control', R.HELPER_EXIT_ACTION, '--target-process', '10:1:0'])

    def test_record_must_be_absent_before_quit(self):
        self.record.write_text('{}')
        with self.assertRaises(Exception):
            self.run_exit()
        self.assertEqual(self.actions, [])
        self.assertFalse(self.report.get('completed', False))

    def test_quit_failure_cannot_report_completion(self):
        self.exit_code = 1
        with self.assertRaises(Exception):
            self.run_exit()
        self.assertFalse(self.report.get('completed', False))

    def test_unexpected_app_status_never_dispatches_quit(self):
        self.initial_status = 'applying'
        with self.assertRaisesRegex(RuntimeError, 'helper-exit-unexpected-initial-status'):
            self.run_exit()
        self.assertEqual(self.actions, ['status'])
        self.assertFalse(self.report.get('completed', False))

    def test_wrong_mode_or_standby_cannot_authorize_quit_even_with_retry_only(self):
        blocked = self.control('status')
        for changed in (dict(stateMode='externalPrimary'), dict(selectedMode='externalPrimary'),
                        dict(requiresExplicitActivation=True), dict(requiresExplicitActivation=None)):
            with self.subTest(changed=changed), patch.object(
                    self.backend, 'handoff_app_control', return_value=dict(blocked, **changed)) as control:
                with self.assertRaisesRegex(RuntimeError, 'helper-exit-unexpected-initial-status'):
                    self.run_exit()
                control.assert_called_once_with('status')
                self.assertFalse(self.report.get('normalQuitRequested', False))

    def test_pipe_error_or_event_before_quit_blocks_dispatch(self):
        for events, error in (([], 'lifecycle-reader-failed'), ([dict(stage='disableStarted')], None)):
            with self.subTest(events=events, error=error), patch.object(
                    self.stream, 'take', side_effect=[([], False, None), (events, False, error)]):
                self.actions.clear()
                with self.assertRaisesRegex(RuntimeError, 'helper-exit-pipe-unverified'):
                    self.run_exit()
                self.assertEqual(self.actions, ['status'])

    def test_post_quit_native_events_cannot_report_completion(self):
        self.exit_events = [dict(type='internal-lifecycle', stage='disableStarted')]
        with self.assertRaises(Exception):
            self.run_exit()
        self.assertFalse(self.report.get('completed', False))

    def test_record_must_remain_absent_after_quit(self):
        self.record_after_quit = True
        with self.assertRaisesRegex(RuntimeError, 'helper-exit-record-present'):
            self.run_exit()
        self.assertFalse(self.report.get('completed', False))


class HelperCloseoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bundle = Path(self.temp.name).resolve()
        self.bundle.chmod(0o700)
        for name in ('scripts', 'bin', 'budget', 'state', 'state/internal-session', 'Extilume.app/Contents/MacOS'):
            (self.bundle / name).mkdir(parents=True, mode=0o700)
        self.candidate = str(uuid.uuid4())
        native = self.bundle / 'budget' / (self.candidate + '.native')
        native.mkdir(mode=0o700)
        files = {}
        for name in ['bin/extilume-probe', 'Extilume.app/Contents/MacOS/Extilume', *('scripts/' + tool for tool in R.TOOLS)]:
            path = self.bundle / name
            path.write_bytes(b'fixture')
            path.chmod(0o700 if name.startswith('bin/') else 0o600)
            files[name] = G.D.digest(path)
        G.D.save_new(self.bundle / 'manifest.json', dict(version=1, scope=R.STABLE_HELPER_LOSS_SCOPE,
            candidate=self.candidate, budgetDirectory=str(self.bundle / 'budget'), files=files))
        G.D.save_new(self.bundle / 'result.json', dict(scope=R.STABLE_HELPER_LOSS_SCOPE, faultObservationVerified=True,
            faultSoftwareRestorationVerified=True, faultPhysicalEndpointVerified=True, nativeDisableObserved=1,
            confirmationOutcome='confirmed', observerCleanupComplete=True, passed=False))
        G.D.save_new(native / 'helper-fault-owner-restoration.json', dict(proof=True))
        self.app = dict(pid=51, startSeconds=100, startMicroseconds=2)
        self.native = native
        G.D.save_new(native / 'app-process.json', self.app)
        self.record = self.bundle / 'state/internal-session/recovery-record.json'
        G.D.save_new(self.record, dict(phase='restored'))
        G.D.save_new(self.bundle / 'helper-loss-final-2.json', dict(displays=[]))
        self.script = patch.object(R, '__file__', str(self.bundle / 'scripts/run-recovery-batch.py'))
        self.script.start()
        self.addCleanup(self.script.stop)

    def test_authorized_closeout_calls_only_frozen_probe_and_verifies_receipt(self):
        template = R.describe_helper_closeout(self.bundle)
        self.assertFalse(template['approved'])
        self.assertIsNone(template['authorizedAtNanoseconds'])
        authorization = dict(template, approved=True, authorizedAtNanoseconds=100)
        G.D.save_new(self.bundle / 'helper-loss-closeout.authorized.json', authorization)
        def native(args, **kwargs):
            self.assertEqual(args, [str(self.bundle / 'bin/extilume-probe'), '--closeout-stable-helper-loss',
                                    '--allow-record-write', str(self.bundle / 'helper-loss-closeout.authorized.json')])
            self.assertEqual(kwargs['timeout'], 30)
            backup = self.bundle / 'helper-loss-closeout-record.backup.json'
            os.link(self.record, backup, follow_symlinks=False)
            self.record.unlink()
            G.D.save_new(self.bundle / 'helper-loss-closeout-complete.json', dict(candidate=self.candidate.upper(),
                recordSHA256=template['recordSHA256'], recordAbsent=True, completedAtNanoseconds=101))
        with patch.object(R.D.CLOCK, 'native_sample', return_value=None), \
             patch.object(R.D.CLOCK, 'native_bounds', return_value=(200, 200)), \
             patch.object(R.subprocess, 'run', side_effect=native) as run:
            self.assertTrue(R.closeout_helper_record(self.bundle)['completed'])
        self.assertEqual(run.call_count, 1)

    def test_closeout_rejects_no_answer_even_with_verified_flags(self):
        path = self.bundle / 'result.json'
        result = G.D.CLOCK.load_private(path)
        path.unlink()
        G.D.save_new(path, dict(result, confirmationOutcome='no-answer'))
        with self.assertRaisesRegex(RuntimeError, 'helper-closeout-result-unverified'):
            R.describe_helper_closeout(self.bundle)
        self.assertTrue(self.record.exists())

    def test_closeout_rejects_unapproved_or_changed_binding_before_probe(self):
        template = R.describe_helper_closeout(self.bundle)
        G.D.save_new(self.bundle / 'helper-loss-closeout.authorized.json', template)
        with patch.object(R.D.CLOCK, 'native_sample', return_value=None), \
             patch.object(R.D.CLOCK, 'native_bounds', return_value=(200, 200)), \
             patch.object(R.subprocess, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'helper-closeout-authorization-invalid'):
                R.closeout_helper_record(self.bundle)
            path = self.bundle / 'helper-loss-closeout.authorized.json'
            path.write_text(json.dumps(dict(template, approved=True, authorizedAtNanoseconds=100)))
            self.record.write_text(json.dumps(dict(phase='restored', generation=2)))
            with self.assertRaisesRegex(RuntimeError, 'helper-closeout-authorization-invalid'):
                R.closeout_helper_record(self.bundle)
        run.assert_not_called()
        self.assertTrue(self.record.exists())

    def test_app_exit_requires_new_authorization_and_consumes_only_once(self):
        original = R.describe_helper_closeout(self.bundle)
        G.D.save_new(self.bundle / 'helper-loss-closeout.authorized.json',
                     dict(original, approved=True, authorizedAtNanoseconds=100))
        os.link(self.record, self.bundle / 'helper-loss-closeout-record.backup.json', follow_symlinks=False)
        self.record.unlink()
        G.D.save_new(self.bundle / 'helper-loss-closeout-complete.json', dict(
            candidate=self.candidate, recordSHA256=original['recordSHA256'], recordAbsent=True, completedAtNanoseconds=101))
        with R.D.CLOCK.private_file(self.native / 'stopped', create=True):
            pass
        gate = SimpleNamespace(stable_helper_loss=True, closed=True, stopped=True, roles={'app': self.app},
                               native_budget_directory=self.native)
        calls = []
        def finish(deadline, report):
            calls.append(deadline)
            report['completed'] = True
        backend = SimpleNamespace(bundle=self.bundle, gate=gate, journal=None, now=lambda: (200, 200),
                                  finish_helper_exit=finish)
        path = self.bundle / 'helper-loss-exit.authorized.json'
        with patch.object(R.D.CLOCK, 'native_sample', return_value=None), \
             patch.object(R.D.CLOCK, 'native_bounds', return_value=(200, 200)):
            template = R.describe_helper_exit(self.bundle)
            self.assertFalse(template['approved'])
            G.D.save_new(path, template)
            with self.assertRaisesRegex(RuntimeError, 'helper-closeout-authorization-invalid'):
                R.run_authorized_helper_exit(backend, original['manifestSHA256'], original['resultSHA256'])
            self.assertEqual(calls, [])
            path.write_text(json.dumps(dict(template, approved=True, authorizedAtNanoseconds=199)))
            with self.assertRaisesRegex(RuntimeError, 'helper-exit-original-batch-unbound'):
                R.run_authorized_helper_exit(backend, original['manifestSHA256'], 'other-result')
            self.assertTrue(R.run_authorized_helper_exit(backend, original['manifestSHA256'], original['resultSHA256'])['completed'])
            with self.assertRaises(FileExistsError):
                R.run_authorized_helper_exit(backend, original['manifestSHA256'], original['resultSHA256'])
        self.assertEqual(calls, [199 + 30 * R.D.NS])


def adjusted_snapshot():
    snapshot = SNAP.snapshot()
    snapshot['displays'][1]['originY'] = 120
    return snapshot


class CleanupEvidenceTests(unittest.TestCase):
    def test_diagnostic_close_failure_preserves_original_native_fault(self):
        def fault(): raise RuntimeError('native-fault')
        def close(): raise RuntimeError('connection-evidence-incomplete')
        backend = SimpleNamespace(tick=lambda **_: fault(), safety_handoff=lambda: {}, close=lambda: True)
        gate = SimpleNamespace(exit_only=False, next_action=0, confirmed_requests=0, native_disable_count=0, stream=None, close=close)
        result = R.execute(backend, gate)
        self.assertEqual(result['stopReason'], 'native-fault')
        self.assertFalse(result['connectionEvidenceComplete'])
        self.assertFalse(result['passed'])
        self.assertTrue(result['pipeEOF'])

    def test_other_close_errors_are_not_suppressed(self):
        def close(): raise RuntimeError('other-failure')
        with self.assertRaisesRegex(RuntimeError, 'other-failure'):
            R.close_gate_evidence(SimpleNamespace(close=close))


class TerminalEntryTests(unittest.TestCase):
    def test_run_without_terminal_rejects_before_field_read_or_quota(self):
        with patch.object(R.sys, 'stdin', io.StringIO()), \
             patch.object(R.sys, 'stderr', io.StringIO()), \
             patch.object(R.D, 'private_directory', side_effect=RuntimeError('test-stop')) as directory, \
             patch.object(G, 'RecoveryBatchGate') as gate:
            self.assertEqual(R.main(['run', '--bundle', '/not-used', '--field', '/not-used']), 1)
            directory.assert_not_called()
            gate.assert_not_called()

    def test_run_with_terminal_reaches_field_validation(self):
        master, slave = pty.openpty()
        try:
            with os.fdopen(slave) as terminal, \
                 patch.object(R.sys, 'stdin', terminal), \
                 patch.object(R.sys, 'stderr', io.StringIO()), \
                 patch.object(R.D, 'private_directory', side_effect=RuntimeError('test-stop')) as directory:
                self.assertEqual(R.main(['run', '--bundle', '/not-used', '--field', '/not-used']), 1)
                directory.assert_called_once()
        finally:
            os.close(master)

    def test_prepare_still_supports_noninteractive_builds(self):
        with patch.object(R.sys, 'stdin', io.StringIO()), \
             patch.object(R.sys, 'stdout', io.StringIO()), \
             patch.object(R, 'prepare', return_value={'prepared': True}) as prepare:
            self.assertEqual(R.main(['prepare', '--directory', '/not-used']), 0)
            prepare.assert_called_once_with('/not-used')

    def test_prepare_exit_only_selects_separate_candidate_without_running(self):
        with patch.object(R.sys, 'stdin', io.StringIO()), \
             patch.object(R.sys, 'stdout', io.StringIO()), \
             patch.object(R, 'prepare', return_value={'prepared': True}) as prepare:
            self.assertEqual(R.main(['prepare', '--directory', '/not-used', '--exit-only']), 0)
            prepare.assert_called_once_with('/not-used', exit_only=True)

    def test_unattended_prepare_requires_exit_only(self):
        with patch.object(R.sys, 'stdout', io.StringIO()), patch.object(R.sys, 'stderr', io.StringIO()), \
             patch.object(R, 'prepare', return_value={'prepared': True}) as prepare:
            self.assertEqual(R.main(['prepare', '--directory', '/not-used', '--unattended']), 1)
            prepare.assert_not_called()
            self.assertEqual(R.main(['prepare', '--directory', '/not-used', '--exit-only', '--unattended']), 0)
            prepare.assert_called_once_with('/not-used', exit_only=True, unattended=True)
        with self.assertRaisesRegex(RuntimeError, 'unattended-requires-exit-only'):
            R.prepare('/not-used', unattended=True)
        with self.assertRaisesRegex(RuntimeError, 'unattended-requires-exit-only'):
            R.execute(None, SimpleNamespace(exit_only=False), unattended=True)


class BatchEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o700)
        self.exe = self.root / 'fixture'
        self.exe.write_bytes(b'fixture')
        self.time = 0
        self.processes = {pid: dict(pid=pid, uid=os.getuid(), parentPID=pid-1, startSeconds=10,
                                   startMicroseconds=1, executable=str(self.exe)) for pid in (10, 11, 12)}
        binaries = {role: dict(executable=str(self.exe), sha256=G.D.digest(self.exe)) for role in G.ROLES}
        self.gate = G.RecoveryBatchGate(self.root, str(uuid.uuid4()), 'a'*64, binaries,
                                       lambda: self.time, lambda pid: self.processes[pid])
        for role, pid in zip(G.ROLES, self.processes):
            self.gate.bind(role, self.processes[pid])
        reader, self.writer = os.pipe()
        self.pipe = G.LifecyclePipe(reader)
        os.close(reader)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        if self.writer is not None:
            os.close(self.writer)
        self.pipe.thread.join(timeout=1)
        self.pipe.close()
        self.gate.close()

    def emit(self, stages, *, invalidation_source=None, role='controller', contexts=None):
        events = []
        for at, stage in stages:
            event = dict(type='internal-lifecycle', role=role, clock='mach_continuous_time/ns',
                         continuousNs=at, stage=stage, succeeded=True)
            if stage.startswith('disable'):
                event['operation'] = 'disable'
            if contexts and stage in contexts:
                event['sleepContext'] = contexts[stage]
            if stage == 'firstConnectionInvalidation' and invalidation_source is not None:
                event['invalidationSource'] = invalidation_source
            events.append(event)
        os.write(self.writer, b''.join((json.dumps(event)+'\n').encode() for event in events))
        deadline = time.monotonic()+1
        while time.monotonic() < deadline:
            with self.pipe.lock:
                if len(self.pipe.pending) >= len(events):
                    return
            time.sleep(.001)
        self.fail('fixture pipe not drained')

    def sleep_round(self, mutate=lambda before, after, evidence, stages: None, completed_at=1600):
        for action in G.ACTIONS[:3]:
            self.gate.request(action, lambda: True, lambda: True)
        self.gate.stream = self.pipe
        self.gate.native_disable_count = 1
        self.time = 175
        before, after, evidence = FIX.capture(100, 100), FIX.capture(1000, 200), FIX.evidence()
        stages = [(190, 'sleepRequested'), (1415, 'systemHasPoweredOn'), (1420, 'restorationStarted'),
                  (1421, 'restorationVerified'), (1430, 'disableStarted'), (1440, 'disableFinished')]
        mutate(before, after, evidence, stages)
        def send():
            self.time = completed_at
            self.emit(stages)
            self.gate.observe_power(evidence['intervals'][0]['powerEvent'], FIX.SESSION)
            return True
        reply = dict(result='status', sessionState={'applied': {}}, selectedMode='externalOnly',
                     stateMode='externalOnly', requiresExplicitActivation=False)
        self.gate.request('sleep', send, lambda: self.gate.verify_sleep(before, after, evidence, reply, 'a'*64))

    def test_reapplication_needs_real_permissions_at_each_native_stage(self):
        gate = self.gate
        gate.requested_at, gate.request_event_start, gate.last_time = 175, 0, 1600
        gate.native_events = [dict(role='controller', stage=stage, continuousNs=at) for at, stage in (
            (190, 'sleepRequested'), (1415, 'systemHasPoweredOn'), (1420, 'wakeTopologyReady'),
            (1421, 'pauseVerificationFinished'), (1429, 'wakeReapplicationStarted'),
            (1430, 'disableStarted'), (1440, 'disableFinished'))]
        self.assertTrue(gate.verify_wake_states(wake_reply(195, 1425, 1431, 1444)))
        for times in ((175, 1425, 1431, 1444), (1441, 1442, 1443, 1444), (195, 1425, 1441, 1444),
                      (195, 1425, 1431, 1438), (195, 1425, 1431), (195, True, 1431, 1444)):
            with self.subTest(times=times), self.assertRaisesRegex(RuntimeError, 'wake-application-history'):
                gate.verify_wake_states(wake_reply(*times))
        reply = wake_reply(195, 1425, 1431, 1444)
        reply['wakeStates'][2]['actions'].append('apply-externalOnly')
        with self.assertRaisesRegex(RuntimeError, 'application-actions-unbound'):
            gate.verify_wake_states(reply)

    def test_wake_owner_exit_only_completes_pending_second_disable_once(self):
        self.gate.close()
        gate = self.gate = G.RecoveryBatchGate(self.root, str(uuid.uuid4()), 'a'*64, self.gate.binaries,
            lambda: self.time, lambda pid: self.processes[pid], normal_wake_readiness=True, wake_owner_complete=True)
        for role, pid in zip(G.ROLES, self.processes):
            gate.bind(role, self.processes[pid])
        self.assertEqual(gate.actions, G.ACTIONS[:-1])
        for action in gate.actions[:3]:
            gate.request(action, lambda: True, lambda: True)
        gate.native_disable_count = 1
        gate.stream = self.pipe
        self.time = 175
        def send():
            self.time = 1600
            self.emit([(190, 'sleepRequested'), (1415, 'systemHasPoweredOn'), (1420, 'wakeTopologyReady'),
                       (1422, 'pauseVerificationFinished')])
            gate.observe_power(FIX.evidence()['intervals'][0]['powerEvent'], FIX.SESSION)
            return True
        def verify():
            gate.verify_sleep_interval(FIX.capture(100, 100), FIX.capture(1000, 200), FIX.evidence(), 'a'*64)
            preparation = dict(wakeAtNanoseconds=1415, configurationReadyAtNanoseconds=1421, readyAtNanoseconds=1500)
            gate.verify_wake_preparation(preparation)
            self.emit([(1550, 'disableStarted')])
            gate.tick()
            gate.verify_wake_preparation(preparation, consumed=1540)
            gate.complete_fault_at = 1560
            self.emit([(1570, 'wakeOwnerCompleteFaultExitObserved')])
            gate.tick()
            self.processes.clear()
            return True
        gate.request('sleep', send, verify)
        self.assertEqual(gate.confirmed_requests, 4)
        self.assertFalse(gate.native_disable_pending)
        self.emit([(1580, 'wakeOwnerCompleteFaultExitObserved')])
        with self.assertRaisesRegex(RuntimeError, 'unexpected-initial-owner-complete-exit'):
            gate.tick()
        self.assertTrue(gate.stopped)

    def test_initial_owner_gate_rejects_a_native_display_write(self):
        gate = G.RecoveryBatchGate(self.root, str(uuid.uuid4()), 'a'*64, self.gate.binaries, lambda: self.time,
                                   lambda pid: self.processes[pid], exit_only=True, initial_owner_loss=True)
        self.addCleanup(gate.close)
        gate.bind('app', self.processes[10])
        gate.stream = self.pipe

        def send():
            self.time = 10
            self.emit([(self.time, 'disableStarted')])
            return True

        with self.assertRaisesRegex(RuntimeError, 'initial-owner-unexpected-display-write'):
            gate.request('start', send, lambda: self.fail('display write reached fault verification'))
        self.assertTrue(gate.stopped)
        self.assertEqual(gate.confirmed_requests, 0)

    def test_sleep_requires_real_pause_and_native_reapplication_in_one_request(self):
        self.sleep_round()
        self.assertEqual(self.gate.confirmed_requests, 4)
        self.assertEqual(self.gate.native_disable_count, 2)
        self.assertEqual(self.gate.deadline, 1410 + 10*G.D.NS)

    def test_normal_readiness_verifies_delayed_reapplication_without_resetting_wake_or_quota(self):
        self.gate.normal_wake_readiness = True
        def delayed(before, after, evidence, stages):
            stages[2:] = [(11*G.D.NS, 'wakeTopologyReady'), (11*G.D.NS + 1, 'pauseVerificationFinished'),
                          (11*G.D.NS + 2, 'disableStarted'), (11*G.D.NS + 3, 'disableFinished')]
        self.sleep_round(delayed, completed_at=12*G.D.NS)
        self.assertEqual(self.gate.wake, 1415)
        self.assertEqual(self.gate.deadline, 180*G.D.NS)
        self.assertEqual((self.gate.confirmed_requests, self.gate.native_disable_count), (4, 2))

    def test_normal_readiness_rejects_old_restoration_events(self):
        self.gate.normal_wake_readiness = True
        with self.assertRaisesRegex(RuntimeError, 'wake-reapplication-endpoint-missing'):
            self.sleep_round()

    def test_normal_readiness_requires_pause_verification_after_topology(self):
        self.gate.normal_wake_readiness = True
        def missing_pause(before, after, evidence, stages):
            stages[2:4] = [(1420, 'wakeTopologyReady')]
        with self.assertRaisesRegex(RuntimeError, 'wake-reapplication-endpoint-missing'):
            self.sleep_round(missing_pause)

    def test_default_mode_rejects_delayed_reapplication(self):
        def delayed(before, after, evidence, stages):
            stages[-2:] = [(11*G.D.NS, 'disableStarted'), (11*G.D.NS + 1, 'disableFinished')]
        with self.assertRaisesRegex(RuntimeError, 'batch-deadline'):
            self.sleep_round(delayed, completed_at=12*G.D.NS)

    def test_power_notification_without_positive_sleep_cannot_confirm(self):
        def mutate(before, after, evidence, stages):
            after.update(FIX.capture(1000, 1000))
            evidence.update(FIX.evidence(1420))
        with self.assertRaisesRegex(RuntimeError, 'real-sleep-unproved'):
            self.sleep_round(mutate)
        self.assertTrue(self.gate.stopped)
        self.assertEqual(self.gate.confirmed_requests, 3)

    def test_native_wake_without_recovery_endpoint_cannot_confirm(self):
        with self.assertRaisesRegex(RuntimeError, 'wake-reapplication-endpoint-missing'):
            self.sleep_round(lambda before, after, evidence, stages: stages.pop(3))

    def test_stale_or_other_probe_clock_capture_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'sleep-capture-outside-batch'):
            self.sleep_round(lambda before, after, evidence, stages:
                             (before.update(probeSHA256='b'*64), after.update(probeSHA256='b'*64)))

    def test_duplicate_power_pair_stops_without_renewing_deadline(self):
        self.sleep_round()
        original = self.gate.deadline
        with self.assertRaisesRegex(RuntimeError, 'unexpected-power-event'):
            self.gate.observe_power(FIX.evidence()['intervals'][0]['powerEvent'], FIX.SESSION)
        self.assertEqual(self.gate.deadline, original)

    def exit_round(self, mutate=lambda receipt, snapshots, internal: None, exited=lambda binding: True, returncode=0):
        for action in G.ACTIONS[:4]:
            self.gate.request(action, lambda: True, lambda: True)
        self.gate.stream = self.pipe
        native = self.root / 'native'
        native.mkdir(mode=0o700)
        self.gate.native_budget_directory = native
        self.gate.application_process = SimpleNamespace(poll=lambda: returncode, stdout=io.BytesIO())
        snapshot = SNAP.snapshot()
        inner, external = snapshot['displays']
        hardware = dict(bootSession=FIX.SESSION, registryEntryID=1)
        layout = dict(main=inner['identityUUID'], origins=[inner['identityUUID'], dict(x=0, y=0),
                      external['identityUUID'], dict(x=1728, y=0)])
        expectation = dict(session=str(uuid.uuid4()), generation=3, baseline=layout,
                           internalIdentity=inner['identityUUID'], numericIDHint=inner['id'], hardware=hardware)
        record = dict(session=expectation['session'], generation=3, baseline=layout, phase='restored',
                      layoutPending=False, sourceUnresolved=False, independentGuardVerified=True,
                      internalDisplay=dict(identity=inner['identityUUID'], baseline=True, applied=False,
                                           pending=False, hardwareIdentity=hardware))
        receipt = dict(version=1, app={key: self.processes[10][key] for key in
                       ('pid', 'startSeconds', 'startMicroseconds')}, verifiedAtNanoseconds=100,
                       expectation=expectation, record=record)
        state = dict(id=inner['id'], identityUUID=inner['identityUUID'], reportedIdentityUUID=inner['identityUUID'],
                     isBuiltIn=True, isActive=True, isOnline=True, hardwareIdentity=hardware)
        snapshots, internal = [copy.deepcopy(snapshot), copy.deepcopy(snapshot)], dict(state={'_0': state})
        mutate(receipt, snapshots, internal)
        G.D.save_new(native / 'restoration.json', receipt)
        self.time = 100
        def send():
            os.close(self.writer)
            self.writer = None
            self.pipe.thread.join(timeout=1)
            self.time = 101
            return True
        self.gate.request('stop', send, lambda: self.gate.verify_exit(snapshot, hardware, snapshots, internal, exited))

    def test_exit_uses_bound_receipt_two_full_C_snapshots_hardware_and_all_roles(self):
        self.exit_round()
        self.assertEqual(self.gate.confirmed_requests, 5)
        self.gate.close()
        self.assertIsNone(self.pipe.fd)

    def test_exit_rejects_live_role_even_with_valid_restoration_receipt(self):
        with self.assertRaisesRegex(RuntimeError, 'controller-still-running'):
            self.exit_round(exited=lambda binding: binding['pid'] != 12)

    def test_exit_rejects_stale_process_receipt(self):
        with self.assertRaisesRegex(RuntimeError, 'unbound-restoration-receipt'):
            self.exit_round(lambda r, s, i: r['app'].update(startMicroseconds=2))

    def test_exit_rejects_old_receipt_timestamp(self):
        with self.assertRaisesRegex(RuntimeError, 'unbound-restoration-receipt'):
            self.exit_round(lambda r, s, i: r.update(verifiedAtNanoseconds=99))

    def test_exit_rejects_pending_record(self):
        with self.assertRaisesRegex(RuntimeError, 'unresolved-responsibility'):
            self.exit_round(lambda r, s, i: r['record'].update(layoutPending=True))

    def test_exit_requires_independent_guard_proof(self):
        with self.assertRaisesRegex(RuntimeError, 'unverified-restoration-receipt'):
            self.exit_round(lambda r, s, i: r['record'].update(independentGuardVerified=False))

    def test_exit_rejects_changed_mode(self):
        with self.assertRaisesRegex(RuntimeError, 'C-or-mode-mismatch'):
            self.exit_round(lambda r, s, i: s[1]['displays'][1]['mode'].update(refreshRate=60))

    def test_exit_requires_enabled_internal_display(self):
        with self.assertRaisesRegex(RuntimeError, 'internal-identity-unverified'):
            self.exit_round(lambda r, s, i: i['state']['_0'].update(isActive=False))

    def test_exit_rejects_nonzero_exit(self):
        with self.assertRaisesRegex(RuntimeError, 'application-exit-not-normal'):
            self.exit_round(returncode=1)

    def test_exit_rejects_signal_exit(self):
        with self.assertRaisesRegex(RuntimeError, 'application-exit-not-normal'):
            self.exit_round(returncode=-9)

    def topology_event(self):
        return dict(type='internal-lifecycle', role='controller', clock='mach_continuous_time/ns',
            continuousNs=0, stage='wakeTopologyWaiting', recoveryTopology=dict(onlineDisplayCount=1,
                activeDisplayCount=1, activeBuiltInCount=1, activePhysicalCount=0, activeOtherCount=0))

    def test_native_topology_counts_are_saved_without_other_payload_fields(self):
        event = dict(self.topology_event(), ignoredPrivateField='PRIVATE-CANARY')
        self.gate.stream = self.pipe
        with patch.object(self.pipe, 'take', return_value=([event], False, None)):
            self.gate.tick()
        saved = [json.loads(line) for line in self.gate.journal.path.read_text().splitlines()][-1]
        self.assertEqual(saved['recoveryTopology'], event['recoveryTopology'])
        self.assertNotIn('PRIVATE-CANARY', self.gate.journal.path.read_text())

    def test_extra_topology_fields_stop_before_persistence(self):
        event = self.topology_event()
        event['recoveryTopology']['serial'] = 'PRIVATE-CANARY'
        self.gate.stream = self.pipe
        with patch.object(self.pipe, 'take', return_value=([event], False, None)):
            with self.assertRaisesRegex(RuntimeError, 'invalid-topology-counts'):
                self.gate.tick()
        self.assertTrue(self.gate.stopped)
        self.assertNotIn('PRIVATE-CANARY', self.gate.journal.path.read_text())

    def test_boolean_topology_count_is_rejected(self):
        event = self.topology_event()
        event['recoveryTopology']['onlineDisplayCount'] = True
        self.gate.stream = self.pipe
        with patch.object(self.pipe, 'take', return_value=([event], False, None)):
            with self.assertRaisesRegex(RuntimeError, 'invalid-topology-counts'):
                self.gate.tick()

    def fixed_round(self, stop_fault=False, mutate_receipt=lambda receipt: None, keep_helper=False, exit_only=False,
                    unattended=False, new_c=False, confirmed_c_exit=False, mismatch=False,
                    first_cancel=False, second_timeout=False, changed_during_final=False, observed_c=False,
                    helper_loss=False, helper_loss_case=None, wake_complete=False, applied_owner=None, owner_case=None,
                    sleep_stop=None, stop_case=None, primary=False, primary_case=None):
        waiting = sleep_stop == 'wake-wait'
        paused = dict.fromkeys(G.SLEEP_FLAGS, False) | dict(cycle=0, paused=True)
        woke = dict(paused, cycle=1, wakeRecoveryRequired=True, resumeAfterWake=waiting, normalWakeReadiness=waiting)
        new_c = new_c or observed_c
        exit_only = exit_only or helper_loss or applied_owner is not None or primary
        self.pipe.close()
        if exit_only or new_c or wake_complete or sleep_stop:
            binaries = self.gate.binaries
            self.gate.close()
            self.gate = G.RecoveryBatchGate(self.root, str(uuid.uuid4()), 'a'*64, binaries,
                lambda: self.time, lambda pid: self.processes[pid], exit_only=exit_only,
                confirmed_c_exit=confirmed_c_exit, normal_wake_readiness=bool(new_c or wake_complete or sleep_stop) and not confirmed_c_exit,
                sleep_stop=sleep_stop, return_to_primary=primary,
                stable_helper_loss=helper_loss, wake_owner_complete=wake_complete, applied_owner_loss=applied_owner)
        self.gate.roles.clear()
        os.close(self.writer)
        self.writer = None
        snapshot = SNAP.snapshot()
        hardware = dict(bootSession=FIX.SESSION, registryEntryID=1)
        state = self.root / 'state'
        state.mkdir(mode=0o700)
        reader, self.writer = os.pipe()
        child = SimpleNamespace(pid=10, stdout=os.fdopen(reader, 'rb'), poll=lambda: None)
        backend = R.BatchMac.__new__(R.BatchMac)
        backend.bundle, backend.gate, backend.journal = self.root, self.gate, self.gate.journal
        backend.field = dict(bootSession=FIX.SESSION, expectedC=snapshot,
                             internalHardwareIdentity=hardware, records=[])
        if new_c:
            backend.field.update(expectedInitialC=snapshot, expectedC=adjusted_snapshot())
        if observed_c:
            backend.field.update(expectedC=None, scope=R.OBSERVED_C_SLEEP_SCOPE)
        if helper_loss:
            backend.field.update(scope=R.STABLE_HELPER_LOSS_SCOPE, maximumHelperFaults=1)
            backend.open_initial_owner_visual = lambda: calls.append('armed')
            def visual_waiting():
                calls.append('waiting')
                if helper_loss_case == 'probe-ended':
                    raise RuntimeError('initial-owner-visual-ended-before-fault')
            backend.require_initial_owner_visual_waiting = visual_waiting
            def confirm_helper(deadline):
                calls.append('confirm-helper')
                if helper_loss_case == 'replaced-owner-proof':
                    path = self.gate.native_budget_directory / 'helper-fault-owner-restoration.json'
                    data = G.D.CLOCK.load_private(path)
                    path.unlink()
                    G.D.save_new(path, data)
                if helper_loss_case == 'invalid-response':
                    raise RuntimeError('initial-owner-visual-event-invalid')
                if helper_loss_case == 'no-answer':
                    return None
                return dict(event='cancelled' if helper_loss_case == 'cancelled' else 'confirmed', continuousNs=self.time)
            backend.confirm_initial_owner_visual = confirm_helper
        if applied_owner:
            backend.initial_owner_quit_worker = None
            backend.field.update(scope=R.STABLE_OWNER_SCOPE if applied_owner == 'stable' else R.FIRST_SUCCESS_OWNER_SCOPE,
                                 maximumAppliedOwnerFaults=1)
            backend.open_initial_owner_visual = lambda: calls.append('armed')
            backend.require_initial_owner_visual_waiting = lambda: None
            backend.confirm_initial_owner_visual = lambda deadline: dict(
                event='cancelled' if owner_case == 'cancelled' else 'confirmed', continuousNs=self.time)
        backend.safety_deadline = backend.last_scan = backend.helper_loss_started = None
        backend.report = {}
        backend.registered_roles, backend.children = set(), {}
        backend.now = lambda: (self.time, self.time)
        backend.events = lambda: []
        backend.check_processes = lambda daily: None
        backend.close = lambda: True
        calls = []
        self.round_calls = calls
        def wait():
            if applied_owner and self.gate.complete_fault_at is not None and phase[0] == 'start':
                directory = self.gate.native_budget_directory
                self.assertEqual((directory / 'stopped').read_bytes(), b'')
                grant = G.D.CLOCK.load_private(directory / 'applied-owner-authorized.json')
                self.assertEqual(grant['preparationSHA256'], G.D.digest(directory / 'applied-owner-ready.json'))
                calls.append('lose-owner')
                if owner_case == 'cancel-before-consume':
                    raise RuntimeError('rescue')
                self.time += 10
                decision = dict(authorization=grant, consumedAtNanoseconds=self.time - 5,
                                deadlineNanoseconds=grant['requestedAtNanoseconds'] + 10 * G.D.NS)
                G.D.save_new(directory / 'applied-owner-decision.json', decision)
                G.D.save_new(directory / 'applied-owner-exit.json',
                             dict(decision, exitObservedAtNanoseconds=self.time - 4 + int(owner_case == 'wrong-exit')))
                del self.processes[11], self.processes[12]
                phase[0] = 'lost'
                record_path.write_text(json.dumps(dict(owned, phase='restored', layoutPending=False,
                    independentGuardVerified=owner_case != 'unverified', internalDisplay=dict(owned['internalDisplay'], pending=False))))
                self.emit([(self.time - 4, 'appliedOwnerFaultExitObserved')])
                self.emit([(self.time - 3, 'restorationStarted'), (self.time - 1, 'restorationVerified')], role='helper')
            if backend.safety_deadline is not None and (
                keep_helper or (helper_loss_case == 'missing-kernel-exit' and 12 not in self.processes)
            ):
                self.time = backend.safety_deadline
            backend.tick()
            time.sleep(.001)
        backend.wait = wait
        backend.preflight = lambda: calls.append('sleep-preflight')
        current = [snapshot]
        def witness(flag, request=None):
            if primary and phase[0] == 'primary':
                return translated if request is None else internal
            if helper_loss or applied_owner or primary:
                return active_only if request is None else disabled_internal
            return current[0]
        backend.witness = witness
        def visual(message, normal_button=None, *, checkpoint=None):
            if normal_button is None:
                calls.append('visual')
                if applied_owner and checkpoint == 'stable-active':
                    self.time += 3
                    return dict(answer='normal', continuousNs=self.time)
                if checkpoint == 'external-primary' and primary_case == 'cancel':
                    self.time += 1
                    raise RuntimeError('physical-anomaly-or-unconfirmed')
                return
            self.assertEqual(normal_button, '已调整')
            calls.append('adjustment-dialog')
            if first_cancel:
                raise RuntimeError('physical-anomaly-or-unconfirmed')
            current[0] = snapshot if mismatch else adjusted_snapshot()
        backend.visual = visual
        def read_c(phase, expected=None, *, external_main=False):
            calls.append(phase)
            if phase == 'helper-loss-final' and helper_loss_case == 'late-final':
                self.time = backend.safety_deadline + 1
            if phase == 'helper-loss-final' and helper_loss_case == 'expired-during-read':
                self.time = backend.safety_deadline
                backend.tick()
            if external_main:
                return R.BatchMac.read_C(backend, phase, expected, external_main=True)
            target = expected if expected is not None else (backend.active_C if new_c else snapshot)
            G.D.require(G.D.signature(current[0]) == G.D.signature(target), 'c-or-mode-mismatch')
            return [current[0], current[0]], internal
        backend.read_C = read_c
        backend.start_recorder = lambda: calls.append('recorder-ready')
        backend.capture = lambda name: FIX.capture(100, 100)
        def launch(directory, boot):
            process = G.RecoveryBatchGate.launch_application(self.gate, directory, boot, lambda *a, **k: child)
            self.pipe = self.gate.stream
            G.D.save_new(self.gate.native_budget_directory / 'app-process.json',
                         {key: self.processes[10][key] for key in ('pid', 'startSeconds', 'startMicroseconds')})
            return process
        phase = ['standby']
        def run(args, **kwargs):
            command = args[2]
            calls.append(command)
            if command == 'status':
                if phase[0] == 'primary':
                    return SimpleNamespace(returncode=0, stdout=json.dumps(dict(result='status', sessionState={'applied': {}},
                        selectedMode='externalPrimary', stateMode='externalPrimary', requiresExplicitActivation=False,
                        actions=['apply-externalOnly', 'apply-externalPrimary', 'quit'])).encode())
                status = {'standby': 'waiting', 'start': 'applied', 'lost': 'recoveryIncomplete', 'waiting': 'wakeRecovery'}.get(
                    phase[0], 'manualConfiguration')
                actions = ['quit'] if phase[0] == 'waiting' else ['apply-externalOnly', 'quit']
                if primary or (stop_case == 'unsafe-actions' and phase[0] == 'waiting'):
                    actions.append('apply-externalPrimary')
                if status == 'applied':
                    actions.append('restore-for-configuration')
                    if helper_loss_case == 'changed-before-fault' and 'visual' in calls:
                        actions.append('apply-externalPrimary')
                if status == 'manualConfiguration':
                    actions.extend(('confirm-configuration', 'retry'))
                history = None
                if sleep_stop and self.gate.wake is not None:
                    history = (wake_reply(191) if waiting else wake_reply(191, 1425))['wakeStates']
                    if stop_case == 'wrong-checkmark':
                        history[0]['appliedCheckmark'] = True
                blocked = dict(sessionState={'recoveryIncomplete': {}}, actions=['retry-recovery'],
                    appliedCheckmark=False, selectedMode='externalOnly', stateMode='externalOnly',
                    requiresExplicitActivation=False, continuousNs=self.time) if phase[0] == 'lost' else None
                return SimpleNamespace(returncode=0, stdout=json.dumps(dict(result='status', sessionState={status: {}},
                    selectedMode='externalOnly', stateMode='externalOnly', requiresExplicitActivation=phase[0]=='standby',
                    wakeStates=history, firstBlockedState=blocked,
                    initialOwnerFaultQuitReady=bool(applied_owner and phase[0]=='lost'),
                    actions=(['apply-externalOnly'] if helper_loss_case == 'unsafe-status' else ['retry-recovery'])
                    if phase[0] == 'lost' else actions)).encode())
            if command == 'apply-externalOnly':
                phase[0] = 'start'
                if helper_loss or applied_owner or primary:
                    record_path.parent.mkdir(mode=0o700)
                    G.D.save_new(record_path, owned)
                for role, pid in (('owner', 11), ('helper', 12)):
                    G.D.save_new(self.gate.native_budget_directory / (role+'-process.json'),
                                 {key: self.processes[pid][key] for key in ('pid', 'startSeconds', 'startMicroseconds')})
                    self.gate.bind_registered_process(role)
                    backend.registered_roles.add(role)
                self.time = 21
                self.emit([(20, 'disableStarted'), (21, 'disableFinished')])
                if applied_owner:
                    directory = self.gate.native_budget_directory
                    identities = {role: {key: info[key] for key in ('pid', 'startSeconds', 'startMicroseconds')}
                                  for role, info in self.gate.roles.items()}
                    if owner_case == 'wrong-helper':
                        identities['helper']['startSeconds'] += 1
                    G.D.save_new(directory / 'initial-consumed.json', 19)
                    G.D.save_new(directory / 'applied-owner-ready.json', dict(identities, owned=owned,
                                 phase=applied_owner, readyAtNanoseconds=21))
            elif command == 'apply-externalPrimary':
                inner = snapshot['displays'][0]
                directory = self.gate.native_budget_directory
                self.assertTrue(G.D.CLOCK.load_private(directory / 'policy.json')['returnToPrimary'])
                request = G.D.CLOCK.load_private(directory / 'primary-authorized.json')
                phase[0] = 'primary'
                self.time += 10
                del self.processes[11], self.processes[12]
                record_path.unlink()
                if primary_case != 'missing-consumption':
                    G.D.save_new(directory / 'primary-consumed.json', request)
                receipt = dict(version=1, app=request['app'], verifiedAtNanoseconds=self.time,
                    expectation=dict(session=owned['session'], generation=1, baseline=owned['baseline'],
                        internalIdentity=inner['identityUUID'], numericIDHint=inner['id'], hardware=hardware),
                    record=dict(owned, layoutPending=False, phase='restored', independentGuardVerified=True,
                                internalDisplay=dict(owned['internalDisplay'], pending=False)))
                mutate_receipt(receipt)
                G.D.save_new(directory / 'restoration.json', receipt)
                baseline, target = G.primary_layouts(snapshot)
                G.D.save_new(primary_path, dict(version=2, session=str(uuid.uuid4()), generation=1, phase='owned',
                            layoutPending=True, sourceUnresolved=False, baseline=baseline, applied=target))
            elif command == 'restore-for-configuration':
                phase[0] = 'restore'
                self.time = 33
                stages = list(zip(range(30, 34), ('restorationStarted', 'restorationVerified',
                                                 'pauseVerificationStarted', 'pauseVerificationFinished')))
                if sleep_stop:
                    stages.insert(0, (29, 'manualPauseRequested'))
                self.emit(stages, contexts={'manualPauseRequested': dict(paused, paused=False),
                                            'pauseVerificationFinished': paused} if sleep_stop else None)
                if wake_complete or sleep_stop:
                    record_path.parent.mkdir(mode=0o700)
                    inner, external = current[0]['displays']
                    translated = dict(main=external['identityUUID'], origins=[
                        inner['identityUUID'], dict(x=-external['originX'], y=-external['originY']),
                        external['identityUUID'], dict(x=0, y=0)])
                    G.D.save_new(record_path, dict(owned, version=3, layoutPending=False,
                        internalDisplay=dict(owned['internalDisplay'], pending=False), preDisableLayout=translated))
            elif command == 'confirm-configuration':
                phase[0] = 'confirm-user'
                self.time = 41
                self.emit([(40, 'configurationConfirmationStarted'), (41, 'configurationConfirmationFinished')])
            elif command in ('quit', R.INITIAL_OWNER_EXIT_ACTION):
                self.time = max(self.time + 1, 1601)
                if new_c and self.gate.confirmed_requests < 3:
                    current[0] = snapshot
                inner, external = current[0]['displays']
                layout = dict(main=inner['identityUUID'], origins=[inner['identityUUID'], dict(x=inner['originX'], y=inner['originY']),
                              external['identityUUID'], dict(x=external['originX'], y=external['originY'])])
                expectation = dict(session=str(uuid.uuid4()), generation=3, baseline=layout,
                    internalIdentity=inner['identityUUID'], numericIDHint=inner['id'], hardware=hardware)
                record = dict(session=expectation['session'], generation=3, baseline=layout, phase='restored',
                    layoutPending=False, sourceUnresolved=False, independentGuardVerified=True,
                    internalDisplay=dict(identity=inner['identityUUID'], baseline=True, pending=False, hardwareIdentity=hardware))
                if sleep_stop:
                    self.time = 1610
                    events = [(1604, 'stopRequested')]
                    if waiting and stop_case != 'late':
                        events.insert(0, (1603, 'stopWhileWakeWaiting'))
                    self.emit(events, contexts={'stopWhileWakeWaiting': woke,
                        'stopRequested': dict(paused, cycle=1, stopRequested=True)})
                    for item in (record, expectation):
                        item.update(session=owned['session'], generation=1)
                    record_path.unlink()
                if command == R.INITIAL_OWNER_EXIT_ACTION:
                    directory = self.gate.native_budget_directory
                    request = G.D.CLOCK.load_private(directory / 'applied-owner-quit-request.json')
                    G.D.save_new(directory / 'applied-owner-quit-consumed.json', request)
                    record = G.D.CLOCK.load_private(record_path)
                    expectation.update(session=record['session'], generation=record['generation'])
                    record_path.unlink()
                elif command == 'quit' and record_path.exists() and helper_loss_case != 'prefix-residual':
                    record_path.unlink()
                receipt = dict(version=1,
                    app={key: self.processes[10][key] for key in ('pid', 'startSeconds', 'startMicroseconds')},
                    verifiedAtNanoseconds=self.time, expectation=expectation, record=record)
                if primary and phase[0] == 'primary':
                    layout = G.D.CLOCK.load_private(primary_path)
                    layout.update(phase='restored', layoutPending=False)
                    if primary_case == 'other-session':
                        layout['session'] = str(uuid.uuid4())
                    primary_path.write_text(json.dumps(layout))
                else:
                    mutate_receipt(receipt)
                    G.D.save_new(self.gate.native_budget_directory / 'restoration.json', receipt)
                if stop_fault:
                    self.emit([(1601, 'firstConnectionInvalidation')], invalidation_source='protection-communication')
                    cause = dict(type='connection-invalidation', clock='mach_continuous_time/ns', role='controller',
                        source='protection-communication', observedAtNanoseconds=1601, recoveryStartedAtNanoseconds=1600)
                    os.write(self.writer, (json.dumps(cause) + '\n').encode())
                for pid in list(self.processes):
                    if not keep_helper or pid != 12:
                        del self.processes[pid]
                child.poll = lambda: 0
                os.close(self.writer)
                self.writer = None
                self.pipe.thread.join(timeout=1)
            return SimpleNamespace(returncode=0, stdout=b'{"result":"accepted","stateMode":"externalOnly","selectedMode":"externalOnly"}')
        backend.wait_application = lambda action: self.gate.control_application('status', run)
        def capture(name):
            self.time = 170
            return FIX.capture(100, 100)
        backend.capture = capture
        def sleep_once():
            self.time = 1600
            if sleep_stop:
                directory = self.gate.native_budget_directory
                self.assertFalse((directory / 'wake-authorized.json').exists())
                self.assertTrue(G.D.CLOCK.load_private(directory / 'policy.json')['noWakeDisable'])
                phase[0] = 'waiting' if waiting else 'paused'
                if stop_case in ('reordered', 'changed'):
                    rewritten = G.D.CLOCK.load_private(record_path)
                    for name in ('baseline', 'preDisableLayout'):
                        pairs = rewritten[name]['origins']
                        rewritten[name]['origins'] = pairs[2:] + pairs[:2]
                    if stop_case == 'changed':
                        rewritten['baseline']['origins'][1]['x'] += 1
                    record_path.write_text(json.dumps(rewritten))
                events = [(190, 'sleepRequested'), (194, 'powerAcknowledged'), (1415, 'systemHasPoweredOn')]
                self.emit(events, role='helper')
                self.gate.tick()
                if not waiting:
                    events.append((1416, 'wakeTopologyWaiting'))
                    if stop_case != 'missing-ready':
                        events.append((1419, 'wakeTopologyReady'))
                events.append((1420, 'wakeTopologyWaiting' if waiting else 'pauseVerificationFinished'))
                if stop_case == 'reapply':
                    events.append((1421, 'disableStarted'))
                if stop_case == 'ready':
                    events.append((1421, 'wakeTopologyReady'))
                self.emit(events, contexts={'sleepRequested': dict(woke, sleeping=True, preparingForSleep=True),
                    'powerAcknowledged': dict(woke, sleeping=True), 'systemHasPoweredOn': woke,
                    'wakeTopologyWaiting': woke, 'wakeTopologyReady': woke,
                    'pauseVerificationFinished': dict(paused, cycle=int(stop_case != 'stale'))})
                self.gate.observe_power(FIX.evidence()['intervals'][0]['powerEvent'], FIX.SESSION)
                return
            events = ([(190, 'sleepRequested'), (1415, 'systemHasPoweredOn'), (1420, 'wakeTopologyReady'),
                       (1421, 'pauseVerificationFinished')] if new_c else
                      [(190, 'sleepRequested'), (1415, 'systemHasPoweredOn'), (1420, 'restorationStarted'),
                       (1421, 'restorationVerified')])
            if wake_complete:
                events[2:] = [(1420, 'wakeTopologyReady'), (1421, 'pauseVerificationFinished')]
            self.emit(events if wake_complete else events + [(1430, 'disableStarted'), (1440, 'disableFinished')])
            self.gate.observe_power(FIX.evidence()['intervals'][0]['powerEvent'], FIX.SESSION)
        backend.sleep_once = sleep_once
        backend.sleep_and_verify = lambda before: self.gate.verify_sleep(before, FIX.capture(1000, 200), FIX.evidence(),
            dict(result='status', sessionState={'applied': {}}, selectedMode='externalOnly', stateMode='externalOnly',
                 requiresExplicitActivation=False), 'a'*64)
        inner = snapshot['displays'][0]
        internal = dict(state={'_0': dict(id=inner['id'], identityUUID=inner['identityUUID'], reportedIdentityUUID=inner['identityUUID'],
                         isBuiltIn=True, isActive=True, isOnline=True, hardwareIdentity=hardware)})
        external = snapshot['displays'][1]
        primary_path = state / 'recovery-record.json'
        translated = dict(displays=[
            dict(inner, isMain=False, originX=-external['originX'] + int(primary_case == 'shifted'),
                 originY=-external['originY']), dict(external, isMain=True, originX=0, originY=0)])
        active_only = dict(displays=[dict(external, isMain=True, originX=0, originY=0)])
        disabled_internal = copy.deepcopy(internal)
        disabled_internal['state']['_0']['isActive'] = False
        if helper_loss_case in ('prefix', 'prefix-residual'):
            disabled_internal['state']['_0']['isActive'] = True
        record_path = state / 'internal-session/recovery-record.json'
        owned = dict(session=FIX.SESSION, generation=1, phase='owned',
            baseline=dict(main=inner['identityUUID'], origins=[inner['identityUUID'], dict(x=0, y=0),
                          external['identityUUID'], dict(x=external['originX'], y=external['originY'])]),
            applied=dict(main=external['identityUUID'], origins=[external['identityUUID'], dict(x=0, y=0)]),
            layoutPending=True, sourceUnresolved=False,
            internalDisplay=dict(identity=inner['identityUUID'], hardwareIdentity=hardware, baseline=True,
                                 pending=True, applied=False))
        def lose_helper(request):
            directory = self.gate.native_budget_directory
            self.assertEqual(request['target'], {key: self.processes[12][key] for key in request['target']})
            self.assertTrue((directory / 'stopped').is_file())
            self.assertTrue(G.D.CLOCK.load_private(directory / 'policy.json')['stableHelperLoss'])
            R.BatchMac.dispatch_helper_fault(backend, request)
            self.assertEqual(G.D.CLOCK.load_private(directory / 'helper-fault-request.json'), request)
            calls.append('lose-helper')
            if helper_loss_case == 'uncertain-send':
                raise OSError('fixture')
            owner = {key: self.processes[11][key] for key in ('pid', 'startSeconds', 'startMicroseconds')}
            del self.processes[12]
            del self.processes[11]
            self.time += 6
            if helper_loss_case != 'missing-native-receipt':
                accepted = dict(request, generation=2) if helper_loss_case == 'other-generation' else request
                receipt = dict(request=accepted, consumedAtNanoseconds=self.time - 4)
                G.D.save_new(directory / 'helper-fault-decision.json', receipt)
            phase[0] = 'lost'
            invalidation_at = self.time - (5 if helper_loss_case == 'early-communication-loss' else 3)
            stages = [(invalidation_at, 'firstConnectionInvalidation'),
                      (self.time - 2, 'enableFinished'), (self.time - 1, 'restorationVerified')]
            if helper_loss_case != 'missing-kernel-exit':
                stages.append((self.time, 'helperFaultExitObserved'))
            source = 'io-negative' if helper_loss_case == 'unrelated-invalidation' else 'protection-communication'
            self.emit(stages, invalidation_source=source)
            restored = dict(owned, phase='restored', layoutPending=False,
                            internalDisplay=dict(owned['internalDisplay'], pending=False))
            record_path.write_text(json.dumps(restored))
            if helper_loss_case not in ('missing-native-receipt', 'missing-owner-proof'):
                proof = dict(version=1, owner=owner, decision=receipt, record=restored,
                             verifiedAtNanoseconds=self.time - 1)
                if helper_loss_case == 'wrong-owner-proof':
                    proof['owner'] = dict(owner, startSeconds=owner['startSeconds'] + 1)
                if helper_loss_case == 'wrong-owner-proof-record':
                    proof['record'] = dict(restored, generation=2)
                if helper_loss_case == 'wrong-owner-proof-decision':
                    proof['decision'] = dict(receipt, consumedAtNanoseconds=self.time - 5)
                if helper_loss_case == 'wrong-owner-proof-time':
                    proof['verifiedAtNanoseconds'] = self.time - 2
                staged = directory / '.helper-fault-owner-restoration.pending'
                published = directory / 'helper-fault-owner-restoration.json'
                G.D.save_new(staged, proof)
                if helper_loss_case == 'owner-proof-replaced-before-read':
                    G.D.save_new(published, proof)
                else:
                    os.link(staged, published, follow_symlinks=False)
        if helper_loss:
            backend.dispatch_helper_fault = lose_helper
        def exit_and_verify():
            self.gate.verify_exit(backend.active_C if new_c else snapshot, hardware, [current[0], current[0]], internal,
                                  lambda binding: binding['pid'] not in self.processes)
            backend.check_exit_records()
            return True
        backend.exit_and_verify = exit_and_verify
        control = self.gate.control_application
        def confirm(**kwargs):
            if new_c:
                self.assertTrue(kwargs.get('new_layout'))
                calls.append('new-layout-dialog')
                if second_timeout:
                    raise RuntimeError('human-dialog-failed')
                if changed_during_final:
                    current[0] = snapshot
            self.gate.configuration_visual_at = self.time
            return True
        def sample_helper(binding):
            self.assertEqual(binding, self.gate.roles['helper'])
            calls.append('sample-helper')
            return binding
        with patch.object(self.gate, 'launch_application', launch), \
             patch.object(self.gate, 'control_application', lambda action, *a: control(action, run)), \
             patch.object(self.gate, 'confirm_configuration_visual', confirm), \
             patch.object(R.subprocess, 'run', side_effect=run), \
             patch.object(G, 'sample_helper_resources', side_effect=sample_helper), \
             patch.object(G, 'helper_resource_interval', return_value=dict(observedSeconds=3.0)), \
             patch.object(G.D.CLOCK, 'native_sample', side_effect=lambda: FIX.raw(self.time * 2 // 3, self.time * 2 // 3)), \
             patch.object(G, 'process_has_exited', side_effect=lambda binding: binding['pid'] not in self.processes):
            scope = R.OBSERVED_C_SLEEP_SCOPE if observed_c else (
                (R.CONFIRMED_C_EXIT_SCOPE if confirmed_c_exit else R.CONFIRMED_C_SLEEP_SCOPE) if new_c else None)
            if helper_loss:
                scope = R.STABLE_HELPER_LOSS_SCOPE
            if primary:
                scope = backend.field['scope'] = R.PRIMARY_RETURN_SCOPE
            if applied_owner:
                scope = backend.field['scope']
                verify = self.gate.verify_restoration
                self.gate.verify_restoration = lambda *args: verify(*args, has_exited=G.process_has_exited)
            if wake_complete or sleep_stop:
                scope = backend.field['scope'] = (R.WAKE_OWNER_COMPLETE_SCOPE if wake_complete else
                    R.WAITING_STOP_SCOPE if waiting else R.PAUSED_SLEEP_SCOPE)
                backend.field['probeSHA256'] = 'a'*64
                backend.capture = lambda name: FIX.capture(1000, 200) if name == 'after' else capture(name)
                backend.stop_recorder = FIX.evidence
                backend.sleep_and_verify = lambda before: R.BatchMac.sleep_and_verify(backend, before)
            if wake_complete:
                backend.open_initial_owner_visual = lambda: calls.append('armed')
                def reject_unbound_stop(confirmed):
                    self.assertEqual(confirmed, G.D.CLOCK.load_private(self.root / 'f2-confirmed.private.json'))
                    raise RuntimeError('wake-owner-stop-unbound')
                backend.owner_complete_fault = reject_unbound_stop
            result = R.execute(backend, self.gate, unattended=unattended, scope=scope)
        return result

    def test_manual_pause_crosses_sleep_without_confirm_or_a_second_disable(self):
        result = self.fixed_round(sleep_stop='manual-pause', stop_case='reordered')
        self.assertTrue(result['passed'], result)
        self.assertNotIn('confirm-configuration', self.round_calls)
        self.assertEqual((result['confirmedRequests'], result['nativeDisableObserved']), (4, 1))
        self.assertEqual(result['sleepStopVerified']['phase'], 'manual-pause')

    def test_manual_pause_layout_change_stops_before_claiming_success(self):
        result = self.fixed_round(sleep_stop='manual-pause', stop_case='changed')
        self.assertEqual(result['stopReason'], 'sleep-stop-record-changed')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_primary_return_uses_original_internal_receipt_then_verifies_layout_closeout(self):
        result = self.fixed_round(primary=True)
        self.assertTrue(result['passed'], result)
        self.assertEqual((result['confirmedRequests'], result['nativeDisableObserved']), (3, 1))
        self.assertTrue(result['primaryReturnVerified'])
        self.assertEqual(self.round_calls.count('apply-externalPrimary'), 1)
        self.assertEqual(self.round_calls.count('quit'), 1)
        self.assertEqual(self.round_calls.count('sample-helper'), 2)
        self.assertNotIn('sleep-preflight', self.round_calls)

    def test_primary_missing_consumption_never_retries_a_write(self):
        result = self.fixed_round(primary=True, primary_case='missing-consumption')
        self.assertFalse(result['passed'])
        self.assertEqual(self.round_calls.count('apply-externalPrimary'), 1)
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_primary_cancel_verifies_both_restorations_without_erasing_failure(self):
        result = self.fixed_round(primary=True, primary_case='cancel')
        self.assertFalse(result['passed'])
        self.assertTrue(result['safetyHandoff']['recoveryVerified'], result)
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_primary_changed_translation_does_not_pass_on_app_status_alone(self):
        result = self.fixed_round(primary=True, primary_case='shifted')
        self.assertEqual(result['stopReason'], 'c-or-mode-mismatch')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_primary_exit_rejects_another_layout_session(self):
        result = self.fixed_round(primary=True, primary_case='other-session')
        self.assertEqual(result['stopReason'], 'primary-restoration-unbound')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_manual_pause_cannot_finish_with_topology_still_waiting(self):
        result = self.fixed_round(sleep_stop='manual-pause', stop_case='missing-ready')
        self.assertFalse(result['passed'])
        self.assertEqual(result['stopReason'], 'sleep-stop-stage-unbound')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_manual_pause_does_not_credit_a_previous_epoch(self):
        result = self.fixed_round(sleep_stop='manual-pause', stop_case='stale')
        self.assertEqual(result['stopReason'], 'manual-pause-not-preserved')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_waiting_stop_requires_stop_at_the_original_wait(self):
        result = self.fixed_round(sleep_stop='wake-wait')
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['sleepStopVerified']['phase'], 'wake-wait')
        self.assertEqual((result['confirmedRequests'], result['nativeDisableObserved']), (5, 1))

    def test_waiting_observation_alone_cannot_prove_stop_was_in_phase(self):
        result = self.fixed_round(sleep_stop='wake-wait', stop_case='late')
        self.assertEqual(result['stopReason'], 'sleep-stop-stage-unbound')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_wake_wait_refuses_unapproved_mode_action_and_quits_once(self):
        result = self.fixed_round(sleep_stop='wake-wait', stop_case='unsafe-actions')
        self.assertEqual(result['stopReason'], 'application-actions-unbound')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_manual_pause_rejects_transient_success_checkmark_even_with_correct_final_actions(self):
        result = self.fixed_round(sleep_stop='manual-pause', stop_case='wrong-checkmark')
        self.assertEqual(result['stopReason'], 'wake-application-history-unbound')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_wait_already_finished_stops_with_one_safety_exit(self):
        result = self.fixed_round(sleep_stop='wake-wait', stop_case='ready')
        self.assertEqual(result['stopReason'], 'wake-stop-stage-missed')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_manual_pause_reapplication_is_over_budget(self):
        result = self.fixed_round(sleep_stop='manual-pause', stop_case='reapply')
        self.assertEqual(result['stopReason'], 'native-disable-outside-budget')
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_first_success_owner_loss_closes_real_pipe_with_one_verified_exit(self):
        result = self.fixed_round(applied_owner='first-success')
        self.assertTrue(result['passed'], result)
        self.assertEqual((result['confirmedRequests'], result['nativeDisableObserved']), (2, 1))
        self.assertTrue(result['appliedOwnerExitVerified'] and result['pipeEOF'])
        self.assertTrue(result['firstFaultPermissionsVerified'])
        self.assertEqual(self.round_calls.count('lose-owner'), 1)
        self.assertEqual(self.round_calls.count(R.INITIAL_OWNER_EXIT_ACTION), 1)
        self.assertNotIn('quit', self.round_calls)
        self.assertNotIn('sample-helper', self.round_calls)

    def test_stable_owner_binds_confirmation_and_samples_before_loss(self):
        result = self.fixed_round(applied_owner='stable')
        self.assertTrue(result['passed'], result)
        directory = self.gate.native_budget_directory
        self.assertEqual(G.D.CLOCK.load_private(directory / 'policy.json')['appliedOwnerLoss'], 'stable')
        ready = G.D.CLOCK.load_private(directory / 'applied-owner-ready.json')
        request = G.D.CLOCK.load_private(directory / 'applied-owner-authorized.json')
        self.assertLess(ready['readyAtNanoseconds'], request['stableConfirmedAtNanoseconds'])
        self.assertLessEqual(request['stableConfirmedAtNanoseconds'], request['requestedAtNanoseconds'])
        self.assertTrue((self.root / 'applied-owner-stable.private.json').is_file())
        self.assertEqual(self.round_calls.count('sample-helper'), 2)
        self.assertNotIn('sleep-preflight', self.round_calls)

    def test_unbound_applied_helper_cannot_trigger_owner_loss(self):
        result = self.fixed_round(applied_owner='first-success', owner_case='wrong-helper')
        self.assertFalse(result['passed'])
        self.assertNotIn('lose-owner', self.round_calls)
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_applied_owner_failure_before_consumption_latches_the_cancel(self):
        result = self.fixed_round(applied_owner='first-success', owner_case='cancel-before-consume')
        self.assertTrue(result['unclaimedFaultCancelled'], result)
        self.assertEqual((self.gate.native_budget_directory / 'applied-owner-decision.json').read_bytes(), b'')
        self.assertNotIn('quit', self.round_calls)

    def test_wrong_applied_owner_exit_timestamp_cannot_authorize_verified_exit(self):
        result = self.fixed_round(applied_owner='first-success', owner_case='wrong-exit')
        self.assertEqual(result.get('stopReason'), 'applied-owner-exit-unbound', result)
        self.assertFalse(result['unclaimedFaultCancelled'])
        self.assertNotIn(R.INITIAL_OWNER_EXIT_ACTION, self.round_calls)

    def test_cancelled_endpoint_does_not_discard_verified_cleanup_or_claim_a_pass(self):
        result = self.fixed_round(applied_owner='first-success', owner_case='cancelled')
        self.assertFalse(result['passed'])
        self.assertTrue(result.get('appliedOwnerExitVerified'), result)
        self.assertTrue(result['safetyHandoff']['userHandoffRequired'])
        self.assertFalse(result['safetyHandoff']['recoveryVerified'])

    def test_wake_complete_failed_stop_uses_current_c_and_one_safety_quit(self):
        result = self.fixed_round(wake_complete=True)
        self.assertEqual(result.get('stopReason'), 'wake-owner-stop-unbound', result)
        self.assertNotIn('adjustment-dialog', self.round_calls)
        self.assertEqual(self.round_calls.count('armed'), 1)
        self.assertEqual(self.round_calls.count('quit'), 1)
        self.assertTrue(result['safetyHandoff']['recoveryVerified'])
        self.assertEqual(result['nativeDisableObserved'], 1)
        self.assertEqual(result['confirmedRequests'], 3)
        self.assertTrue(G.D.CLOCK.load_private(self.gate.native_budget_directory / 'policy.json')['wakeOwnerCompleteObservation'])

    def test_helper_loss_observes_restoration_and_hands_off_without_quit(self):
        result = self.fixed_round(helper_loss=True)
        self.assertTrue(result.get('faultObservationVerified'), result)
        self.assertTrue(result['faultSoftwareRestorationVerified'])
        self.assertTrue(result['faultHandoffRequired'])
        self.assertTrue(result['firstFaultPermissionsVerified'])
        self.assertTrue((self.root / 'helper-loss-restored-record.private.json').is_file())
        self.assertFalse(result['passed'])
        self.assertEqual(result['stableHelperResources'], dict(measurementAvailable=True, observedSeconds=3.0))
        first_sample = self.round_calls.index('sample-helper')
        self.assertEqual(self.round_calls[first_sample:first_sample + 3], ['sample-helper', 'visual', 'sample-helper'])
        self.assertLess(first_sample + 2, self.round_calls.index('lose-helper'))
        self.assertEqual(self.round_calls.count('lose-helper'), 1)
        self.assertLess(self.round_calls.index('armed'), self.round_calls.index('waiting'))
        self.assertLess(self.round_calls.index('waiting'), self.round_calls.index('lose-helper'))
        self.assertLess(self.round_calls.index('helper-loss-restored'), self.round_calls.index('confirm-helper'))
        self.assertLess(self.round_calls.index('confirm-helper'), self.round_calls.index('helper-loss-final'))
        clock = G.D.CLOCK.load_private(self.root / 'helper-loss-clock.json')
        self.assertEqual(clock['confirmation']['event'], 'confirmed')
        self.assertIsNotNone(clock['after'])
        self.assertNotIn('quit', self.round_calls)
        self.assertNotIn('sleep-preflight', self.round_calls)

    def test_helper_loss_requires_waiting_probe_before_dispatch(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='probe-ended')
        self.assertEqual(result['stopReason'], 'initial-owner-visual-ended-before-fault')
        self.assertNotIn('lose-helper', self.round_calls)

    def test_helper_deadline_during_final_read_retains_click_but_never_passes(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='expired-during-read')
        self.assertEqual(result['stopReason'], 'helper-loss-deadline')
        self.assertFalse(result['faultPhysicalEndpointVerified'])
        clock = G.D.CLOCK.load_private(self.root / 'helper-loss-clock.json')
        self.assertEqual(clock['confirmation']['event'], 'confirmed')
        self.assertIsNone(clock['after'])
        self.assertNotIn('quit', self.round_calls)

    def test_helper_loss_confirmation_and_final_readback_must_finish_in_window(self):
        for index, case in enumerate(('cancelled', 'no-answer', 'invalid-response', 'late-final')):
            with self.subTest(case=case):
                if index:
                    self.doCleanups()
                    self.setUp()
                result = self.fixed_round(helper_loss=True, helper_loss_case=case)
                self.assertTrue(result.get('faultSoftwareRestorationVerified'), result)
                self.assertFalse(result.get('faultPhysicalEndpointVerified'), result)
                self.assertFalse(result.get('faultObservationVerified'), result)
                self.assertEqual(result['stopReason'], 'helper-loss-clock-window')
                self.assertTrue(result['safetyHandoff']['userHandoffRequired'])
                self.assertFalse(result['safetyHandoff']['recoveryVerified'])
                clock = G.D.CLOCK.load_private(self.root / 'helper-loss-clock.json')
                self.assertEqual(clock['after'] is not None, case == 'late-final')

    def test_helper_loss_prefix_failure_quits_safely_without_injecting(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='prefix')
        self.assertTrue(result['safetyHandoff']['recoveryVerified'], result)
        self.assertEqual(self.round_calls.count('quit'), 1)
        self.assertNotIn('lose-helper', self.round_calls)

    def test_changed_permissions_after_stable_confirmation_prevent_fault_dispatch(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='changed-before-fault')
        self.assertEqual(result['stopReason'], 'application-actions-unbound')
        self.assertTrue(result['safetyHandoff']['recoveryVerified'], result)
        self.assertNotIn('lose-helper', self.round_calls)
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_ambiguous_helper_loss_dispatch_never_quits_or_retries(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='uncertain-send')
        self.assertTrue(result['faultHandoffRequired'], result)
        self.assertFalse(result.get('faultObservationVerified'))
        self.assertEqual(self.round_calls.count('lose-helper'), 1)
        self.assertNotIn('quit', self.round_calls)
        self.assertTrue(result['unclaimedFaultCancelled'])
        self.assertEqual((self.gate.native_budget_directory / 'helper-fault-decision.json').read_bytes(), b'')

    def test_post_fault_display_success_does_not_hide_enabled_write_action(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='unsafe-status')
        self.assertTrue(result.get('faultSoftwareRestorationVerified'), result)
        self.assertTrue(result['faultPhysicalEndpointVerified'])
        self.assertEqual(result['stopReason'], 'helper-loss-application-not-blocked')
        self.assertFalse(result.get('faultObservationVerified'))
        self.assertNotIn('quit', self.round_calls)

    def test_helper_loss_without_bound_dispatch_stops_before_preflight(self):
        with self.assertRaisesRegex(RuntimeError, 'helper-loss-dispatch-not-ready'):
            R.execute(None, self.gate, scope=R.STABLE_HELPER_LOSS_SCOPE)

    def test_helper_loss_without_native_consumption_cannot_match_owner_recovery(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='missing-native-receipt')
        self.assertEqual(result.get('stopReason'), 'helper-loss-native-receipt-missing', result)
        self.assertFalse(result.get('faultObservationVerified'))
        self.assertNotIn('quit', self.round_calls)

    def test_helper_loss_requires_owner_restoration_proof(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='missing-owner-proof')
        self.assertEqual(result.get('stopReason'), 'helper-loss-owner-proof-missing', result)
        self.assertNotIn('confirm-helper', self.round_calls)
        self.assertFalse(result.get('faultPhysicalEndpointVerified'))

    def test_helper_loss_rejects_owner_restoration_proof_for_other_owner(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='wrong-owner-proof')
        self.assertEqual(result.get('stopReason'), 'helper-loss-owner-proof-unbound', result)
        self.assertFalse(result.get('faultPhysicalEndpointVerified'))

    def test_helper_loss_rejects_owner_restoration_proof_for_other_record(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='wrong-owner-proof-record')
        self.assertEqual(result.get('stopReason'), 'helper-loss-owner-proof-unbound', result)
        self.assertFalse(result.get('faultPhysicalEndpointVerified'))

    def test_helper_loss_rejects_owner_restoration_proof_for_other_decision(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='wrong-owner-proof-decision')
        self.assertEqual(result.get('stopReason'), 'helper-loss-owner-proof-unbound', result)
        self.assertFalse(result.get('faultPhysicalEndpointVerified'))

    def test_helper_loss_rejects_owner_restoration_proof_before_restoration(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='wrong-owner-proof-time')
        self.assertEqual(result.get('stopReason'), 'helper-loss-owner-proof-unbound', result)
        self.assertFalse(result.get('faultPhysicalEndpointVerified'))

    def test_helper_loss_rejects_replaced_owner_restoration_proof(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='replaced-owner-proof')
        self.assertEqual(result.get('stopReason'), 'helper-loss-owner-proof-changed', result)
        self.assertFalse(result.get('faultObservationVerified'))

    def test_helper_loss_rejects_native_receipt_from_another_generation(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='other-generation')
        self.assertEqual(result.get('stopReason'), 'helper-loss-native-receipt-unbound', result)
        self.assertFalse(result.get('faultObservationVerified'))
        self.assertFalse(result['unclaimedFaultCancelled'])
        self.assertNotIn('quit', self.round_calls)

    def test_helper_loss_receipt_cannot_replace_observed_exit_status(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='missing-kernel-exit')
        self.assertEqual(result.get('stopReason'), 'helper-loss-deadline', result)
        self.assertFalse(result.get('faultObservationVerified'))
        self.assertNotIn('quit', self.round_calls)

    def test_helper_loss_rejects_copy_of_owner_proof_before_first_read(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='owner-proof-replaced-before-read')
        self.assertEqual(result.get('stopReason'), 'helper-loss-owner-proof-changed', result)
        self.assertFalse(result.get('faultObservationVerified'))

    def test_helper_loss_does_not_admit_other_first_invalidation(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='unrelated-invalidation')
        self.assertEqual(result.get('stopReason'), 'native-fault')
        self.assertFalse(result.get('faultObservationVerified'))

    def test_helper_loss_does_not_admit_communication_loss_before_consumption(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='early-communication-loss')
        self.assertEqual(result.get('stopReason'), 'helper-loss-invalidation-unbound')
        self.assertFalse(result.get('faultObservationVerified'))

    def test_fixed_entry_runs_real_gate_pipe_sleep_and_exit_validators_without_hardware(self):
        result = self.fixed_round()
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['confirmedRequests'], 5)
        self.assertEqual(result['nativeDisableObserved'], 2)
        self.assertIsNone(self.pipe.fd)
        self.assertTrue(self.gate.application_process.stdout.closed)

    def test_confirmed_c_direct_exit_keeps_user_layout_without_sleep(self):
        result = self.fixed_round(new_c=True, confirmed_c_exit=True)
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['scope'], R.CONFIRMED_C_EXIT_SCOPE)
        self.assertEqual((result['consumedRequests'], result['confirmedRequests'], result['nativeDisableObserved']), (4, 4, 1))
        self.assertEqual([c for c in self.round_calls if c in ('apply-externalOnly', 'restore-for-configuration',
                         'confirm-configuration', 'quit')],
                         ['apply-externalOnly', 'restore-for-configuration', 'confirm-configuration', 'quit'])
        self.assertEqual([c for c in self.round_calls if c in ('preflight', 'restored-initial-C', 'adjustment-dialog',
                         'confirmed-C', 'new-layout-dialog', 'ready-to-confirm-C', 'confirm-configuration', 'post-confirmed-C')],
                         ['preflight', 'restored-initial-C', 'adjustment-dialog', 'confirmed-C', 'new-layout-dialog',
                          'ready-to-confirm-C', 'confirm-configuration', 'post-confirmed-C'])
        self.assertNotIn('recorder-ready', self.round_calls)
        self.assertEqual(self.round_calls.count('quit'), 1)
        self.assertFalse((self.gate.native_budget_directory / 'wake-authorized.json').exists())

    def test_confirmed_c_sleep_uses_adjusted_layout_through_wake_and_exit(self):
        result = self.fixed_round(new_c=True)
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['scope'], R.CONFIRMED_C_SLEEP_SCOPE)
        self.assertEqual((result['consumedRequests'], result['confirmedRequests'], result['nativeDisableObserved']), (5, 5, 2))
        self.assertEqual([c for c in self.round_calls if c in ('restored-initial-C', 'adjustment-dialog', 'confirmed-C',
                         'new-layout-dialog', 'ready-to-confirm-C', 'confirm-configuration', 'post-confirmed-C')],
                         ['restored-initial-C', 'adjustment-dialog', 'confirmed-C', 'new-layout-dialog',
                          'ready-to-confirm-C', 'confirm-configuration', 'post-confirmed-C'])
        self.assertIn('recorder-ready', self.round_calls)
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_observed_c_uses_actual_arrangement_through_sleep_and_exit(self):
        result = self.fixed_round(observed_c=True)
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['scope'], R.OBSERVED_C_SLEEP_SCOPE)
        self.assertEqual((result['consumedRequests'], result['confirmedRequests'], result['nativeDisableObserved']), (5, 5, 2))

    def test_observed_c_changes_during_final_confirmation_stop_before_save_or_sleep(self):
        result = self.fixed_round(observed_c=True, changed_during_final=True)
        self.assertEqual(result['stopReason'], 'c-or-mode-mismatch')
        self.assertTrue(result['safetyHandoff']['recoveryVerified'])
        self.assertNotIn('confirm-configuration', self.round_calls)
        self.assertNotIn('recorder-ready', self.round_calls)

    def test_unresolved_record_prevents_safety_closeout_even_when_desktop_matches(self):
        result = self.fixed_round(helper_loss=True, helper_loss_case='prefix-residual')
        self.assertTrue(result['safetyHandoff']['softwareCVerified'])
        self.assertFalse(result['safetyHandoff']['recoveryVerified'])
        self.assertEqual(self.round_calls.count('quit'), 1)

    def test_confirmed_c_mismatch_stops_before_confirm_and_safety_uses_initial(self):
        result = self.fixed_round(new_c=True, confirmed_c_exit=True, mismatch=True)
        self.assertFalse(result['passed'])
        self.assertEqual(result['stopReason'], 'c-or-mode-mismatch')
        self.assertNotIn('confirm-configuration', self.round_calls)
        self.assertEqual(result['confirmedRequests'], 2)
        self.assertNotIn('new-layout-dialog', self.round_calls)
        self.assertEqual(self.round_calls.count('quit'), 1)
        self.assertTrue(result['safetyHandoff']['recoveryVerified'], result)

    def assert_confirmation_failure(self, direct, **failure):
        result = self.fixed_round(new_c=True, confirmed_c_exit=direct, **failure)
        self.assertFalse(result['passed'], result)
        self.assertEqual(result['confirmedRequests'], 2)
        self.assertNotIn('confirm-configuration', self.round_calls)
        self.assertEqual(self.round_calls.count('quit'), 1)
        self.assertTrue(result['safetyHandoff']['recoveryVerified'], result)
        return result

    def test_confirmed_c_sleep_unchanged_layout_never_opens_final_dialog(self):
        self.assert_confirmation_failure(False, mismatch=True)
        self.assertNotIn('new-layout-dialog', self.round_calls)

    def test_confirmed_c_direct_first_dialog_cancel_stops(self):
        self.assert_confirmation_failure(True, first_cancel=True)
        self.assertNotIn('confirmed-C', self.round_calls)
        self.assertNotIn('new-layout-dialog', self.round_calls)

    def test_confirmed_c_sleep_first_dialog_cancel_stops(self):
        self.assert_confirmation_failure(False, first_cancel=True)
        self.assertNotIn('confirmed-C', self.round_calls)
        self.assertNotIn('new-layout-dialog', self.round_calls)

    def test_confirmed_c_direct_final_dialog_timeout_stops(self):
        self.assert_confirmation_failure(True, second_timeout=True)
        self.assertIn('new-layout-dialog', self.round_calls)
        self.assertNotIn('ready-to-confirm-C', self.round_calls)

    def test_confirmed_c_sleep_final_dialog_timeout_stops(self):
        self.assert_confirmation_failure(False, second_timeout=True)
        self.assertIn('new-layout-dialog', self.round_calls)
        self.assertNotIn('ready-to-confirm-C', self.round_calls)

    def test_confirmed_c_direct_layout_change_during_final_dialog_stops(self):
        self.assert_confirmation_failure(True, changed_during_final=True)
        self.assertIn('ready-to-confirm-C', self.round_calls)

    def test_confirmed_c_sleep_layout_change_during_final_dialog_stops(self):
        self.assert_confirmation_failure(False, changed_during_final=True)
        self.assertIn('ready-to-confirm-C', self.round_calls)

    def test_confirmed_c_fault_after_confirmation_verifies_new_layout(self):
        result = self.fixed_round(new_c=True, confirmed_c_exit=True, stop_fault=True)
        self.assertEqual(result['stopReason'], 'native-fault')
        self.assertEqual(result['confirmedRequests'], 3)
        self.assertEqual(self.round_calls.count('quit'), 1)
        self.assertTrue(result['safetyHandoff']['recoveryVerified'], result)

    def test_exit_only_runs_start_then_quit_and_independent_restoration_without_sleep(self):
        result = self.fixed_round(exit_only=True)
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['scope'], R.EXIT_SCOPE)
        self.assertEqual((result['consumedRequests'], result['confirmedRequests'], result['nativeDisableObserved']), (2, 2, 1))
        controls = [call for call in self.round_calls if call in
                    ('apply-externalOnly', 'restore-for-configuration', 'confirm-configuration', 'quit')]
        self.assertEqual(controls, ['apply-externalOnly', 'quit'])
        self.assertTrue(set(self.round_calls).isdisjoint({'sleep-preflight', 'recorder-ready', 'confirmed-C'}))
        self.assertFalse((self.gate.native_budget_directory / 'wake-authorized.json').exists())
        self.assertTrue(result['pipeEOF'])

    def test_exit_only_fault_preserves_cause_and_verifies_cleanup_without_repeating_quit(self):
        result = self.fixed_round(exit_only=True, stop_fault=True)
        self.assertFalse(result['passed'])
        self.assertEqual(result['stopReason'], 'native-fault')
        self.assertEqual((result['consumedRequests'], result['confirmedRequests'], result['nativeDisableObserved']), (2, 1, 1))
        self.assertTrue(result['safetyHandoff']['recoveryVerified'], result)
        self.assertFalse(result['safetyHandoff']['normalQuitRequested'])
        self.assertEqual(self.round_calls.count('quit'), 1)
        path = self.gate.journal.path.with_suffix('.connections.jsonl')
        causes = [json.loads(line) for line in path.read_text().splitlines() if 'connection-invalidation' in line]
        self.assertEqual([cause['source'] for cause in causes], ['protection-communication'])

    def test_unattended_exit_retains_machine_verification_without_visual_confirmation(self):
        result = self.fixed_round(exit_only=True, unattended=True)
        self.assertTrue(result['passed'], result)
        self.assertEqual(result['scope'], R.UNATTENDED_EXIT_SCOPE)
        self.assertTrue(result['physicalObservationPending'])
        self.assertFalse(result['hardwareAcceptance'])
        self.assertEqual((result['consumedRequests'], result['confirmedRequests'], result['nativeDisableObserved']), (2, 2, 1))
        self.assertEqual([call for call in self.round_calls if call in ('apply-externalOnly', 'quit')],
                         ['apply-externalOnly', 'quit'])
        self.assertIn('preflight', self.round_calls)
        self.assertTrue(set(self.round_calls).isdisjoint({'visual', 'sleep-preflight', 'recorder-ready'}))
        self.assertTrue(result['pipeEOF'])
        self.assertTrue(result['connectionEvidenceComplete'])
        self.assertFalse((self.gate.native_budget_directory / 'wake-authorized.json').exists())

    def test_stop_connection_fault_retains_failure_and_independently_verifies_recovery(self):
        result = self.fixed_round(stop_fault=True)
        self.assertFalse(result['passed'])
        self.assertEqual(result['stopReason'], 'native-fault')
        self.assertEqual((result['consumedRequests'], result['confirmedRequests']), (5, 4))
        self.assertEqual(result['nativeDisableObserved'], 2)
        self.assertTrue(result['safetyHandoff']['recoveryVerified'], result)
        self.assertFalse(result['safetyHandoff']['normalQuitRequested'])
        self.assertTrue(result['pipeEOF'])
        self.assertTrue(self.gate.application_process.stdout.closed)

    def test_fault_recovery_rejects_stale_receipt_without_reissuing_quit(self):
        result = self.fixed_round(stop_fault=True, mutate_receipt=lambda receipt:
                                  receipt['app'].update(startMicroseconds=2))
        self.assertEqual(result['stopReason'], 'native-fault')
        self.assertFalse(result['safetyHandoff']['recoveryVerified'])
        self.assertFalse(result['safetyHandoff']['normalQuitRequested'])
        self.assertTrue(result['safetyHandoff']['userHandoffRequired'])

    def test_fault_recovery_keeps_pending_responsibility_unverified(self):
        result = self.fixed_round(stop_fault=True, mutate_receipt=lambda receipt:
                                  receipt['record'].update(layoutPending=True))
        self.assertEqual(result['stopReason'], 'native-fault')
        self.assertTrue(result['safetyHandoff']['softwareCVerified'])
        self.assertFalse(result['safetyHandoff']['recoveryVerified'])

    def test_fault_recovery_requires_independent_guard_proof(self):
        result = self.fixed_round(stop_fault=True, mutate_receipt=lambda receipt:
                                  receipt['record'].update(independentGuardVerified=False))
        self.assertFalse(result['safetyHandoff']['recoveryVerified'])
        self.assertFalse(result['passed'])

    def test_fault_recovery_waits_for_helper_after_app_exit_and_pipe_eof(self):
        result = self.fixed_round(stop_fault=True, keep_helper=True)
        self.assertTrue(result['pipeEOF'])
        self.assertEqual(result['stopReason'], 'native-fault')
        self.assertFalse(result['safetyHandoff']['recoveryVerified'])
        self.assertTrue(result['safetyHandoff']['userHandoffRequired'])

    def test_safety_handoff_does_not_renew_deadline_or_send_quit_after_expiry(self):
        backend = R.BatchMac.__new__(R.BatchMac)
        backend.gate, backend.journal = self.gate, self.gate.journal
        backend.now = lambda: (self.time, self.time)
        backend.safety_deadline = 100
        self.time = 101
        with patch.object(R.subprocess, 'run') as run:
            result = backend.safety_handoff()
        self.assertEqual(backend.safety_deadline, 100)
        self.assertFalse(result['recoveryVerified'])
        self.assertFalse(result['normalQuitRequested'])
        run.assert_not_called()

    def test_prefix_failure_enters_handoff_without_later_actions(self):
        calls = []
        backend = SimpleNamespace(tick=lambda **kwargs: None, close=lambda: True,
            read_C=lambda phase: (_ for _ in ()).throw(RuntimeError('C-or-mode-mismatch')),
            safety_handoff=lambda: calls.append('handoff') or dict(userHandoffRequired=True))
        result = R.execute(backend, self.gate)
        self.assertFalse(result['passed'])
        self.assertEqual(result['stopReason'], 'evidence-or-command-failed')
        self.assertEqual(result['consumedRequests'], 0)
        self.assertEqual(calls, ['handoff'])

    def test_safety_quit_timeout_is_consumed_and_never_retried(self):
        backend = R.BatchMac.__new__(R.BatchMac)
        backend.gate = self.gate
        backend.now = lambda: (100, 100)
        backend.safety_deadline = None
        backend.helper_loss_started = None
        backend.journal = self.gate.journal
        backend.read_C = lambda phase: ([], {})
        with patch.object(G, 'process_has_exited', return_value=False), \
             patch.object(R.subprocess, 'run', side_effect=R.subprocess.TimeoutExpired('fixture', 10)) as run:
            first = backend.safety_handoff()
            second = backend.safety_handoff()
        self.assertTrue(first['normalQuitRequested'])
        self.assertFalse(second['normalQuitRequested'])
        self.assertTrue(first['userHandoffRequired'])
        self.assertEqual(run.call_count, 1)
        self.assertTrue(self.gate.stopped)


class IndependentWakeObservationTests(unittest.TestCase):
    def test_wake_reuses_visual_window_for_bound_helper_and_records_only_safe_fields(self):
        binding = {'pid': 23}
        backend = R.BatchMac.__new__(R.BatchMac)
        backend.gate = SimpleNamespace(roles={'helper': binding})
        backend.report = {}
        events = []
        backend.journal = SimpleNamespace(append=events.append)
        backend.now = lambda: (101, 100)
        backend.visual = lambda message, *, checkpoint: events.append(dict(event=checkpoint))
        reply = dict(sessionState={'applied': {}}, selectedMode='externalOnly', stateMode='externalOnly',
                     requiresExplicitActivation=False, actions=['restore-for-configuration', 'quit'], status='private')
        with patch.object(G, 'sample_helper_resources', side_effect=['first', 'last']) as sample, \
             patch.object(G, 'helper_resource_interval', return_value=dict(observedSeconds=3.0)) as interval:
            backend.confirm_wake_display(reply)
        self.assertEqual([call.args for call in sample.call_args_list], [(binding,), (binding,)])
        interval.assert_called_once_with('first', 'last')
        self.assertEqual([event['event'] for event in events],
                         ['wake-application', 'wake-active', 'wake-helper-resources'])
        self.assertNotIn('status', backend.report['wakeApplication'])
        self.assertEqual(backend.report['wakeHelperResources'], dict(measurementAvailable=True, observedSeconds=3.0))

    def test_missing_resource_sample_keeps_wake_confirmation_and_is_reported(self):
        backend = R.BatchMac.__new__(R.BatchMac)
        backend.gate = SimpleNamespace(roles={'helper': {}})
        backend.report = {}
        events = []
        backend.journal = SimpleNamespace(append=events.append)
        backend.visual = lambda message, *, checkpoint: events.append(dict(event=checkpoint))
        with patch.object(G, 'sample_helper_resources', side_effect=RuntimeError('resource-unavailable')) as sample:
            backend.confirm_wake_display(dict(actions=['unknown-action']))
        sample.assert_called_once()
        self.assertEqual([event['event'] for event in events], ['wake-active', 'wake-helper-resources'])
        self.assertNotIn('wakeApplication', backend.report)
        self.assertEqual(backend.report['wakeHelperResources'],
                         dict(measurementAvailable=False, reason='first-sample-unavailable'))

    def test_confirmed_c_readback_requires_both_snapshots_and_switches_only_after_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = R.BatchMac.__new__(R.BatchMac)
            backend.bundle = Path(directory)
            initial, confirmed = SNAP.snapshot(), adjusted_snapshot()
            hardware = dict(bootSession=FIX.SESSION, registryEntryID=1)
            backend.field = dict(expectedInitialC=initial, expectedC=confirmed, internalHardwareIdentity=hardware)
            backend.gate = SimpleNamespace(confirmed_requests=2)
            backend.tick = lambda **kwargs: None
            inner = initial['displays'][0]
            internal = dict(state={'_0': dict(id=inner['id'], identityUUID=inner['identityUUID'],
                reportedIdentityUUID=inner['identityUUID'], isBuiltIn=True, isActive=True, isOnline=True,
                hardwareIdentity=hardware)})
            def read_with(snapshots):
                values = iter(snapshots)
                backend.witness = lambda command, *args: next(values) if command == '--display-snapshot' else internal
            self.assertEqual(backend.active_C, initial)
            read_with([initial, initial])
            backend.read_C('initial')
            read_with([confirmed, confirmed])
            backend.read_C('confirmed', expected=confirmed)
            read_with([confirmed, initial])
            with self.assertRaisesRegex(RuntimeError, 'c-or-mode-mismatch'):
                backend.read_C('mismatch', expected=confirmed)
            backend.gate.confirmed_requests = 3
            self.assertEqual(backend.active_C, confirmed)
            read_with([confirmed, confirmed])
            backend.read_C('after')

    def test_snapshot_is_retained_before_reapplication_wait_can_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            events = []
            backend = R.BatchMac.__new__(R.BatchMac)
            backend.bundle = root
            backend.gate = SimpleNamespace(power_event={}, wake=1)
            backend.field = dict(scope=R.SCOPE)
            backend.journal = SimpleNamespace(append=events.append)
            backend.now = lambda: (100, 100)
            backend.capture = lambda name: FIX.capture(1000, 200)
            backend.stop_recorder = FIX.evidence
            backend.witness = lambda flag: SNAP.snapshot()
            def blocked(action):
                self.assertEqual(action, 'sleep')
                value = G.D.CLOCK.load_private(root / 'wake-independent.private.json')
                self.assertEqual(value['snapshot'], SNAP.snapshot())
                raise RuntimeError('fixture-reapplication-blocked')
            backend.wait_application = blocked
            with self.assertRaisesRegex(RuntimeError, 'fixture-reapplication-blocked'):
                backend.sleep_and_verify(FIX.capture(100, 100))
            self.assertEqual([event['event'] for event in events],
                             ['independent-wake-read-started', 'independent-wake-read-finished'])
            self.assertEqual(events[-1]['builtIn'], 1)
            self.assertEqual(events[-1]['physical'], 1)


class NativeWitnessTests(unittest.TestCase):
    def setUp(self):
        self.binding = dict(pid=20, uid=os.getuid(), parentPID=11, startSeconds=10,
                            startMicroseconds=1, executable='/candidate with spaces/Extilume')
        self.backend = R.BatchMac.__new__(R.BatchMac)
        self.backend.children = {}
        self.backend.initial_owner_visual_process = None
        self.backend.initial_owner_quit_request = None
        self.backend.initial_owner_quit_worker = None
        self.backend.report = {}
        self.backend.bundle = Path('/candidate with spaces')
        self.roles_checked = []
        self.backend.gate = SimpleNamespace(roles={'owner': dict(pid=11, executable=self.binding['executable'])},
            check_roles=lambda roles: self.roles_checked.append(roles), initial_owner_loss=False)
        self.backend.journal = SimpleNamespace(append=lambda event: None)

    def scan(self, arguments=None, parent=11, identities=None):
        image = self.binding['executable']
        arguments = arguments or image + ' --display-snapshot 198'
        output = f"20 {parent} {os.getuid()} S {arguments}\n"
        with patch.object(R.subprocess, 'run', return_value=SimpleNamespace(stdout=output)), \
             patch.object(self.backend, 'pid_path', return_value=image), \
             patch.object(G, 'read_process_identity', side_effect=identities or [self.binding, self.binding]):
            self.backend.check_processes(None)

    def test_exact_read_only_witness_requires_bound_parent_and_stable_kernel_identity(self):
        self.scan()
        self.assertEqual(self.roles_checked, [('owner',)])

    def test_verified_quit_worker_can_only_spawn_read_only_children(self):
        worker = dict(self.binding, pid=11, parentPID=10)
        self.backend.gate.roles = {'app': dict(worker, pid=10, parentPID=9)}
        self.backend.initial_owner_quit_request = {'verified': True}
        self.backend.initial_owner_quit_worker = worker
        self.scan(identities=[self.binding, worker, self.binding])
        self.assertEqual(self.roles_checked, [('app',)])
        with self.assertRaisesRegex(RuntimeError, 'initial-owner-quit-worker-unbound'):
            self.scan(identities=[self.binding, dict(worker, startSeconds=99)])
        with self.assertRaisesRegex(RuntimeError, 'unexpected-controller'):
            self.scan(worker['executable'] + ' --display-guard /candidate with spaces/state/internal-session 198')

    def test_adopted_helper_witness_still_needs_owner_exit_and_exact_helper(self):
        gate = self.backend.gate
        gate.initial_owner_loss = True
        gate.roles = {'helper': dict(self.binding, pid=11, parentPID=10), 'owner': dict(self.binding, pid=10, parentPID=9)}
        gate.binaries = {'helper': {'sha256': 'fixture'}}
        adopted = dict(gate.roles['helper'], parentPID=1)
        gate.read_process = lambda _: adopted
        gate.check_recovering_helper = lambda: G.RecoveryBatchGate.check_recovering_helper(gate)
        self.backend.report['faultHandoffRequired'] = True
        with patch.object(G.D, 'digest', return_value='fixture'), patch.object(G, 'process_has_exited') as exited:
            exited.return_value = False
            with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
                self.scan()
            exited.return_value = True
            self.scan()
            for change in (dict(parentPID=9), dict(startSeconds=99), dict(executable='/other')):
                gate.read_process = lambda _: dict(adopted, **change)
                with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
                    self.scan()

    def test_cached_role_must_not_hide_same_binary_pid_reuse(self):
        self.backend.gate.roles['helper'] = self.binding
        self.backend.children[self.binding['pid']] = (None, self.binding['executable'])
        with patch.object(G, 'process_has_exited', side_effect=RuntimeError('process-reused-or-changed')):
            with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
                self.scan()

    def test_same_binary_extra_controller_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'unexpected-controller'):
            self.scan(self.binding['executable'] + ' --internal-app-session /state 198')

    def test_witness_from_unbound_parent_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'unexpected-controller'):
            self.scan(parent=99)

    def test_reused_witness_pid_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'native-witness-unbound'):
            self.scan(identities=[self.binding, dict(self.binding, startMicroseconds=2)])

    def test_verified_read_only_witness_can_exit_during_second_read(self):
        self.scan(identities=[self.binding, None])
        self.assertEqual(self.roles_checked, [('owner',)])
        self.assertEqual(self.backend.children, {})

    def test_starting_owner_is_bound_before_native_registration(self):
        self.backend.gate.roles = {'app': dict(pid=11, executable=self.binding['executable'])}
        self.backend.gate.next_action = 1
        self.backend.gate.dispatched_controls = {'start'}
        self.backend.gate.bind = lambda role, value: self.backend.gate.roles.update({role: value})
        args = self.binding['executable'] + ' --internal-app-session /candidate with spaces/state/internal-session 11 198'
        self.scan(args)
        self.assertEqual(self.backend.gate.roles['owner'], self.binding)
        self.assertEqual(self.backend.children[20], (None, self.binding['executable']))

    def test_starting_helper_is_bound_to_expected_owner(self):
        self.backend.gate.next_action = 1
        self.backend.gate.dispatched_controls = {'start'}
        self.backend.gate.bind = lambda role, value: self.backend.gate.roles.update({role: value})
        self.scan(self.binding['executable'] + ' --display-guard /candidate with spaces/state/internal-session 198')
        self.assertEqual(self.backend.gate.roles['helper'], self.binding)

    def test_starting_helper_row_before_owner_is_validated_after_owner(self):
        image = self.binding['executable']
        helper = dict(self.binding, pid=21, parentPID=20)
        witness = dict(self.binding, pid=22, parentPID=21)
        self.backend.gate.roles = {'app': dict(pid=11, executable=image)}
        self.backend.gate.next_action = 1
        self.backend.gate.dispatched_controls = {'start'}
        self.backend.gate.bind = lambda role, value: self.backend.gate.roles.update({role: value})
        output = (f"22 21 {os.getuid()} S {image} --display-snapshot 198\n"
                  f"21 20 {os.getuid()} S {image} --display-guard /candidate with spaces/state/internal-session 198\n"
                  f"20 11 {os.getuid()} S {image} --internal-app-session /candidate with spaces/state/internal-session 11 198\n")
        with patch.object(R.subprocess, 'run', return_value=SimpleNamespace(stdout=output)), \
             patch.object(self.backend, 'pid_path', return_value=image), \
             patch.object(G, 'read_process_identity', side_effect=lambda pid, **_: {20:self.binding,21:helper,22:witness}[pid]):
            self.backend.check_processes(None)
        self.assertEqual(self.backend.gate.roles['owner'], self.binding)
        self.assertEqual(self.backend.gate.roles['helper'], helper)

    def test_helper_published_after_owner_probe_binds_parent_first(self):
        calls = []
        gate = self.backend.gate
        gate.roles = {'app': dict(pid=11, executable=self.binding['executable'])}
        gate.return_to_primary = False
        gate.next_action = 1
        gate.actions = G.ACTIONS
        gate.native_budget_directory = self.backend.bundle
        gate.tick = lambda: None
        def bind(role):
            if role == 'helper':
                self.assertIn('owner', gate.roles)
            calls.append(role)
            gate.roles[role] = dict(pid=20 if role == 'owner' else 21, executable=self.binding['executable'])
        gate.bind_registered_process = bind
        backend = self.backend
        backend.registered_roles = set()
        backend.safety_deadline = None
        backend.last_scan = 0
        backend.events = lambda: []
        backend.now = lambda: (0,0)
        with patch.object(Path, 'exists', side_effect=[False,True]):
            backend.tick()
        self.assertEqual(calls, ['owner','helper'])
        self.assertEqual(backend.registered_roles, {'owner','helper'})

    def test_starting_owner_wrong_path_or_without_start_permit_is_rejected(self):
        args = self.binding['executable'] + ' --internal-app-session /wrong/state 11 198'
        self.backend.gate.roles = {'app': dict(pid=11, executable=self.binding['executable'])}
        self.backend.gate.next_action = 1
        self.backend.gate.dispatched_controls = {'start'}
        with self.assertRaisesRegex(RuntimeError, 'unexpected-controller'):
            self.scan(args)
        self.backend.gate.dispatched_controls.clear()
        args = self.binding['executable'] + ' --internal-app-session /candidate with spaces/state/internal-session 11 198'
        with self.assertRaisesRegex(RuntimeError, 'unexpected-controller'):
            self.scan(args)

    def test_starting_owner_reused_pid_is_rejected(self):
        self.backend.gate.roles = {'app': dict(pid=11, executable=self.binding['executable'])}
        self.backend.gate.next_action = 1
        self.backend.gate.dispatched_controls = {'start'}
        args = self.binding['executable'] + ' --internal-app-session /candidate with spaces/state/internal-session 11 198'
        with self.assertRaisesRegex(RuntimeError, 'native-witness-unbound'):
            self.scan(args, identities=[self.binding, dict(self.binding, startMicroseconds=2)])

    def test_early_bound_roles_cannot_complete_action_without_native_registrations(self):
        self.backend.registered_roles = {'owner'}
        self.backend.tick = lambda: None
        self.backend.wait = lambda: (_ for _ in ()).throw(RuntimeError('still-waiting'))
        self.backend.gate.request_event_start = 0
        self.backend.gate.native_events = [dict(role='controller', stage='disableFinished')]
        self.backend.gate.roles = {role: {} for role in G.ROLES}
        self.backend.gate.control_application = lambda _: dict(sessionState={'applied': {}})
        with self.assertRaisesRegex(RuntimeError, 'still-waiting'):
            self.backend.wait_application('start')

    def test_close_never_terminates_bound_native_roles(self):
        reader = SimpleNamespace()
        self.backend.children = {10: (None, '/candidate/Extilume'), 21: (reader, '/probe')}
        def close(backend):
            self.assertEqual(backend.children, {21: (reader, '/probe')})
            return True
        with patch.object(G.D.Mac, 'close', close):
            self.assertTrue(self.backend.close())


class ProcessExitTests(unittest.TestCase):
    def test_process_reuse_and_unknown_read_fail_closed(self):
        binding = dict(pid=10, uid=os.getuid(), parentPID=9, startSeconds=10,
                       startMicroseconds=1, executable='/fixture')
        info = SimpleNamespace(**dict(binding, status=5))
        with patch.object(G, '_query_process_info', return_value=info):
            self.assertTrue(G.process_has_exited(binding))
            info.startMicroseconds = 2
            with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
                G.process_has_exited(binding)
        with patch.object(G, '_query_process_info', side_effect=RuntimeError('process-info-unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'process-info-unavailable'):
                G.process_has_exited(binding)


class SharedBatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve() / '.local/verification'
        root.mkdir(mode=0o700, parents=True)
        self.bundle = root / 'batch-1/candidate'
        self.bundle.parent.mkdir(mode=0o700)
        self.bundle.mkdir(mode=0o700)
        self.budget = root / 'shared-recovery-budgets' / ('a' * 64)
        self.budget.parent.mkdir(mode=0o700)
        self.budget.mkdir(mode=0o700)
        tools = patch.object(R.subprocess, 'check_output', return_value='fixture')
        tools.start()
        self.addCleanup(tools.stop)
        self.sources = {'Package.swift': 'c' * 64}
        self.matrix = R.shared_matrix(self.budget.name, 'b' * 64, self.sources)
        G.D.save_new(self.bundle / 'manifest.json', {})
        G.D.save_new(self.bundle / R.OWNER_COMPLETE_MAP, {})
        G.D.save_new(self.bundle / 'matrix.json', self.matrix)
        self.files = {R.APP_IMAGE: self.budget.name, 'bin/extilume-probe': 'b' * 64,
                      'matrix.json': G.D.digest(self.bundle / 'matrix.json')}

    def slot(self, branch='F4', batch=1, **changed):
        key = R.slot_id(self.budget.name, branch, batch)
        field = dict(branch=branch, batch=batch, expectedC=SNAP.snapshot(), matrixSHA256=self.files['matrix.json'],
                     internalHardwareIdentity=dict(bootSession=FIX.SESSION, registryEntryID=1))
        field.update(changed)
        manifest = dict(branch=branch, batch=batch, candidate=key, budgetDirectory=str(self.budget),
                        files=self.files, sources=self.sources, scope=R.SHARED_BRANCHES[branch])
        with R.ExitStack() as stack:
            return R.check_shared_slot(self.bundle, manifest, field, stack)

    def claim(self, branch='F4'):
        key = R.slot_id(self.budget.name, branch, 1)
        journal = G.D.Journal(self.budget, key, 'a' * 64)
        journal.close()
        return SimpleNamespace(journal=journal, stable_helper_loss=branch == 'H7-H9',
                               stream=SimpleNamespace(eof=True, connection_error=False, error=None))

    def originals(self, gate, scope):
        files, receipts = R.settlement_files(scope)
        native = gate.journal.path.with_suffix('.native')
        native.mkdir(mode=0o700)
        G.D.save_new(gate.journal.path.with_suffix('.connections.jsonl'), {})
        for name in files:
            if not (self.bundle / name).exists():
                G.D.save_new(self.bundle / name, {})
        for name in receipts:
            G.D.save_new(native / name, {})

    def test_cannot_relocate_budget_or_prepare_outside_verification(self):
        self.claim()
        self.budget = self.bundle.parent / 'shared-recovery-budgets' / self.budget.name
        self.budget.parent.mkdir(mode=0o700)
        self.budget.mkdir(mode=0o700)
        with self.assertRaisesRegex(RuntimeError, 'invalid-shared-budget'):
            self.slot()
        outside = self.bundle.parents[2] / 'outside'
        with self.assertRaisesRegex(RuntimeError, 'invalid-shared-budget'):
            R.prepare_matrix(outside, 'unused', 1)
        with self.assertRaisesRegex(RuntimeError, 'invalid-shared-budget'):
            R.prepare(outside, scope=R.FIRST_SUCCESS_OWNER_SCOPE)
        self.assertFalse(outside.exists())

    def test_missing_journal_with_remaining_debit_blocks_other_branches(self):
        path = self.claim().journal.path
        path.unlink()
        native = path.with_suffix('.native')
        native.mkdir(mode=0o700)
        with self.assertRaisesRegex(RuntimeError, 'shared-slot-history-incomplete'):
            self.slot('F2')
        native.rmdir()
        for ext in ('.connections.jsonl', '.settled.json'):
            orphan = path.with_suffix(ext)
            G.D.save_new(orphan, {})
            with self.subTest(ext=ext), self.assertRaisesRegex(RuntimeError, 'shared-slot-history-incomplete'):
                self.slot('F2')
            orphan.unlink()

    def test_exactly_three_slots_per_executable_branch_and_no_pending_permissions(self):
        rows = self.matrix['branches']
        self.assertEqual(len({key for row in rows.values() for key in row['slots']}), 31)
        self.assertEqual(len(rows['mode-return']['slots']), 1)
        with self.assertRaisesRegex(RuntimeError, 'shared-slot-unbound'):
            self.slot('mode-return', 2)
        self.assertFalse(set(self.matrix['pending']) & set(rows))
        self.assertEqual([sum(row[key] for row in rows.values()) for key in (
            'nativeDisables', 'sleepRequests', 'ownerFaults', 'helperFaults', 'physicalUnplugs', 'primaryReturns')],
            [12, 4, 6, 1, 1, 1])
        for n in (False, True, 0, 4):
            with self.subTest(batch=n), self.assertRaisesRegex(RuntimeError, 'shared-slot-unbound'):
                self.slot(batch=n)
        with self.assertRaisesRegex(RuntimeError, 'shared-slot-history-incomplete'):
            self.slot(batch=2)
        with self.assertRaisesRegex(RuntimeError, 'shared-slot-unbound'):
            self.slot(matrixSHA256='f' * 64)

    def test_other_process_or_failed_prefix_stops_remaining_branches(self):
        with R.ExitStack() as stack:
            fd = os.open(self.budget, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, fd)
            R.fcntl.flock(fd, R.fcntl.LOCK_EX | R.fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, 'shared-batch-busy'):
                self.slot()
        binding = self.slot()
        gate = self.claim()
        self.assertFalse(R.settle_shared_slot(self.bundle, gate, binding, dict(passed=False), {}))
        with self.assertRaisesRegex(RuntimeError, 'shared-batch-stopped'):
            self.slot('S5-pause')
        with self.assertRaisesRegex(RuntimeError, 'shared-slot-used'):
            self.slot()

    def test_verified_cleanup_advances_only_the_next_slot_and_pins_the_environment(self):
        binding = self.slot()
        gate = self.claim()
        result = dict(passed=True, scope=R.INITIAL_OWNER_COMPLETE_SCOPE)
        self.assertFalse(R.settle_shared_slot(self.bundle, gate, binding, result, {}))
        result['firstFaultPermissionsVerified'] = True
        G.D.save_new(self.bundle / 'result.json', result)
        with self.assertRaisesRegex(RuntimeError, 'shared-evidence-incomplete'):
            R.settle_shared_slot(self.bundle, gate, binding, result, {})
        self.originals(gate, result['scope'])
        self.assertTrue(R.settle_shared_slot(self.bundle, gate, binding, result, {}))
        self.assertEqual(self.slot(batch=2), binding)
        native = gate.journal.path.with_suffix('.native')
        for path in (native / 'f4-owner-exit.json', native / 'restoration.json', native / 'f4-stop-evidence.json',
                     gate.journal.path.with_suffix('.connections.jsonl'), self.bundle / 'f4-clock.json'):
            original = path.read_bytes()
            path.write_text('changed')
            with self.subTest(changed=path.name), self.assertRaisesRegex(RuntimeError, 'shared-batch-stopped'):
                self.slot(batch=2)
            path.unlink()
            with self.subTest(missing=path.name), self.assertRaisesRegex(RuntimeError, 'shared-evidence-incomplete'):
                self.slot('F2')
            path.write_bytes(original)
            path.chmod(0o600)
        with self.assertRaisesRegex(RuntimeError, 'shared-slot-history-incomplete'):
            self.slot(batch=3)
        with self.assertRaisesRegex(RuntimeError, 'shared-batch-stopped'):
            self.slot('F1', internalHardwareIdentity=dict(bootSession=FIX.SESSION, registryEntryID=2))
        self.sources['Package.swift'] = 'd' * 64
        with self.assertRaisesRegex(RuntimeError, 'shared-slot-unbound'):
            self.slot(batch=2)
        self.sources['Package.swift'] = 'c' * 64
        record = self.bundle / 'state/internal-session/recovery-record.json'
        record.parent.mkdir(mode=0o700, parents=True)
        G.D.save_new(record, {})
        with self.assertRaisesRegex(RuntimeError, 'shared-internal-responsibility-pending'):
            self.slot(batch=2)
        record.unlink()
        (self.bundle / 'result.json').write_text('{}')
        with self.assertRaisesRegex(RuntimeError, 'shared-batch-stopped'):
            self.slot(batch=2)
        (self.bundle / 'result.json').unlink()
        G.D.save_new(self.bundle / 'result.json', result)
        gate.journal.path.write_text('changed')
        with self.assertRaisesRegex(RuntimeError, 'shared-batch-stopped'):
            self.slot('F2')

    def test_helper_observation_alone_never_releases_next_slot(self):
        binding = self.slot('H7-H9')
        gate = self.claim('H7-H9')
        result = dict(passed=False, faultObservationVerified=True, scope=R.STABLE_HELPER_LOSS_SCOPE)
        self.assertFalse(R.settle_shared_slot(self.bundle, gate, binding, result, dict(completed=True)))
        result.update(firstFaultPermissionsVerified=True, nativeDisableObserved=1,
                      faultSoftwareRestorationVerified=True, faultPhysicalEndpointVerified=False,
                      confirmationOutcome='no-answer')
        self.assertFalse(R.settle_shared_slot(self.bundle, gate, binding, result, dict(completed=True)))
        result.update(faultPhysicalEndpointVerified=True, confirmationOutcome='confirmed')
        self.assertFalse(R.settle_shared_slot(self.bundle, gate, binding, result, {}))
        with self.assertRaisesRegex(RuntimeError, 'shared-batch-stopped'):
            self.slot()
        G.D.save_new(self.bundle / 'result.json', result)
        G.D.save_new(self.bundle / 'helper-loss-exit-result.json', dict(completed=True))
        G.D.save_new(self.bundle / 'handoff-pipe-eof.json', dict(connectionEvidenceComplete=True))
        self.originals(gate, result['scope'])
        self.assertTrue(R.settle_shared_slot(self.bundle, gate, binding, result, dict(completed=True)))
        self.assertFalse(G.D.CLOCK.load_private(self.bundle / 'result.json')['passed'])
        self.assertEqual(self.slot(), binding)
        (self.bundle / 'helper-loss-closeout-complete.json').unlink()
        with self.assertRaisesRegex(RuntimeError, 'shared-evidence-incomplete'):
            self.slot()


class FieldBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bundle = Path(self.temp.name).resolve()
        self.bundle.chmod(0o700)
        names = ['Extilume.app/Contents/MacOS/Extilume', 'bin/extilume-probe', 'source/Package.swift']
        names += ['scripts/' + name for name in R.TOOLS]
        names += ['source/scripts/' + name for name in R.TOOLS]
        for name in names:
            path = self.bundle / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(b'fixture')
            path.chmod(0o600)
        digest = G.D.digest(self.bundle / names[0])
        self.manifest = dict(version=1, scope=R.SCOPE, candidate=str(uuid.uuid4()),
            files={name: digest for name in names}, sources={n[7:]: digest for n in names if n.startswith('source/')},
            macOS=R.platform.mac_ver()[0], architecture=R.platform.machine())
        G.D.save_new(self.bundle / 'manifest.json', self.manifest)
        self.field = dict(approved=True, scope=R.SCOPE, candidate=self.manifest['candidate'],
            manifestSHA256=G.D.digest(self.bundle / 'manifest.json'), probeSHA256=digest,
            macOS=self.manifest['macOS'], architecture=self.manifest['architecture'],
            bootSession=FIX.SESSION, internalHardwareIdentity=dict(bootSession=FIX.SESSION, registryEntryID=1),
            expectedC=SNAP.snapshot(), daily=None, calibrationApplicable=True, lidOpenAndUnlocked=True,
            rescueOperator='user', rescueActions=['normal-quit-once', 'user-takes-over'],
            actions=list(G.ACTIONS), maximumNativeDisableAttempts=2, maximumSleepRequests=1,
            confirmationMethod='local-dialog', normalWakeReadiness=True, records=[
                dict(role='old-1', path=str(self.bundle / 'old-1.json'), sha256=digest),
                dict(role='old-2', path=str(self.bundle / 'old-2.json'), sha256=digest),
                dict(role='daily', path=str(G.D.DEFAULT_STATE_DIRECTORY / 'recovery-record.json'), absent=True,
                     directoryIdentity=dict(device=1, inode=1))])

    def test_complete_bound_field_passes_without_starting_any_process(self):
        with patch.object(R.subprocess, 'Popen', side_effect=AssertionError('no process')):
            R.validate_field(self.bundle, self.manifest, self.field)

    def exit_field(self):
        self.manifest['scope'] = R.EXIT_SCOPE
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
        self.field.update(scope=R.EXIT_SCOPE, manifestSHA256=G.D.digest(self.bundle / 'manifest.json'),
                          actions=list(G.EXIT_ACTIONS), maximumNativeDisableAttempts=1, maximumSleepRequests=0,
                          normalWakeReadiness=False)

    def test_exit_field_requires_exact_separate_scope_and_limits(self):
        self.exit_field()
        with patch.object(R.subprocess, 'Popen', side_effect=AssertionError('no process')):
            R.validate_field(self.bundle, self.manifest, self.field)
            original = copy.deepcopy(self.field)
            for replacement in (dict(scope=R.SCOPE), dict(approved=False), dict(actions=list(G.ACTIONS)),
                                dict(maximumNativeDisableAttempts=2), dict(maximumNativeDisableAttempts=True),
                                dict(maximumSleepRequests=1), dict(maximumSleepRequests=False),
                                dict(normalWakeReadiness=True)):
                with self.subTest(replacement=replacement), self.assertRaises(RuntimeError):
                    R.validate_field(self.bundle, self.manifest, dict(original, **replacement))

    def test_normal_manifest_cannot_authorize_exit_sequence_by_field_edit(self):
        self.field.update(scope=R.EXIT_SCOPE, actions=['start', 'stop'], maximumNativeDisableAttempts=1,
                          maximumSleepRequests=0, normalWakeReadiness=False)
        with self.assertRaisesRegex(RuntimeError, 'field-authorization-required'):
            R.validate_field(self.bundle, self.manifest, self.field)

    def test_wake_complete_requires_one_fault_and_no_normal_stop(self):
        scope = R.WAKE_OWNER_COMPLETE_SCOPE
        self.manifest['scope'] = scope
        for name in (R.OWNER_COMPLETE_TOOL, 'source/' + R.OWNER_COMPLETE_TOOL, R.OWNER_COMPLETE_MAP):
            path = self.bundle / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            G.D.save_new(path, {})
            self.manifest['files'][name] = G.D.digest(path)
        self.manifest['sources'][R.OWNER_COMPLETE_TOOL] = self.manifest['files'][R.OWNER_COMPLETE_TOOL]
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
        field = dict(self.field, scope=scope, manifestSHA256=G.D.digest(self.bundle / 'manifest.json'),
                     maximumWakeOwnerCompleteFaults=1, actions=list(G.ACTIONS[:-1]),
                     rescueActions=list(R.SCOPE_RESCUE_ACTIONS[scope]))
        with patch.object(R, 'validate_owner_complete_site') as validate:
            R.validate_field(self.bundle, self.manifest, field)
            validate.assert_called_once_with(self.bundle, {}, 'F4')
            for change in (dict(maximumWakeOwnerCompleteFaults=True), dict(maximumWakeOwnerCompleteFaults=2),
                           dict(maximumWakeRestorationOwnerFaults=1), dict(maximumSleepRequests=2),
                           dict(actions=list(G.ACTIONS)), dict(expectedInitialC=SNAP.snapshot())):
                with self.subTest(change=change), self.assertRaises(RuntimeError):
                    R.validate_field(self.bundle, self.manifest, dict(field, **change))
            site = R.validate_field(self.bundle, self.manifest, field)
            (self.bundle / R.OWNER_COMPLETE_MAP).write_text('{"changed":true}')
            self.assertEqual(site, {})
            with self.assertRaisesRegex(RuntimeError, 'owner-complete-map-changed'):
                R.frozen_owner_site(self.bundle / R.OWNER_COMPLETE_MAP, self.manifest)

    def test_observer_check_must_complete_before_a_field_gate_exists(self):
        for outcome, reason in ((subprocess.TimeoutExpired('fixture', 8), 'timeout'),
                                (SimpleNamespace(returncode=1), 'failed')):
            with patch.object(R, 'load_owner_complete_debugger'), \
                 patch.object(R.subprocess, 'Popen') as spawn, \
                 patch.object(R.subprocess, 'run', side_effect=[outcome]) as run, \
                 patch.object(G, 'RecoveryBatchGate', side_effect=AssertionError('no quota')), \
                 self.assertRaisesRegex(RuntimeError, 'owner-complete-check-' + reason):
                child = spawn.return_value.__enter__.return_value
                child.poll.return_value = None
                child.stdout.fileno.return_value, child.stdin.fileno.return_value = 3, 4
                R.preflight_owner_debugger(self.bundle, 'a'*64, 'b'*64)
            self.assertEqual(run.call_args.kwargs['timeout'], 8)
            self.assertEqual(run.call_args.kwargs['pass_fds'], (3, 4))
            self.assertEqual(spawn.call_args.args[0], [str(self.bundle / R.APP_IMAGE), '--batch-observer-check'])
            child.kill.assert_called_once_with()

    def test_applied_owner_permissions_are_disjoint_and_exact(self):
        self.exit_field()
        for scope in R.APPLIED_OWNER_PHASES:
            self.manifest['scope'] = scope
            (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
            field = dict(self.field, scope=scope, manifestSHA256=G.D.digest(self.bundle / 'manifest.json'),
                         actions=['start', 'lose-owner'], maximumAppliedOwnerFaults=1,
                         rescueActions=list(R.SCOPE_RESCUE_ACTIONS[scope]))
            R.validate_field(self.bundle, self.manifest, field)
            for change in (dict(maximumAppliedOwnerFaults=True), dict(maximumAppliedOwnerFaults=2),
                           dict(maximumInitialOwnerFaults=1), dict(maximumSleepRequests=1),
                           dict(actions=['start', 'lose-helper']), dict(maximumNativeDisableAttempts=2)):
                with self.subTest(scope=scope, change=change), self.assertRaises(RuntimeError):
                    R.validate_field(self.bundle, self.manifest, dict(field, **change))

    def test_helper_loss_requires_separate_scope_and_exact_consumption_limit(self):
        self.exit_field()
        fault_fields = dict(maximumHelperFaults=1, actions=['start', 'lose-helper'],
                           rescueActions=['normal-quit-once-before-fault', 'user-takes-over'])
        with self.assertRaises(RuntimeError):
            R.validate_field(self.bundle, self.manifest, dict(self.field, **fault_fields))
        self.manifest['scope'] = R.STABLE_HELPER_LOSS_SCOPE
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
        field = dict(self.field, **fault_fields, scope=R.STABLE_HELPER_LOSS_SCOPE,
                     manifestSHA256=G.D.digest(self.bundle / 'manifest.json'))
        R.validate_field(self.bundle, self.manifest, field)
        for invalid in (0, 2, True, None):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                R.validate_field(self.bundle, self.manifest, dict(field, maximumHelperFaults=invalid))

    def test_physical_unplug_binds_one_unplug_and_zero_sleep_to_own_scope(self):
        self.exit_field()
        self.manifest['scope'] = R.PHYSICAL_UNPLUG_SCOPE
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
        field = dict(self.field, scope=R.PHYSICAL_UNPLUG_SCOPE, actions=['start', 'observe-unplug', R.UNPLUG_EXIT_ACTION],
                     manifestSHA256=G.D.digest(self.bundle / 'manifest.json'), maximumPhysicalUnplugs=1,
                     rescueActions=['normal-quit-once-before-fault', 'verified-quit-once-after-reconnect', 'user-takes-over'])
        R.validate_field(self.bundle, self.manifest, field)
        for change in (dict(maximumPhysicalUnplugs=2), dict(maximumPhysicalUnplugs=True), dict(maximumSleepRequests=1),
                       dict(maximumHelperFaults=1), dict(actions=['start', 'stop']),
                       dict(rescueActions=['normal-quit-once-before-fault', 'user-takes-over'])):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                R.validate_field(self.bundle, self.manifest, dict(field, **change))

    def test_initial_owner_fault_scope_permits_one_fault_and_no_native_disable(self):
        self.exit_field()
        scope = R.INITIAL_OWNER_LOSS_SCOPE
        self.manifest['scope'] = scope
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
        field = dict(self.field, scope=scope, manifestSHA256=G.D.digest(self.bundle / 'manifest.json'),
                     actions=['start'], maximumNativeDisableAttempts=0, maximumInitialOwnerFaults=1,
                     rescueActions=list(R.SCOPE_RESCUE_ACTIONS[scope]))
        R.validate_field(self.bundle, self.manifest, field)
        for change in (dict(approved=False), dict(maximumNativeDisableAttempts=1), dict(maximumSleepRequests=1),
                       dict(maximumInitialOwnerFaults=2), dict(maximumInitialOwnerFaults=True),
                       dict(maximumPhysicalUnplugs=1), dict(actions=['start', 'stop']),
                       dict(rescueActions=['normal-quit-once-before-fault', 'user-takes-over'])):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                R.validate_field(self.bundle, self.manifest, dict(field, **change))

    def confirmed_c_field(self, direct=False):
        scope = R.CONFIRMED_C_EXIT_SCOPE if direct else R.CONFIRMED_C_SLEEP_SCOPE
        self.manifest['scope'] = scope
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
        self.field.update(scope=scope, manifestSHA256=G.D.digest(self.bundle / 'manifest.json'),
                          expectedInitialC=SNAP.snapshot(), expectedC=adjusted_snapshot(),
                          actions=list(G.CONFIRMED_C_EXIT_ACTIONS if direct else G.ACTIONS),
                          maximumNativeDisableAttempts=1 if direct else 2,
                          maximumSleepRequests=0 if direct else 1, normalWakeReadiness=not direct)

    def test_confirmed_c_scopes_bind_distinct_layout_and_exact_limits(self):
        for direct in (False, True):
            with self.subTest(direct=direct):
                self.confirmed_c_field(direct)
                with patch.object(R.subprocess, 'Popen', side_effect=AssertionError('no process')):
                    R.validate_field(self.bundle, self.manifest, self.field)
                    for replacement in (dict(confirmationMethod='machine-evidence'),
                                        dict(actions=list(G.ACTIONS if direct else G.CONFIRMED_C_EXIT_ACTIONS)),
                                        dict(maximumNativeDisableAttempts=2 if direct else 1),
                                        dict(maximumSleepRequests=1 if direct else 0),
                                        dict(normalWakeReadiness=direct)):
                        with self.subTest(replacement=replacement), self.assertRaises(RuntimeError):
                            R.validate_field(self.bundle, self.manifest, dict(self.field, **replacement))

    def test_confirmed_c_rejects_missing_same_or_changed_display_properties(self):
        for direct in (False, True):
            self.confirmed_c_field(direct)
            for change in ('missing', 'same', 'identity', 'mode', 'rotation', 'initial-main'):
                field = copy.deepcopy(self.field)
                if change == 'missing':
                    del field['expectedInitialC']
                elif change == 'same':
                    field['expectedC'] = copy.deepcopy(field['expectedInitialC'])
                elif change == 'identity':
                    field['expectedC']['displays'][1]['identityUUID'] = str(uuid.uuid4())
                elif change == 'mode':
                    field['expectedC']['displays'][1]['mode']['width'] += 1
                elif change == 'rotation':
                    field['expectedC']['displays'][1]['rotation'] = 90
                else:
                    field['expectedInitialC']['displays'][0]['isMain'] = False
                    field['expectedInitialC']['displays'][1]['isMain'] = True
                with self.subTest(direct=direct, change=change), self.assertRaises(RuntimeError):
                    R.validate_field(self.bundle, self.manifest, field)

    def test_observed_c_requires_its_own_scope_and_only_freezes_initial_c(self):
        self.confirmed_c_field()
        with self.assertRaisesRegex(RuntimeError, 'distinct-confirmed-c-required'):
            R.validate_field(self.bundle, self.manifest, dict(self.field, expectedC=SNAP.snapshot()))
        self.manifest['scope'] = R.OBSERVED_C_SLEEP_SCOPE
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
        self.field.update(scope=R.OBSERVED_C_SLEEP_SCOPE, manifestSHA256=G.D.digest(self.bundle / 'manifest.json'),
                          expectedC=None)
        R.validate_field(self.bundle, self.manifest, self.field)
        with self.assertRaisesRegex(RuntimeError, 'observed-c-field-required'):
            R.validate_field(self.bundle, self.manifest, dict(self.field, expectedC=adjusted_snapshot()))

    def test_observed_arrangement_can_only_change_external_origin(self):
        initial = SNAP.snapshot()
        shifted = adjusted_snapshot()
        R.validate_new_layout(initial, shifted)
        with self.assertRaisesRegex(RuntimeError, 'distinct-confirmed-c-required'):
            R.validate_new_layout(initial, initial)
        shifted['displays'][1]['mode']['width'] += 1
        with self.assertRaisesRegex(RuntimeError, 'confirmed-c-identity-or-mode-changed'):
            R.validate_new_layout(initial, shifted)

    def test_old_scopes_reject_expected_initial_c(self):
        for scope in (R.SCOPE, R.EXIT_SCOPE, R.UNATTENDED_EXIT_SCOPE):
            if scope != R.SCOPE:
                self.exit_field()
                if scope == R.UNATTENDED_EXIT_SCOPE:
                    self.manifest['scope'] = scope
                    (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
                    self.field.update(scope=scope, confirmationMethod='machine-evidence',
                                      manifestSHA256=G.D.digest(self.bundle / 'manifest.json'))
            with self.subTest(scope=scope), self.assertRaises(RuntimeError):
                R.validate_field(self.bundle, self.manifest, dict(self.field, expectedInitialC=SNAP.snapshot()))

    def test_unattended_scope_requires_machine_method_and_exact_exit_limits(self):
        self.exit_field()
        self.manifest['scope'] = R.UNATTENDED_EXIT_SCOPE
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))
        self.field.update(scope=R.UNATTENDED_EXIT_SCOPE, confirmationMethod='machine-evidence',
                          manifestSHA256=G.D.digest(self.bundle / 'manifest.json'))
        R.validate_field(self.bundle, self.manifest, self.field)
        for replacement in (dict(confirmationMethod='local-dialog'), dict(actions=list(G.ACTIONS)),
                            dict(maximumNativeDisableAttempts=2), dict(maximumSleepRequests=1),
                            dict(normalWakeReadiness=True), dict(scope=R.EXIT_SCOPE)):
            with self.subTest(replacement=replacement), self.assertRaises(RuntimeError):
                R.validate_field(self.bundle, self.manifest, dict(self.field, **replacement))
        self.exit_field()
        with self.assertRaises(RuntimeError):
            R.validate_field(self.bundle, self.manifest, dict(self.field, confirmationMethod='machine-evidence'))

    def test_unapproved_field_stays_unapproved(self):
        self.field['approved'] = False
        with self.assertRaisesRegex(RuntimeError, 'field-authorization-required'):
            R.validate_field(self.bundle, self.manifest, self.field)

    def test_expanded_sleep_quota_is_rejected(self):
        self.field['maximumSleepRequests'] = 2
        with self.assertRaisesRegex(RuntimeError, 'field-handoff-or-limits-missing'):
            R.validate_field(self.bundle, self.manifest, self.field)

    def test_missing_or_false_normal_readiness_is_rejected(self):
        for value in (None, False):
            with self.subTest(value=value):
                if value is None:
                    self.field.pop('normalWakeReadiness', None)
                else:
                    self.field['normalWakeReadiness'] = value
                with self.assertRaisesRegex(RuntimeError, 'field-handoff-or-limits-missing'):
                    R.validate_field(self.bundle, self.manifest, self.field)

    def test_changed_frozen_tool_is_rejected(self):
        (self.bundle / 'scripts/recovery-batch-gate.py').write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'frozen-tool-changed'):
            R.validate_field(self.bundle, self.manifest, self.field)

    def test_symlinked_frozen_tool_is_rejected(self):
        path = self.bundle / 'scripts/recovery-batch-gate.py'
        path.unlink()
        path.symlink_to(self.bundle / 'source/Package.swift')
        with self.assertRaisesRegex(RuntimeError, 'frozen-tool-changed'):
            R.validate_field(self.bundle, self.manifest, self.field)


if __name__ == '__main__':
    unittest.main()
