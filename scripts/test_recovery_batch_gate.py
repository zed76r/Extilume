import copy
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
import tempfile
import unittest
import uuid

spec = importlib.util.spec_from_file_location('gate', Path(__file__).with_name('recovery-batch-gate.py'))
G = importlib.util.module_from_spec(spec)
spec.loader.exec_module(G)


class StableHelperLossTests(unittest.TestCase):
    def setUp(self):
        self.expected = G.D.load_tool('test_diagnose_recovery_baseline').snapshot()
        self.inner, self.external = self.expected['displays']
        self.hardware = dict(bootSession=str(uuid.uuid4()), registryEntryID=1)
        self.record = dict(session=str(uuid.uuid4()), generation=1, phase='owned',
                           sourceUnresolved=False, layoutPending=True,
                           baseline=dict(main=self.inner['identityUUID'], origins=[
                               self.inner['identityUUID'], dict(x=0, y=0),
                               self.external['identityUUID'], dict(x=1728, y=0)]),
                           applied=dict(main=self.external['identityUUID'], origins=[
                               self.external['identityUUID'], dict(x=0, y=0)]),
                           internalDisplay=dict(identity=self.inner['identityUUID'], baseline=True,
                                                applied=False, pending=True, hardwareIdentity=self.hardware))
        self.restored = copy.deepcopy(self.record)
        self.restored.update(phase='restored', layoutPending=False)
        self.restored['internalDisplay']['pending'] = False
        self.snapshot = dict(displays=[dict(self.external, originX=0, isMain=True)])
        self.state = dict(id=self.inner['id'], identityUUID=self.inner['identityUUID'],
                          reportedIdentityUUID=self.inner['identityUUID'], isBuiltIn=True,
                          isOnline=True, isActive=False, hardwareIdentity=self.hardware)
        self.reply = dict(state={'_0': self.state})

    def test_record_accepts_bound_owner_and_restored_without_guard_proof(self):
        self.assertTrue(G.stable_helper_loss_record(self.expected, self.hardware, self.record))
        self.assertTrue(G.stable_helper_loss_record(self.expected, self.hardware, self.restored,
                                                    owned_record=self.record))

    def test_record_rejects_wrong_responsibility_or_minted_guard_proof(self):
        for mutate in ('session', 'generation', 'hardware', 'pending', 'guard', 'invalid-guard'):
            record = copy.deepcopy(self.restored)
            if mutate == 'session': record['session'] = str(uuid.uuid4())
            if mutate == 'generation': record['generation'] += 1
            if mutate == 'hardware': record['internalDisplay']['hardwareIdentity']['registryEntryID'] += 1
            if mutate == 'pending': record['internalDisplay']['pending'] = True
            if mutate == 'guard': record['independentGuardVerified'] = True
            if mutate == 'invalid-guard': record['independentGuardVerified'] = False
            with self.subTest(mutate=mutate), self.assertRaises(RuntimeError):
                G.stable_helper_loss_record(self.expected, self.hardware, record, owned_record=self.record)
        owner = copy.deepcopy(self.record)
        owner['internalDisplay']['pending'] = False
        with self.assertRaises(RuntimeError):
            G.stable_helper_loss_record(self.expected, self.hardware, owner)
        for owner in (dict(self.record, applied=None), dict(self.record, layoutPending=False)):
            with self.assertRaises(RuntimeError):
                G.stable_helper_loss_record(self.expected, self.hardware, owner)

    def test_displays_accept_bound_disabled_internal_and_external_main(self):
        self.assertTrue(G.stable_helper_loss_displays(self.expected, self.hardware, self.snapshot, self.reply))
        visible = dict(self.inner, isActive=False)
        self.assertTrue(G.stable_helper_loss_displays(self.expected, self.hardware,
                                                     dict(displays=[visible, *self.snapshot['displays']]), self.reply))

    def test_zero_reported_uuid_requires_absent_offline_original_panel(self):
        state = dict(self.state, isOnline=False, reportedIdentityUUID=str(uuid.UUID(int=0)))
        def check(snapshot, **changes):
            return G.stable_helper_loss_displays(self.expected, self.hardware, snapshot,
                                                 dict(state={'_0': dict(state, **changes)}))
        self.assertTrue(check(self.snapshot))
        for change in (dict(isOnline=True), dict(isActive=True), dict(id=99),
                       dict(identityUUID=str(uuid.uuid4())), dict(hardwareIdentity=dict(self.hardware, registryEntryID=2)),
                       dict(hardwareIdentity=dict(self.hardware, bootSession=str(uuid.uuid4())))):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                check(self.snapshot, **change)
        with self.assertRaises(RuntimeError):
            check(dict(displays=[dict(self.inner, isActive=False, isOnline=False,
                                      identityUUID=state['reportedIdentityUUID']), *self.snapshot['displays']]))

    def test_displays_reject_mismatch_and_enabled_internal(self):
        for mutate in ('external', 'mode', 'origin', 'active', 'hardware', 'identity'):
            snapshot, reply = copy.deepcopy(self.snapshot), copy.deepcopy(self.reply)
            external, state = snapshot['displays'][0], reply['state']['_0']
            if mutate == 'external': external['identityUUID'] = str(uuid.uuid4())
            if mutate == 'mode': external['mode']['width'] += 1
            if mutate == 'origin': external['originX'] = 1
            if mutate == 'active': state['isActive'] = True
            if mutate == 'hardware': state['hardwareIdentity']['registryEntryID'] += 1
            if mutate == 'identity': state['identityUUID'] = str(uuid.uuid4())
            with self.subTest(mutate=mutate), self.assertRaises(RuntimeError):
                G.stable_helper_loss_displays(self.expected, self.hardware, snapshot, reply)

    def test_offline_internal_cannot_be_active_with_nonzero_reported_identity(self):
        state = dict(self.state, isOnline=False, isActive=True)
        with self.assertRaisesRegex(RuntimeError, 'invalid-helper-loss-displays'):
            G.stable_helper_loss_displays(self.expected, self.hardware, self.snapshot,
                                         dict(state={'_0': state}))


class OwnerNativeStopTests(unittest.TestCase):
    def setUp(self):
        expected = G.D.load_tool('test_diagnose_recovery_baseline').snapshot()
        inner, external = expected['displays']
        hardware = dict(bootSession=str(uuid.uuid4()), registryEntryID=1)
        digest = 'a' * 64
        self.site = dict(appSHA256=digest, arm64ImageUUID=str(uuid.uuid4()), nativeImageUUID=str(uuid.uuid4()),
                         nativeBodyOffset=0x19C9A8, nativeInstruction=0x6DB923E9,
                         nativeEntryOffset=0x166BBC, f1DispatchInstruction=0xD63F0100,
                         f4DispatchInstruction=0xD63F0120,
                         callerOffsets=dict(F1=0x5D6F4, F4=0x5B6E4))
        record = dict(version=3, session=str(uuid.uuid4()), generation=1, phase='applying',
                      sourceUnresolved=False, layoutPending=True,
                      baseline=dict(main=inner['identityUUID'], origins=[
                          inner['identityUUID'], dict(x=0, y=0), external['identityUUID'], dict(x=1728, y=0)]),
                      applied=dict(main=external['identityUUID'], origins=[
                          inner['identityUUID'], dict(x=-1728, y=0), external['identityUUID'], dict(x=0, y=0)]),
                      internalDisplay=dict(identity=inner['identityUUID'], baseline=True, applied=False,
                                           pending=True, hardwareIdentity=hardware))
        processes = {}
        for index, role in enumerate(G.ROLES):
            processes[role] = dict(pid=111 + index, uid=os.getuid(), parentPID=110 + index,
                                   startSeconds=10, startMicroseconds=index, executable='/test/Extilume')
        stop = dict(processUniqueID=1, stopID=4, threadID=7, breakpointID=1, locationID=1,
                    owner=processes['owner'], bootSession=hardware['bootSession'], session=record['session'],
                    generation=1, hardwareBreakpoint=True, bodyImageUUID=self.site['nativeImageUUID'],
                    bodyOffset=self.site['nativeBodyOffset'], instruction=self.site['nativeInstruction'],
                    callerImageUUID=self.site['arm64ImageUUID'], callerOffset=self.site['callerOffsets']['F4'],
                    unwoundCallerOffset=self.site['callerOffsets']['F4'])
        dispatch = dict(processUniqueID=1, stopID=2, threadID=7, breakpointID=2, hardwareBreakpoint=True,
                        owner=processes['owner'], bootSession=hardware['bootSession'],
                        session=record['session'], generation=record['generation'],
                        imageUUID=self.site['arm64ImageUUID'], offset=self.site['callerOffsets']['F4'] - 4,
                        instruction=self.site['f4DispatchInstruction'], destinationImageUUID=self.site['nativeImageUUID'],
                        destinationOffset=self.site['nativeEntryOffset'])
        self.evidence = dict(branch='F4', appSHA256=digest, processes=processes, recordAtStop=record,
                             expectedC=expected, internalHardwareIdentity=hardware, firstStop=stop,
                             checkedStop=copy.deepcopy(stop), dispatchStop=dispatch)

    def test_accepts_exact_native_stop_and_original_first_disable(self):
        self.assertEqual(G.owner_native_stop(self.evidence, self.site),
                         dict(stopVerified=True, branch='F4', hardwareAcceptance=False))

    def test_rejects_stale_stop_wrong_context_and_wrong_images(self):
        for changes in (
            dict(stopID=5), dict(threadID=8), dict(hardwareBreakpoint=False),
            dict(callerOffset=self.site['callerOffsets']['F1'], unwoundCallerOffset=self.site['callerOffsets']['F1']),
            dict(unwoundCallerOffset=self.site['callerOffsets']['F1']),
            dict(bodyOffset=self.site['nativeBodyOffset'] - 4), dict(instruction=0),
            dict(bodyImageUUID=str(uuid.uuid4())), dict(callerImageUUID=str(uuid.uuid4())),
            dict(session=str(uuid.uuid4())), dict(generation=2), dict(bootSession=str(uuid.uuid4())),
        ):
            example = copy.deepcopy(self.evidence)
            example['checkedStop'].update(changes)
            if not changes.keys() & {'stopID', 'threadID'}:
                example['firstStop'].update(changes)
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                G.owner_native_stop(example, self.site)
        self.evidence['processes']['helper']['parentPID'] = self.evidence['processes']['app']['pid']
        with self.assertRaises(RuntimeError):
            G.owner_native_stop(self.evidence, self.site)

    def test_f4_requires_earlier_dispatch_stop_on_same_thread_and_exact_native_destination(self):
        for changes in (
            dict(stopID=4), dict(processUniqueID=2), dict(threadID=8), dict(breakpointID=1),
            dict(generation=2), dict(destinationOffset=self.site['nativeEntryOffset']+4),
            dict(destinationImageUUID=self.site['arm64ImageUUID']), dict(offset=self.site['callerOffsets']['F4']),
            dict(instruction=0), dict(hardwareBreakpoint=False), dict(session=str(uuid.uuid4())),
        ):
            example = copy.deepcopy(self.evidence)
            example['dispatchStop'].update(changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, 'owner-stop-dispatch-unbound'):
                G.owner_native_stop(example, self.site)

    def test_f1_requires_same_post_wake_responsibility_in_restoring(self):
        example = self.evidence
        example['branch'] = 'F1'
        record = example['recordAtStop']
        record.update(phase='restoring', generation=2)
        record['applied']['origins'] = record['applied']['origins'][2:]
        example['recordAfterWake'] = dict(record, phase='owned')
        for name in ('firstStop', 'checkedStop'):
            example[name].update(generation=2, callerOffset=self.site['callerOffsets']['F1'],
                                 unwoundCallerOffset=self.site['callerOffsets']['F1'])
        example['dispatchStop'].update(generation=2, offset=self.site['callerOffsets']['F1'] - 4,
                                       instruction=self.site['f1DispatchInstruction'])
        self.assertTrue(G.owner_native_stop(example, self.site)['stopVerified'])
        dispatch = example['dispatchStop']
        dispatch['instruction'] = self.site['f4DispatchInstruction']
        with self.assertRaisesRegex(RuntimeError, 'owner-stop-dispatch-unbound'):
            G.owner_native_stop(example, self.site)
        dispatch['instruction'] = self.site['f1DispatchInstruction']
        example['recordAtStop'] = dict(record, phase='restored')
        with self.assertRaises(RuntimeError):
            G.owner_native_stop(example, self.site)
        example['recordAtStop'] = dict(record, generation=3)
        with self.assertRaises(RuntimeError):
            G.owner_native_stop(example, self.site)


class PhysicalUnplugEndpointTests(unittest.TestCase):
    def setUp(self):
        expected = G.D.load_tool('test_diagnose_recovery_baseline').snapshot()
        inner, outer = expected['displays']
        hardware = dict(bootSession=str(uuid.uuid4()), registryEntryID=1)
        state = dict(id=inner['id'], identityUUID=inner['identityUUID'], reportedIdentityUUID=inner['identityUUID'],
                     isBuiltIn=True, isOnline=True, hardwareIdentity=hardware)

        def clock(seconds):
            ns = int(seconds * G.D.NS)
            return dict(bootSession=hardware['bootSession'], continuousBeforeNanoseconds=ns,
                        continuousAfterNanoseconds=ns + 1, awakeNanoseconds=ns)

        def observation(start, end, display, inner_active):
            return dict(start=clock(start), end=clock(end), snapshot=dict(displays=[dict(display)]),
                        internal=dict(state={'_0': dict(state, isActive=inner_active)}))

        actions = ('unplug-armed', 'unplug-confirmed', 'reconnect-armed', 'reconnect-confirmed')
        self.evidence = dict(expectedC=expected, internalHardwareIdentity=hardware,
            observations=[observation(100, 101, dict(outer, originX=0, isMain=True), False),
                          observation(104, 105, inner, True), observation(107, 108, inner, True)],
            markers=[dict(type='manual-connection-marker', clock='mach_continuous_time/ns', action=action,
                          continuousNs=second * G.D.NS) for action, second in zip(actions, (102, 106, 110, 114))])

    def test_unplug_fault_window_and_ten_second_budget_include_human_confirmation(self):
        self.assertEqual(G.physical_unplug_endpoint(self.evidence), dict(
            endpointVerified=True, faultEarliestNs=102 * G.D.NS, faultLatestNs=105 * G.D.NS + 1,
            restorationVerifiedByNs=108 * G.D.NS + 1, conservativeElapsedNs=6 * G.D.NS + 1, sleepDeductionNs=0))

    def test_old_readonly_unplug_with_inner_already_enabled_does_not_count(self):
        self.evidence['observations'][0]['internal']['state']['_0']['isActive'] = True
        with self.assertRaisesRegex(RuntimeError, 'invalid-helper-loss-displays'):
            G.physical_unplug_endpoint(self.evidence)

    def test_report_after_replug_or_before_first_absence_does_not_count(self):
        for marker, at in ((1, 104), (2, 108)):
            evidence = copy.deepcopy(self.evidence)
            evidence['markers'][marker]['continuousNs'] = at * G.D.NS
            with self.subTest(marker=marker), self.assertRaisesRegex(RuntimeError, 'unplug-readback-window-invalid'):
                G.physical_unplug_endpoint(evidence)

    def test_external_display_or_different_builtin_hardware_does_not_count(self):
        evidence = copy.deepcopy(self.evidence)
        evidence['observations'][1]['snapshot']['displays'].append(self.evidence['expectedC']['displays'][1])
        with self.assertRaisesRegex(RuntimeError, 'unplug-physical-display-still-present'):
            G.physical_unplug_endpoint(evidence)
        self.evidence['observations'][2]['internal']['state']['_0']['hardwareIdentity'] = dict(
            self.evidence['internalHardwareIdentity'], registryEntryID=2)
        with self.assertRaisesRegex(RuntimeError, 'unplug-internal-proof-unverified'):
            G.physical_unplug_endpoint(self.evidence)

    def test_sleep_changed_boot_and_excess_elapsed_do_not_count(self):
        for case, reason in (('sleep', 'unplug-readback-crossed-sleep'), ('boot', 'unplug-boot-changed'),
                             ('slow', 'unplug-recovery-time-exceeded')):
            evidence = copy.deepcopy(self.evidence)
            _, first, last = evidence['observations']
            if case == 'sleep':
                last['end']['awakeNanoseconds'] -= 1_000
            elif case == 'boot':
                first['start']['bootSession'] = str(uuid.uuid4())
            else:
                evidence['markers'][0]['continuousNs'] -= 4 * G.D.NS
                for edge in ('start', 'end'):
                    for key in ('continuousBeforeNanoseconds', 'continuousAfterNanoseconds', 'awakeNanoseconds'):
                        evidence['observations'][0][edge][key] -= 4 * G.D.NS
            with self.subTest(case=case), self.assertRaisesRegex(RuntimeError, reason):
                G.physical_unplug_endpoint(evidence)


class HelperResourceTests(unittest.TestCase):
    def setUp(self):
        self.binding = dict(pid=42, uid=os.getuid(), parentPID=41, startSeconds=1,
                            startMicroseconds=0, executable='/tmp/helper')
        self.first = dict(binding=self.binding, sampledNs=1_000_000_000, imageUUID='a' * 32,
                          processStart=100, residentBytes=2**20, userTicks=100, systemTicks=50,
                          idleWakeups=10, interruptWakeups=20, timebaseNumer=125, timebaseDenom=3)
        self.last = dict(self.first, sampledNs=3_000_000_000, residentBytes=2 * 2**20,
                         userTicks=24_000_100, systemTicks=50, idleWakeups=16, interruptWakeups=24)

    def test_interval_reports_separate_metrics_without_identity(self):
        self.assertEqual(G.helper_resource_interval(self.first, self.last), dict(
            observedSeconds=2.0, startRssMiB=1.0, endRssMiB=2.0, cpuSeconds=1.0,
            averageSingleCorePercent=50.0, idleWakeups=6, idleWakeupsPerSecond=3.0,
            interruptWakeups=4, interruptWakeupsPerSecond=2.0))

    def test_interval_rejects_changed_identity_nonpositive_duration_and_counter_regression(self):
        for key, value, error in (
            ('binding', dict(self.binding, startSeconds=2), 'resource-identity-changed'),
            ('imageUUID', 'b' * 32, 'resource-identity-changed'),
            ('processStart', 101, 'resource-identity-changed'),
            ('timebaseNumer', 1, 'resource-identity-changed'),
            ('sampledNs', self.first['sampledNs'], 'resource-duration-invalid'),
            ('userTicks', 99, 'resource-counter-regressed'),
            ('interruptWakeups', 19, 'resource-counter-regressed'),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, error):
                G.helper_resource_interval(self.first, dict(self.last, **{key: value}))

    def test_kernel_sample_of_current_process(self):
        binding = G.read_process_identity(os.getpid())
        first = G.sample_helper_resources(binding)
        last = G.sample_helper_resources(binding)
        self.assertEqual(first['binding'], binding)
        self.assertGreater(first['processStart'], 0)
        self.assertGreater(first['residentBytes'], 0)
        self.assertGreater(G.helper_resource_interval(first, last)['observedSeconds'], 0)

    def test_sample_rejects_identity_change_after_kernel_read(self):
        binding = G.read_process_identity(os.getpid())
        changed = dict(binding, startMicroseconds=(binding['startMicroseconds'] + 1) % 1_000_000)
        with patch.object(G, 'read_process_identity', side_effect=[binding, changed]):
            with self.assertRaisesRegex(RuntimeError, 'resource-process-changed'):
                G.sample_helper_resources(binding)


class BatchGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.root.chmod(0o700)
        self.exe = self.root/'fixture'; self.exe.write_bytes(b'fixture')
        self.binaries = {r: dict(executable=str(self.exe), sha256=G.D.digest(self.exe)) for r in G.ROLES}
        self.time = 0
        self.processes = {i: dict(pid=i, uid=os.getuid(), parentPID=i-1, startSeconds=10,
                                 startMicroseconds=1, executable=str(self.exe)) for i in (10, 11, 12)}
        self.candidate = str(uuid.uuid4())
        self.gate = G.RecoveryBatchGate(self.root, self.candidate, 'a'*64, self.binaries,
                                       lambda: self.time, lambda pid: self.processes[pid])
        self.addCleanup(self.gate.close)
        for role,pid in zip(G.ROLES,(10,11,12)): self.gate.bind(role,self.processes[pid])

    def events(self):
        return [json.loads(x) for x in (self.root/(self.candidate+'.jsonl')).read_text().splitlines()]

    def launch_fixture(self):
        self.gate.roles.clear()
        state = self.root/'state'
        state.mkdir(mode=0o700)
        reader, writer = os.pipe()
        process = SimpleNamespace(pid=10, stdout=os.fdopen(reader, 'rb'), fixture_writer=writer)
        def cleanup():
            if process.fixture_writer is not None:
                os.close(process.fixture_writer)
            if self.gate.stream:
                self.gate.stream.thread.join(timeout=1)
            self.gate.close()
            process.stdout.close()
        self.addCleanup(cleanup)
        def spawn(args, **kwargs):
            self.assertEqual(args, [str(self.exe), '--recovery-batch', '--state-directory', str(state)])
            self.assertEqual(kwargs['stdout'], subprocess.PIPE)
            self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)
            self.assertTrue(kwargs['start_new_session'])
            self.assertEqual(Path(kwargs['env']['EXTILUME_RECOVERY_BATCH_DIRECTORY']), self.gate.native_budget_directory)
            self.assertEqual(self.events()[-1]['event'], 'consume-before-application-launch')
            return process
        self.gate.launch_application(state, str(uuid.uuid4()), spawn)
        return process

    def register_fixture(self, role, pid):
        value = {key: self.processes[pid][key] for key in ('pid', 'startSeconds', 'startMicroseconds')}
        G.D.save_new(self.gate.native_budget_directory/(role+'-process.json'), value)

    def test_launch_binds_own_pipe_and_waits_for_native_registration_and_standby(self):
        process = self.launch_fixture()
        self.assertIs(self.gate.application_process, process)
        self.assertEqual(self.gate.roles['app']['pid'], 10)
        self.register_fixture('app', 10)
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            self.assertEqual(args[1:3], ['--control', 'status'])
            self.assertNotIn('--allow-display-write', args)
            return SimpleNamespace(returncode=0, stdout=json.dumps(dict(result='status', sessionState={'waiting': {}},
                selectedMode='externalOnly', stateMode='externalOnly', requiresExplicitActivation=True)).encode())
        self.gate.wait_for_standby(wait=lambda: self.fail('already ready'), run=run)
        self.assertEqual(len(calls), 1)
        self.assertFalse((self.gate.native_budget_directory/'initial-authorized.json').exists())

    def test_native_owner_registration_requires_parent_and_start_identity(self):
        self.launch_fixture()
        self.register_fixture('owner', 11)
        self.gate.bind_registered_process('owner')
        self.register_fixture('helper', 12)
        self.processes[12]['startMicroseconds'] += 1
        with self.assertRaisesRegex(RuntimeError, 'stale-process-registration'):
            self.gate.bind_registered_process('helper')
        self.assertNotIn('helper', self.gate.roles)

    def test_late_registration_must_match_already_bound_owner(self):
        self.launch_fixture()
        self.gate.bind('owner', self.processes[11])
        self.register_fixture('owner', 11)
        self.gate.bind_registered_process('owner')
        self.processes[11]['startMicroseconds'] = 2
        path = self.gate.native_budget_directory / 'owner-process.json'
        path.write_text(json.dumps({k:self.processes[11][k] for k in ('pid','startSeconds','startMicroseconds')}))
        with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
            self.gate.bind_registered_process('owner')

    def test_native_fault_code_is_persisted_before_rejection(self):
        for code in ('guard-access-denied', 'identity-conflict', 'witness-timeout', 'wake-display-set',
                     'wake-external-identity', 'wake-external-inactive', 'wake-external-mode', 'wake-external-layout'):
            with self.subTest(code=code):
                event = dict(type='internal-lifecycle', clock='mach_continuous_time/ns', role='controller',
                             stage='wakeTopologyRejected', continuousNs=0, failureCode=code)
                with self.assertRaisesRegex(RuntimeError, 'native-fault'):
                    self.gate._record_lifecycle(event)
                self.assertEqual(self.events()[-1]['failureCode'], code)

    def test_unknown_native_fault_detail_is_not_persisted(self):
        event = dict(type='internal-lifecycle', clock='mach_continuous_time/ns', role='controller',
                     stage='wakeTopologyRejected', continuousNs=0, failureCode='private-raw-detail')
        with self.assertRaisesRegex(RuntimeError, 'native-fault'):
            self.gate._record_lifecycle(event)
        self.assertEqual(self.events()[-1]['failureCode'], 'unclassified')
        self.assertNotIn('private-raw-detail', json.dumps(self.events()))

    def test_existing_state_blocks_launch_before_spawn(self):
        self.gate.roles.clear()
        state = self.root/'state'
        state.mkdir(mode=0o700)
        (state/'keep').write_text('keep')
        with self.assertRaisesRegex(RuntimeError, 'batch-state-not-empty'):
            self.gate.launch_application(state, str(uuid.uuid4()), lambda *a, **k: self.fail('must not launch'))
        self.assertIsNone(self.gate.application_process)
        self.assertEqual((state/'keep').read_text(), 'keep')

    def test_launch_failure_is_consumed_and_not_retried(self):
        self.gate.roles.clear()
        state = self.root/'state'
        state.mkdir(mode=0o700)
        with self.assertRaises(OSError):
            self.gate.launch_application(state, str(uuid.uuid4()), lambda *a, **k: (_ for _ in ()).throw(OSError()))
        with self.assertRaisesRegex(RuntimeError, 'batch-stopped'):
            self.gate.launch_application(state, str(uuid.uuid4()), lambda *a, **k: self.fail('must not retry'))
        self.assertEqual(sum(x['event']=='consume-before-application-launch' for x in self.events()), 1)

    def test_confirmation_and_quit_use_consumed_action_transport(self):
        calls = []
        for action in G.ACTIONS:
            def send():
                if action == 'confirm-user':
                    self.gate.configuration_visual_at = self.time
                if action not in ('confirm-user', 'stop'):
                    return True
                def run(args, **kwargs):
                    calls.append(args[2])
                    self.assertIn('--allow-display-write', args)
                    return SimpleNamespace(returncode=0, stdout=b'{"result":"accepted"}')
                return self.gate.control_application(action, run)['result'] == 'accepted'
            self.gate.request(action, send, lambda: True)
        self.assertEqual(calls, ['confirm-configuration', 'quit'])

    def dialog_fixture(self, answer=b'normal', wait=False):
        process = SimpleNamespace(returncode=0, stdout=io.BytesIO(answer))
        process.poll = lambda: None if wait else 0
        process.communicate = lambda **kwargs: (answer, None)
        process.terminate = lambda: setattr(process, 'poll', lambda: 0)
        process.wait = lambda **kwargs: 0
        return process

    def test_confirmation_requires_current_human_answer_and_is_once_only(self):
        for action in ('start', 'restore'):
            self.gate.request(action, lambda: True, lambda: True)
        process = self.dialog_fixture()
        self.assertTrue(self.gate.confirm_configuration_visual(spawn=lambda *a, **k: process))
        self.assertTrue(process.stdout.closed)
        self.assertEqual(self.gate.configuration_visual_at, self.time)
        with self.assertRaisesRegex(RuntimeError, 'visual-confirmation-order'):
            self.gate.confirm_configuration_visual(spawn=lambda *a, **k: self.fail('must not repeat'))

    def test_abnormal_confirmation_stops_before_saving_layout(self):
        for action in ('start', 'restore'):
            self.gate.request(action, lambda: True, lambda: True)
        with self.assertRaisesRegex(RuntimeError, 'configuration-not-visually-confirmed'):
            self.gate.confirm_configuration_visual(spawn=lambda *a, **k: self.dialog_fixture(b'abnormal'))
        self.assertIsNone(self.gate.configuration_visual_at)
        with self.assertRaisesRegex(RuntimeError, 'batch-stopped'):
            self.gate.request('confirm-user', lambda: self.fail('must not send'), lambda: True)

    def test_dialog_timeout_reaps_only_dialog_and_never_grants_confirmation(self):
        for action in ('start', 'restore'):
            self.gate.request(action, lambda: True, lambda: True)
        process = self.dialog_fixture(wait=True)
        def wait():
            self.time = self.gate.deadline
        with self.assertRaisesRegex(RuntimeError, 'batch-deadline'):
            self.gate.confirm_configuration_visual(spawn=lambda *a, **k: process, wait=wait)
        self.assertEqual(process.poll(), 0)
        self.assertTrue(process.stdout.closed)
        self.assertIsNone(self.gate.configuration_visual_at)

    def test_quit_reply_allows_app_exit_before_independent_verifier(self):
        for action in G.ACTIONS[:-1]:
            self.gate.request(action, lambda: True, lambda: True)
        def send():
            def run(*args, **kwargs):
                del self.processes[10]
                return SimpleNamespace(returncode=0, stdout=b'{"result":"accepted"}')
            return self.gate.control_application('stop', run)['result'] == 'accepted'
        verified = []
        self.gate.request('stop', send, lambda: verified.append(True) or True)
        self.assertEqual(verified, [True])

    def test_bound_launch_control_confirmation_and_exit_share_one_pipe_and_budget(self):
        process = self.launch_fixture()
        self.register_fixture('app', 10)
        phase = 'standby'
        def emit(stages):
            events = []
            for stage in stages:
                self.time += 1
                event = dict(type='internal-lifecycle', role='controller', clock='mach_continuous_time/ns',
                             continuousNs=self.time, stage=stage, succeeded=True)
                if stage.startswith('disable'):
                    event['operation'] = 'disable'
                events.append(event)
            os.write(process.fixture_writer, b''.join((json.dumps(event)+'\n').encode() for event in events))
            deadline = time.monotonic()+1
            while time.monotonic() < deadline:
                with self.gate.stream.lock:
                    if len(self.gate.stream.pending) >= len(events):
                        return
                time.sleep(.001)
            self.fail('fixture pipe did not drain')
        def run(args, **kwargs):
            if args[2] == 'status':
                if phase == 'standby':
                    reply = dict(result='status', sessionState={'waiting': {}}, selectedMode='externalOnly',
                                 stateMode='externalOnly', requiresExplicitActivation=True)
                else:
                    reply, _ = application_evidence(phase)
                return SimpleNamespace(returncode=0, stdout=json.dumps(reply).encode())
            if phase == 'start':
                for role, pid in (('owner', 11), ('helper', 12)):
                    self.register_fixture(role, pid)
                    self.gate.bind_registered_process(role)
                emit(('disableStarted', 'disableFinished'))
            elif phase == 'restore':
                emit(('restorationStarted', 'restorationVerified', 'pauseVerificationStarted', 'pauseVerificationFinished'))
            elif phase == 'confirm-user':
                emit(('configurationConfirmationStarted', 'configurationConfirmationFinished'))
            elif phase == 'stop':
                self.processes.clear()
                os.close(process.fixture_writer)
                process.fixture_writer = None
                self.gate.stream.thread.join(timeout=1)
            return SimpleNamespace(returncode=0, stdout=b'{"result":"accepted"}')
        self.gate.wait_for_standby(run=run)
        for phase in G.ACTIONS:
            if phase == 'confirm-user':
                self.gate.confirm_configuration_visual(spawn=lambda *a, **k: self.dialog_fixture())
            def send():
                if phase == 'sleep':
                    emit(('sleepRequested', 'systemHasPoweredOn', 'disableStarted', 'disableFinished'))
                    return True
                return self.gate.control_application(phase, run)['result'] == 'accepted'
            def verify():
                if phase == 'stop':
                    return not self.processes and self.gate.stream.eof
                if phase == 'sleep':
                    return self.gate.wake is not None and self.gate.native_disable_count == 2
                return self.gate.verify_application(phase, self.gate.control_application('status', run))
            self.gate.request(phase, send, verify)
        self.assertEqual(self.gate.confirmed_requests, 5)
        self.assertEqual(self.gate.native_disable_count, 2)
        self.assertFalse(self.gate.native_disable_pending)
        self.gate.close()
        self.assertIsNone(self.gate.stream.fd)

    def test_native_budget_is_bound_to_original_window_and_stop_is_durable(self):
        self.gate.roles.clear()
        boot = str(uuid.uuid4())
        environment = self.gate.prepare_native_budget(boot)
        directory = Path(environment['EXTILUME_RECOVERY_BATCH_DIRECTORY'])
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        policy = directory / 'policy.json'
        self.assertEqual(policy.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(policy.read_text()), dict(bootSession=boot, started=0, deadline=180*G.D.NS))
        self.time = 180*G.D.NS
        with self.assertRaisesRegex(RuntimeError, 'batch-deadline'):
            self.gate.tick()
        self.assertTrue((directory/'stopped').exists())

    def test_normal_readiness_policy_is_explicit(self):
        self.gate.normal_wake_readiness = True
        self.gate.roles.clear()
        directory = Path(self.gate.prepare_native_budget(str(uuid.uuid4()))['EXTILUME_RECOVERY_BATCH_DIRECTORY'])
        self.assertIs(json.loads((directory/'policy.json').read_text())['normalWakeReadiness'], True)

    def exit_gate(self, confirmed_c_exit=False):
        gate = G.RecoveryBatchGate(self.root, str(uuid.uuid4()), 'a'*64, self.binaries,
                                   lambda: self.time, lambda pid: self.processes[pid],
                                   exit_only=not confirmed_c_exit, confirmed_c_exit=confirmed_c_exit)
        self.addCleanup(gate.close)
        for role, pid in zip(G.ROLES, (10, 11, 12)):
            gate.bind(role, self.processes[pid])
        return gate

    def test_exit_only_policy_and_sequence(self):
        gate = self.exit_gate()
        self.assertEqual(gate.actions, G.EXIT_ACTIONS)
        roles = gate.roles
        gate.roles = {}
        boot = str(uuid.uuid4())
        directory = Path(gate.prepare_native_budget(boot)['EXTILUME_RECOVERY_BATCH_DIRECTORY'])
        self.assertEqual(json.loads((directory/'policy.json').read_text()),
                         dict(bootSession=boot, started=0, deadline=180*G.D.NS, exitOnly=True))
        gate.roles = roles
        queue = []
        gate.stream = SimpleNamespace(take=lambda: (queue.pop(0) if queue else [], False, None), close=lambda: None)
        reply, events = application_evidence('start')
        self.time = 100
        def start():
            self.time = 200
            queue.append(events)
            return True
        gate.request('start', start, lambda: gate.verify_application('start', reply))
        self.assertEqual(gate.native_disable_count, 1)
        self.assertFalse(gate.native_disable_pending)
        gate.request('stop', lambda: gate.control_application('stop', lambda *a, **k:
                     SimpleNamespace(returncode=0, stdout=b'{"result":"accepted"}'))['result'] == 'accepted', lambda: True)
        self.assertEqual(gate.confirmed_requests, 2)
        self.assertFalse((directory/'wake-authorized.json').exists())

    def test_exit_only_rejects_other_actions_and_power_events(self):
        for action in ('restore', 'confirm-user', 'sleep', 'start'):
            with self.subTest(action=action):
                gate = self.exit_gate()
                gate.request('start', lambda: True, lambda: True)
                with self.assertRaisesRegex(RuntimeError, 'action-order-or-quota'):
                    gate.request(action, lambda: self.fail('must not dispatch'), lambda: True)
                self.assertTrue(gate.stopped)
        for call in ('confirm', 'wake', 'power', 'sleep'):
            with self.subTest(call=call):
                gate = self.exit_gate()
                operations = {'confirm': lambda: gate.confirm_configuration_visual(spawn=lambda *a, **k: self.fail('dialog')),
                              'wake': lambda: gate.observe_wake(0), 'power': lambda: gate.observe_power({}, str(uuid.uuid4())),
                              'sleep': lambda: gate.verify_sleep({}, {}, {}, {}, '')}
                with self.assertRaisesRegex(RuntimeError, 'exit-only-'):
                    operations[call]()
                self.assertTrue(gate.stopped)

    def test_exit_only_rejects_power_stages_and_second_disable(self):
        for stage in ('sleepRequested', 'sleepWaitFinished', 'powerAcknowledged', 'powerAcknowledgementStarted',
                      'powerAcknowledgementFinished', 'systemHasPoweredOn', 'wakeTopologyCheckStarted',
                      'wakeTopologyWaiting', 'wakeTopologyReady', 'wakeTopologyRejected', 'disableStarted'):
            with self.subTest(stage=stage):
                gate = self.exit_gate()
                gate.request('start', lambda: True, lambda: True)
                gate.native_disable_count = 1
                event = dict(type='internal-lifecycle', clock='mach_continuous_time/ns', role='controller',
                             stage=stage, continuousNs=0, operation='disable')
                with self.assertRaisesRegex(RuntimeError, 'exit-only-power-event|native-disable-outside-budget'):
                    gate._record_lifecycle(event)

    def test_exit_only_configuration_is_strict(self):
        for options in (dict(exit_only=1), dict(exit_only=True, normal_wake_readiness=True)):
            with self.subTest(options=options), self.assertRaisesRegex(RuntimeError, 'invalid-exit-only'):
                G.RecoveryBatchGate(self.root, str(uuid.uuid4()), 'a'*64, self.binaries, lambda: self.time, **options)

    def test_confirmed_c_exit_sequence_and_native_policy(self):
        gate = self.exit_gate(confirmed_c_exit=True)
        self.assertTrue(gate.confirmed_c_exit)
        self.assertEqual(gate.actions, G.CONFIRMED_C_EXIT_ACTIONS)
        roles, gate.roles = gate.roles, {}
        directory = Path(gate.prepare_native_budget(str(uuid.uuid4()))['EXTILUME_RECOVERY_BATCH_DIRECTORY'])
        self.assertIs(json.loads((directory/'policy.json').read_text())['exitOnly'], True)
        gate.roles = roles
        for action in ('start', 'restore'):
            gate.request(action, lambda: True, lambda: True)
        def spawn(args, **kwargs):
            self.assertEqual(args[-2], 'new-layout')
            self.assertIn('系统读回已确认约定的新布局 C 生效', args[2])
            return self.dialog_fixture()
        self.assertTrue(gate.confirm_configuration_visual(spawn=spawn, new_layout=True))
        for action in ('confirm-user', 'stop'):
            gate.request(action, lambda: True, lambda: True)
        self.assertEqual(gate.confirmed_requests, 4)
        self.assertFalse((directory/'wake-authorized.json').exists())
        with self.assertRaisesRegex(RuntimeError, 'action-order-or-quota'):
            gate.request('start', lambda: self.fail('must not dispatch'), lambda: True)

    def test_confirmed_c_exit_rejects_power_and_second_disable(self):
        for action in ('start', 'sleep', 'stop'):
            with self.subTest(action=action):
                gate = self.exit_gate(confirmed_c_exit=True)
                gate.request('start', lambda: True, lambda: True)
                with self.assertRaisesRegex(RuntimeError, 'action-order-or-quota'):
                    gate.request(action, lambda: self.fail('must not dispatch'), lambda: True)
        for call in ('wake', 'power', 'sleep', 'stage', 'second-disable'):
            with self.subTest(call=call):
                gate = self.exit_gate(confirmed_c_exit=True)
                gate.request('start', lambda: True, lambda: True)
                gate.native_disable_count = 1
                event = dict(type='internal-lifecycle', clock='mach_continuous_time/ns', role='controller',
                             stage='sleepRequested' if call == 'stage' else 'disableStarted',
                             continuousNs=0, operation='disable')
                operations = {'wake': lambda: gate.observe_wake(0),
                              'power': lambda: gate.observe_power({}, str(uuid.uuid4())),
                              'sleep': lambda: gate.verify_sleep({}, {}, {}, {}, ''),
                              'stage': lambda: gate._record_lifecycle(event),
                              'second-disable': lambda: gate._record_lifecycle(event)}
                with self.assertRaisesRegex(RuntimeError, 'exit-only-power-event|native-disable-outside-budget'):
                    operations[call]()

    def test_confirmed_c_exit_configuration_is_strict(self):
        for options in (dict(confirmed_c_exit=1), dict(confirmed_c_exit=True, exit_only=True),
                        dict(confirmed_c_exit=True, normal_wake_readiness=True)):
            with self.subTest(options=options), self.assertRaisesRegex(RuntimeError, 'invalid-confirmed-c-exit'):
                G.RecoveryBatchGate(self.root, str(uuid.uuid4()), 'a'*64, self.binaries, lambda: self.time, **options)

    def test_normal_readiness_keeps_original_wake_and_absolute_deadline(self):
        self.gate.normal_wake_readiness = True
        for action in G.ACTIONS[:4]: self.gate.request(action, lambda: True, lambda: True)
        self.time = 20*G.D.NS
        self.gate.observe_wake(self.time)
        self.time = 31*G.D.NS
        self.gate.tick()
        self.assertEqual(self.gate.wake, 20*G.D.NS)
        self.assertEqual(self.gate.deadline, 180*G.D.NS)
        self.assertEqual(self.gate.next_action, 4)
        self.time = 180*G.D.NS
        with self.assertRaisesRegex(RuntimeError, 'batch-deadline'):
            self.gate.tick()

    def test_normal_readiness_native_fault_stops_immediately(self):
        self.gate.normal_wake_readiness = True
        queue = self.install_event_queue()
        queue.append(dict(type='internal-lifecycle', clock='mach_continuous_time/ns', role='controller',
                          stage='wakeTopologyRejected', continuousNs=0, failureCode='guard-access-denied'))
        with self.assertRaisesRegex(RuntimeError, 'native-fault'):
            self.gate.tick()
        self.assertTrue(self.gate.stopped)

    def test_native_permits_follow_durable_requests(self):
        roles = dict(self.gate.roles)
        self.gate.roles.clear()
        self.gate.prepare_native_budget(str(uuid.uuid4()))
        self.gate.roles = roles
        directory = self.gate.native_budget_directory
        self.assertFalse((directory/'initial-authorized.json').exists())
        self.assertFalse((directory/'wake-authorized.json').exists())
        for action in G.ACTIONS:
            def send():
                if action in ('start', 'sleep'):
                    name = 'initial-authorized.json' if action == 'start' else 'wake-authorized.json'
                    self.assertEqual(json.loads((directory/name).read_text()), self.gate.requested_at)
                    self.assertEqual(self.events()[-1], dict(event='consume-before-request', action=action))
                return True
            self.gate.request(action, send, lambda: True)

    def test_native_budget_cannot_be_reprepared_or_added_to_running_app(self):
        with self.assertRaisesRegex(RuntimeError, 'native-budget-order'):
            self.gate.prepare_native_budget(str(uuid.uuid4()))
        self.assertIsNone(self.gate.native_budget_directory)

    def test_native_budget_preparation_is_single_use_and_close_stops_native_attempts(self):
        self.gate.roles.clear()
        self.gate.prepare_native_budget(str(uuid.uuid4()))
        directory = self.gate.native_budget_directory
        original = (directory/'policy.json').read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'native-budget-order'):
            self.gate.prepare_native_budget(str(uuid.uuid4()))
        self.gate.close()
        self.assertEqual((directory/'policy.json').read_bytes(), original)
        self.assertTrue((directory/'stopped').exists())

    def test_full_sequence_consumes_before_every_dispatch(self):
        for action in G.ACTIONS:
            def send():
                self.assertEqual(self.events()[-1], dict(event='consume-before-request',action=action))
                return True
            self.gate.request(action,send,lambda:True)
        self.assertEqual([x['action'] for x in self.events() if x['event']=='consume-before-request'],list(G.ACTIONS))

    def test_failed_dispatch_cannot_retry_or_advance(self):
        with self.assertRaisesRegex(RuntimeError,'action-not-accepted'): self.gate.request('start',lambda: False,lambda:True)
        for action in ('start','restore'):
            with self.assertRaisesRegex(RuntimeError,'batch-stopped'):
                self.gate.request(action,lambda: self.fail('must not dispatch'),lambda:True)
        self.assertEqual(sum(x['event']=='consume-before-request' for x in self.events()),1)

    def test_reopening_same_candidate_cannot_reset_budget(self):
        self.gate.close()
        with self.assertRaises(FileExistsError):
            G.RecoveryBatchGate(self.root,self.candidate,'b'*64,self.binaries,lambda:0,lambda _:None)

    def test_reused_pid_is_rejected_before_dispatch(self):
        self.processes[10]['startMicroseconds']=2
        with self.assertRaisesRegex(RuntimeError,'process-reused-or-changed'):
            self.gate.request('start',lambda: self.fail('must not dispatch'),lambda:True)
        self.assertFalse(any(x['event']=='consume-before-request' for x in self.events()))

    def test_binary_replacement_is_rejected(self):
        self.exe.write_bytes(b'replaced')
        with self.assertRaisesRegex(RuntimeError,'candidate-binary-mismatch'):
            self.gate.request('start',lambda: self.fail('must not dispatch'),lambda:True)

    def test_late_result_stops_and_remains_consumed(self):
        def send(): self.time=180*G.D.NS; return True
        with self.assertRaisesRegex(RuntimeError,'batch-deadline'): self.gate.request('start',send,lambda:True)
        self.assertEqual(self.gate.next_action,1)
        self.assertFalse(any(x['event']=='action-confirmed' for x in self.events()))

    def test_invalid_order_and_recursive_dispatch_stop(self):
        def send():
            self.gate.request('restore',lambda: self.fail('nested dispatch'),lambda:True)
            return True
        with self.assertRaisesRegex(RuntimeError,'action-order-or-quota'): self.gate.request('start',send,lambda:True)
        self.assertTrue(self.gate.stopped)

    def test_journal_failure_prevents_dispatch(self):
        def fail(_): raise OSError('fixture')
        self.gate.journal.append=fail
        with self.assertRaises(OSError): self.gate.request('start',lambda: self.fail('must not dispatch'),lambda:True)
        self.assertTrue(self.gate.stopped)
        self.gate.journal.append=lambda _:None

    def test_parent_and_uid_are_in_process_binding(self):
        self.processes[10]['parentPID']=999
        with self.assertRaisesRegex(RuntimeError,'process-reused-or-changed'):
            self.gate.request('start',lambda: self.fail('must not dispatch'),lambda:True)
        value=dict(self.processes[10],uid=os.getuid()+1)
        with self.assertRaisesRegex(RuntimeError,'invalid-process-binding'): G.process_key(value)

    def test_f4_checks_exact_debugserver_only_while_owner_is_traced(self):
        self.gate.initial_owner_complete = True
        tracer = dict(self.processes[11], pid=15, parentPID=os.getpid(), executable=str(self.root/'debugserver'))
        self.processes[15] = tracer.copy()
        self.processes[11]['parentPID'] = 15
        with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
            self.gate.check_roles(('owner',))
        with patch.object(G, '_query_process_info', return_value=SimpleNamespace(flags=2)) as info:
            with self.gate.observe_traced_owner(Path(tracer['executable'])):
                self.gate.check_roles(G.ROLES)
                self.assertEqual(self.gate.roles['owner']['parentPID'], 10)
                for process, field in ((11, 'startMicroseconds'), (15, 'startMicroseconds'), (12, 'parentPID')):
                    with self.subTest(process=process, field=field):
                        self.processes[process][field] += 1
                        with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed|owner-complete-tracer-unbound'):
                            self.gate.check_roles(G.ROLES)
                        self.processes[process][field] -= 1
                info.return_value.flags = 0
                with self.assertRaisesRegex(RuntimeError, 'owner-complete-tracer-unbound'):
                    self.gate.check_roles(('owner',))
        with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
            self.gate.check_roles(('owner',))

    def test_wake_deadline_is_the_earlier_absolute_limit(self):
        for action in G.ACTIONS[:3]: self.gate.request(action,lambda:True,lambda:True)
        self.time=175*G.D.NS
        self.gate.request('sleep',lambda:True,lambda:True)
        self.gate.observe_wake(self.time)
        self.assertEqual(self.gate.deadline,180*G.D.NS)
        self.time=180*G.D.NS
        with self.assertRaisesRegex(RuntimeError,'batch-deadline'):
            self.gate.request('stop',lambda:self.fail('late dispatch'),lambda:True)

    def test_wake_has_ten_seconds_and_cannot_be_reset(self):
        for action in G.ACTIONS[:4]: self.gate.request(action,lambda:True,lambda:True)
        self.time=20*G.D.NS
        self.gate.observe_wake(self.time)
        self.assertEqual(self.gate.deadline,30*G.D.NS)
        with self.assertRaisesRegex(RuntimeError,'invalid-wake-boundary'):self.gate.observe_wake(self.time)
        self.assertTrue(self.gate.stopped)

    def test_slow_confirmation_journal_stops_before_return(self):
        append = self.gate.journal.append
        def slow(event):
            append(event)
            if event['event'] == 'action-confirmed': self.time = 180 * G.D.NS
        self.gate.journal.append = slow
        with self.assertRaisesRegex(RuntimeError, 'batch-deadline'):
            self.gate.request('start', lambda: True, lambda: True)
        self.assertTrue(self.gate.stopped)

    def test_wake_before_sleep_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError,'invalid-wake-boundary'):self.gate.observe_wake(0)

    def test_acceptance_does_not_confirm_completion(self):
        with self.assertRaisesRegex(RuntimeError, 'action-not-confirmed'):
            self.gate.request('start', lambda: True, lambda: False)
        self.assertTrue(any(x['event'] == 'action-accepted' for x in self.events()))
        self.assertFalse(any(x['event'] == 'action-confirmed' for x in self.events()))
        self.assertTrue(self.gate.stopped)

    def test_late_verification_never_confirms(self):
        def verify():
            self.time = 180 * G.D.NS
            return True
        with self.assertRaisesRegex(RuntimeError, 'batch-deadline'):
            self.gate.request('start', lambda: True, verify)
        self.assertFalse(any(x['event'] == 'action-confirmed' for x in self.events()))

    def test_process_change_during_verification_rejects_completion(self):
        def verify():
            self.processes[11]['startMicroseconds'] += 1
            return True
        with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
            self.gate.request('start', lambda: True, verify)
        self.assertFalse(any(x['event'] == 'action-confirmed' for x in self.events()))

    def test_structured_app_and_native_evidence_drive_gate_completion(self):
        self.time = 100
        reply, events = application_evidence('start')
        def verify():
            self.time = 200
            return self.gate.verify_application('start', reply, events)
        self.gate.request('start', lambda: True, verify)
        self.assertEqual(self.events()[-1], dict(event='action-confirmed', action='start'))

    def test_missing_verifier_stops_before_dispatch(self):
        with self.assertRaisesRegex(RuntimeError, 'missing-action-adapter'):
            self.gate.request('start', lambda: self.fail('must not dispatch'), None)
        self.assertFalse(any(x['event'] == 'consume-before-request' for x in self.events()))

    def test_caught_completion_failure_cannot_be_overridden(self):
        def verify():
            try: self.gate.verify_application('start', dict(result='accepted'), [])
            except RuntimeError: pass
            return True
        with self.assertRaisesRegex(RuntimeError, 'batch-stopped'):
            self.gate.request('start', lambda: True, verify)
        self.assertFalse(any(x['event'] == 'action-confirmed' for x in self.events()))

    def test_failed_completion_close_retains_consumption_and_role_bindings(self):
        with self.assertRaisesRegex(RuntimeError, 'action-not-confirmed'):
            self.gate.request('start', lambda: True, lambda: False)
        self.gate.close()
        end = self.events()[-1]
        self.assertEqual(end['consumed'], 1)
        self.assertEqual(end['confirmed'], 0)
        self.assertEqual(end['unconfirmedAction'], 'start')
        self.assertEqual(set(self.gate.roles), set(G.ROLES))
        self.assertEqual(end['controllerCleanup'], 'requires-bound-safety-handoff')

    def test_bound_control_adapter_dispatches_once_then_reads_status(self):
        calls = []
        reply, events = application_evidence('start')
        self.time = 100
        def run(args, **kwargs):
            calls.append(args)
            self.assertEqual(args[0], str(self.exe))
            self.assertEqual(args[-2:], ['--target-process', '10:10:1'])
            self.assertLessEqual(kwargs['timeout'], 10)
            self.assertTrue(kwargs['capture_output'])
            if args[2] == 'status':
                self.assertNotIn('--allow-display-write', args)
                return subprocess.CompletedProcess(args, 0, json.dumps(reply).encode())
            self.assertEqual(args[2:4], ['apply-externalOnly', '--allow-display-write'])
            return subprocess.CompletedProcess(args, 0, b'{"result":"accepted"}')
        def verify():
            self.time = 200
            return self.gate.verify_application('start', self.gate.control_application('status', run), events)
        self.gate.request('start', lambda: self.gate.control_application('start', run)['result'] == 'accepted', verify)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.gate.confirmed_requests, 1)

    def test_bound_control_cannot_run_outside_consumed_request(self):
        with self.assertRaisesRegex(RuntimeError, 'control-outside-request'):
            self.gate.control_application('start', lambda *a, **k: self.fail('must not dispatch'))

    def test_control_timeout_is_unconfirmed_and_never_retried(self):
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            raise subprocess.TimeoutExpired(args, 1, output=b'PRIVATE_OUTPUT', stderr=b'PRIVATE_ERROR')
        with self.assertRaisesRegex(RuntimeError, '^application-control-unconfirmed$'):
            self.gate.request('start', lambda: self.gate.control_application('start', run), lambda: True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.gate.next_action, 1)
        self.assertEqual(self.gate.confirmed_requests, 0)
        self.assertTrue(self.gate.stopped)

    def test_wrong_target_reply_is_not_accepted(self):
        def run(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, b'{"result":"target-mismatch"}')
        with self.assertRaisesRegex(RuntimeError, 'application-control-unconfirmed'):
            self.gate.request('start', lambda: self.gate.control_application('start', run), lambda: True)
        self.assertEqual(self.gate.confirmed_requests, 0)

    def test_two_control_calls_cannot_reuse_one_request_budget(self):
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            self.assertEqual(self.events()[-1], dict(event='control-dispatch', action='start'))
            return subprocess.CompletedProcess(args, 0, b'{"result":"accepted"}')
        def send():
            self.gate.control_application('start', run)
            self.gate.control_application('start', run)
            return True
        with self.assertRaisesRegex(RuntimeError, 'control-already-dispatched'):
            self.gate.request('start', send, lambda: True)
        self.assertEqual(len(calls), 1)

    def test_verification_cannot_issue_another_write(self):
        with self.assertRaisesRegex(RuntimeError, 'control-outside-request'):
            self.gate.request('start', lambda: True,
                lambda: self.gate.control_application('start', lambda *a, **k: self.fail('must not dispatch')))

    def install_event_queue(self):
        queue = []
        def take():
            events = queue[:]
            queue.clear()
            return events, False, None
        self.gate.stream = SimpleNamespace(take=take, close=lambda: None)
        return queue

    def test_collected_events_supply_completion_without_caller_override(self):
        queue = self.install_event_queue()
        reply, events = application_evidence('start')
        self.time = 100
        def send():
            self.time = 200
            queue.extend(events)
            return True
        self.gate.request('start', send, lambda: self.gate.verify_application('start', reply))
        self.assertEqual(self.gate.native_disable_count, 1)
        self.assertFalse(self.gate.native_disable_pending)

    def test_unfinished_native_disable_cannot_complete_even_if_verifier_returns_true(self):
        queue = self.install_event_queue()
        self.time = 100
        def send():
            self.time = 200
            queue.append(application_evidence('start')[1][0])
            return True
        with self.assertRaisesRegex(RuntimeError, 'native-disable-incomplete'):
            self.gate.request('start', send, lambda: True)
        self.assertTrue(self.gate.native_disable_pending)
        self.assertEqual(self.gate.confirmed_requests, 0)

    def test_third_disable_is_recorded_then_stops_batch(self):
        queue = self.install_event_queue()
        self.time = 100
        def initial_send():
            self.time = 200
            queue.extend(application_evidence('start')[1])
            return True
        self.gate.request('start', initial_send, lambda: True)
        for action in ('restore', 'confirm-user'):
            self.gate.request(action, lambda: True, lambda: True)
        def verify_sleep():
            self.time = 300
            self.gate.observe_wake(300)
            self.time = 400
            queue.extend(dict(event, continuousNs=310+i) for i,event in enumerate(application_evidence('start')[1]))
            return True
        self.gate.request('sleep', lambda: True, verify_sleep)
        self.assertEqual(self.gate.native_disable_count, 2)
        queue.append(dict(application_evidence('start')[1][0], continuousNs=350))
        with self.assertRaisesRegex(RuntimeError, 'native-disable-outside-budget'): self.gate.tick()
        self.assertTrue(self.gate.stopped)
        self.assertEqual(self.gate.native_disable_count, 3)
        self.assertTrue(self.gate.native_disable_pending)
        self.assertEqual(self.events()[-1], dict(event='native-disable-observed', count=3))

    def test_unexpected_eof_stops_before_any_dispatch(self):
        self.gate.stream = SimpleNamespace(take=lambda: ([], True, None), close=lambda: None)
        with self.assertRaisesRegex(RuntimeError, 'lifecycle-unexpected-eof'):
            self.gate.request('start', lambda: self.fail('must not dispatch'), lambda: True)

    def test_native_wake_precedes_automatic_reapplication_in_same_drain(self):
        queue = self.install_event_queue()
        self.time = 100
        def initial_send():
            self.time = 200
            queue.extend(application_evidence('start')[1])
            return True
        self.gate.request('start', initial_send, lambda: True)
        for action in ('restore', 'confirm-user'):
            self.gate.request(action, lambda: True, lambda: True)
        def send_sleep():
            self.time = 400
            queue.append(dict(application_evidence('start')[1][0], stage='systemHasPoweredOn', continuousNs=300))
            queue.extend(dict(event, continuousNs=310+i) for i,event in enumerate(application_evidence('start')[1]))
            return True
        self.gate.request('sleep', send_sleep, lambda: True)
        self.assertEqual(self.gate.wake, 300)
        self.assertEqual(self.gate.deadline, 300 + 10 * G.D.NS)
        self.assertEqual(self.gate.native_disable_count, 2)

    def test_live_completion_rejects_caller_supplied_event_list(self):
        queue = self.install_event_queue()
        reply, events = application_evidence('start')
        self.time = 100
        def send():
            self.time = 200
            queue.extend(events)
            return True
        with self.assertRaisesRegex(RuntimeError, 'lifecycle-input-override'):
            self.gate.request('start', send, lambda: self.gate.verify_application('start', reply, events))

    def test_unknown_stage_is_not_persisted(self):
        queue = self.install_event_queue()
        self.time = 200
        queue.append(dict(application_evidence('start')[1][0], stage='PRIVATE_CANARY'))
        with self.assertRaisesRegex(RuntimeError, 'invalid-lifecycle-event'): self.gate.tick()
        self.assertNotIn('PRIVATE_CANARY', json.dumps(self.events()))

    def test_standalone_tick_timeout_latches_stop(self):
        self.time = 180 * G.D.NS
        with self.assertRaisesRegex(RuntimeError, 'batch-deadline'): self.gate.tick()
        self.assertTrue(self.gate.stopped)

    def test_gate_close_keeps_active_pipe_draining_until_eof(self):
        read, write = os.pipe()
        reader, writer = os.fdopen(read, 'rb', buffering=0), os.fdopen(write, 'wb', buffering=0)
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        self.gate.attach_stream(reader.fileno())
        collector = self.gate.stream
        self.addCleanup(collector.close)
        self.gate.close()
        self.assertEqual(self.events()[-1]['readerCleanup'], 'retained-until-eof')
        self.assertTrue(collector.thread.is_alive())
        writer.write(b'recovery output still drains\n')
        writer.close()
        collector.thread.join(timeout=2)
        self.assertFalse(collector.thread.is_alive())
        self.gate.close()
        self.assertIsNone(collector.fd)

    def test_native_fault_stops_gate_but_late_connection_is_saved_until_eof(self):
        read, write = os.pipe()
        reader, writer = os.fdopen(read, 'rb', buffering=0), os.fdopen(write, 'wb', buffering=0)
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        self.gate.attach_stream(reader.fileno())
        collector = self.gate.stream
        self.addCleanup(collector.close)
        fault = dict(type='internal-lifecycle', clock='mach_continuous_time/ns', role='controller',
                     stage='firstConnectionInvalidation', continuousNs=0)
        writer.write((json.dumps(fault) + '\n').encode())
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with collector.lock:
                if collector.pending: break
            time.sleep(.005)
        with self.assertRaisesRegex(RuntimeError, 'native-fault'):
            self.gate.tick()
        self.assertTrue(self.gate.stopped)
        self.gate.close()
        observation = dict(type='display-connection-observation', clock='mach_continuous_time/ns', role='controller', continuousNs=1,
                           flags=8, scope='other', invalidationReason='cg-remove', pid=123)
        writer.write((json.dumps(observation) + '\n').encode())
        cause = dict(type='connection-invalidation', clock='mach_continuous_time/ns', role='controller',
                     source='cg-remove', observedAtNanoseconds=1, recoveryStartedAtNanoseconds=0,
                     display=observation, pid=123)
        writer.write((json.dumps(cause) + '\n').encode())
        boundary = dict(type='internal-lifecycle', clock='mach_continuous_time/ns', role='controller',
                        stage='recoveryEnableNativeFinished', continuousNs=2, cgErrorCode=0, pid=123)
        writer.write((json.dumps(boundary) + '\n').encode())
        writer.close()
        collector.thread.join(timeout=2)
        self.assertFalse(collector.thread.is_alive())
        self.gate.close()
        saved = [json.loads(line) for line in self.gate.journal.path.with_suffix('.connections.jsonl').read_text().splitlines()]
        clean_observation = {k: v for k, v in observation.items() if k != 'pid'}
        self.assertEqual(saved, [clean_observation, dict(G.anonymous_invalidation(cause)),
                                 {k: v for k, v in boundary.items() if k != 'pid'}])
        self.assertEqual(saved[1]['display'], clean_observation)
        self.assertEqual(collector.take()[0], [boundary])
        self.assertIsNone(collector.error)

    def test_close_is_idempotent_and_does_not_dispatch_cleanup(self):
        self.gate.close();self.gate.close()
        self.assertEqual(self.events()[-1]['controllerCleanup'],'requires-bound-safety-handoff')
        with self.assertRaisesRegex(RuntimeError,'batch-stopped'): self.gate.request('start',lambda:True,lambda:True)


def application_evidence(action):
    state = 'applied' if action == 'start' else 'manualConfiguration'
    reply = dict(result='status', sessionState={state: {}}, selectedMode='externalOnly',
                 stateMode='externalOnly', requiresExplicitActivation=False)
    stages = ('disableStarted', 'disableFinished') if action == 'start' else (
        'restorationStarted', 'restorationVerified', 'pauseVerificationStarted', 'pauseVerificationFinished')
    events = [dict(type='internal-lifecycle', role='controller', clock='mach_continuous_time/ns',
                   stage=stage, continuousNs=110 + index) for index, stage in enumerate(stages)]
    if action == 'start':
        events[0]['operation'] = 'disable'
        events[-1].update(succeeded=True, operation='disable')
    return reply, events


class ApplicationCheckpointTests(unittest.TestCase):
    def assess(self, action, reply, events):
        return G.application_checkpoint(action, reply, events, 100, 200, 300)

    def test_start_and_restore_require_both_sources(self):
        for action in ('start', 'restore'):
            reply, events = application_evidence(action)
            self.assertTrue(self.assess(action, reply, events))
            with self.assertRaisesRegex(RuntimeError, 'completion-endpoint-missing'):
                self.assess(action, reply, events[:-1])

    def test_accepted_and_legacy_status_are_insufficient(self):
        for reply in (dict(result='accepted'), dict(result='status', status='外屏已生效')):
            with self.assertRaisesRegex(RuntimeError, 'application-not-completed'):
                self.assess('start', reply, application_evidence('start')[1])

    def test_intent_mismatch_or_pending_activation_is_rejected(self):
        for change in (dict(stateMode='externalPrimary'), dict(requiresExplicitActivation=True),
                       dict(sessionState={'applying': {}}), dict(sessionState={'recoveryIncomplete': {}})):
            reply, events = application_evidence('start')
            reply.update(change)
            with self.assertRaisesRegex(RuntimeError, 'application-not-completed'):
                self.assess('start', reply, events)

    def test_stale_future_reordered_and_wrong_role_events_are_rejected(self):
        for change in (dict(continuousNs=99), dict(continuousNs=201), dict(role='helper'),
                       dict(clock='wall-clock'), dict(continuousNs=True)):
            reply, events = application_evidence('start')
            events[0].update(change)
            with self.assertRaises(RuntimeError): self.assess('start', reply, events)
        reply, events = application_evidence('start')
        events.reverse()
        with self.assertRaises(RuntimeError): self.assess('start', reply, events)

    def test_failure_after_endpoint_still_rejects(self):
        for stage in ('firstConnectionInvalidation', 'sleepRequested', 'restorationFailed', 'disableFailed'):
            reply, events = application_evidence('start')
            events.append(dict(events[0], stage=stage, continuousNs=150))
            with self.assertRaisesRegex(RuntimeError, 'completion-fault'):
                self.assess('start', reply, events)

    def test_disable_must_return_success_and_occur_only_once(self):
        reply, events = application_evidence('start')
        events[-1].pop('succeeded')
        with self.assertRaisesRegex(RuntimeError, 'disable-not-confirmed'):
            self.assess('start', reply, events)
        reply, events = application_evidence('start')
        events.append(dict(events[-1], continuousNs=150))
        with self.assertRaisesRegex(RuntimeError, 'completion-event-order'):
            self.assess('start', reply, events)

    def test_disable_transaction_begin_is_not_a_restoration(self):
        reply, events = application_evidence('start')
        begin = dict(events[0], stage='enableBeginStarted', operation='disable')
        events.insert(1, begin)
        self.assertTrue(self.assess('start', reply, events))
        for operation in ('enable', None):
            begin['operation'] = operation
            with self.assertRaisesRegex(RuntimeError, 'unexpected-restoration'):
                self.assess('start', reply, events)

    def test_restore_rejects_any_new_disable(self):
        reply, events = application_evidence('restore')
        events.append(dict(events[-1], stage='disableStarted', continuousNs=150))
        with self.assertRaisesRegex(RuntimeError, 'unexpected-disable'):
            self.assess('restore', reply, events)

    def test_human_confirmation_sleep_and_exit_need_separate_proof(self):
        for action in ('sleep', 'stop'):
            with self.assertRaisesRegex(RuntimeError, 'unsupported-application-checkpoint'):
                self.assess(action, *application_evidence('start'))

    def test_configuration_needs_new_successful_markers_not_prior_manual_state(self):
        reply, _ = application_evidence('restore')
        events = [dict(type='internal-lifecycle', role='controller', clock='mach_continuous_time/ns',
                       continuousNs=110+i, stage=stage, succeeded=True)
                  for i, stage in enumerate(('configurationConfirmationStarted', 'configurationConfirmationFinished'))]
        self.assertTrue(G.application_checkpoint('confirm-user', reply, events, 100, 200, 300))
        for incomplete in ([], events[:1], [dict(events[0], continuousNs=90), events[1]],
                           [events[0], dict(events[1], succeeded=False)]):
            with self.assertRaises(RuntimeError):
                G.application_checkpoint('confirm-user', reply, incomplete, 100, 200, 300)

    def test_deadline_cannot_be_used_as_a_success_endpoint(self):
        with self.assertRaisesRegex(RuntimeError, 'invalid-completion-window'):
            G.application_checkpoint('start', *application_evidence('start'), 100, 300, 300)


class LifecyclePipeTests(unittest.TestCase):
    def pipe(self, connection_path=None):
        read, write = os.pipe()
        reader, writer = os.fdopen(read, 'rb', buffering=0), os.fdopen(write, 'wb', buffering=0)
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        collector = G.LifecyclePipe(reader.fileno(), connection_path)
        self.addCleanup(collector.close)
        return reader, writer, collector

    def collect(self, collector, count=0, eof=False):
        events = []
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            batch, ended, error = collector.take()
            events.extend(batch)
            if error or (ended if eof else len(events) >= count):
                return events, ended, error
            time.sleep(0.005)
        self.fail('collector did not deliver bounded input')

    def test_fragmented_json_and_non_json_output(self):
        _, writer, collector = self.pipe()
        event = application_evidence('start')[1][0]
        payload = json.dumps(event).encode() + b'\n'
        writer.write(b'ordinary diagnostic\n' + payload[:20])
        writer.write(payload[20:])
        events, _, error = self.collect(collector, count=1)
        self.assertEqual(events, [event])
        self.assertIsNone(error)

    def test_truncated_eof_is_not_complete(self):
        _, writer, collector = self.pipe()
        writer.write(b'{"type":"internal-lifecycle"')
        writer.close()
        _, ended, error = self.collect(collector, eof=True)
        self.assertTrue(ended)
        self.assertEqual(error, 'lifecycle-truncated')

    def test_malformed_line_fails_without_exporting_content(self):
        _, writer, collector = self.pipe()
        writer.write(b'{PRIVATE_CANARY}\n')
        _, _, error = self.collect(collector, eof=True)
        self.assertEqual(error, 'lifecycle-reader-failed')

    def test_oversized_line_is_bounded(self):
        _, writer, collector = self.pipe()
        writer.write(b'x' * 8193 + b'\n')
        _, _, error = self.collect(collector, eof=True)
        self.assertEqual(error, 'lifecycle-reader-failed')

    def test_complete_eof_retains_last_event(self):
        _, writer, collector = self.pipe()
        event = application_evidence('start')[1][0]
        writer.write(json.dumps(event).encode() + b'\n')
        writer.close()
        events, ended, error = self.collect(collector, eof=True)
        self.assertEqual(events, [event])
        self.assertTrue(ended)
        self.assertIsNone(error)

    def test_close_releases_only_owned_descriptor(self):
        reader, writer, collector = self.pipe()
        collector.close()
        collector.close()
        self.assertFalse(collector.thread.is_alive())
        writer.write(b'x')
        self.assertEqual(os.read(reader.fileno(), 1), b'x')

    def test_pending_event_queue_is_bounded_and_keeps_existing_evidence(self):
        _, writer, collector = self.pipe()
        line = json.dumps(application_evidence('start')[1][0]).encode() + b'\n'
        writer.write(line * 4097)
        # Reading the queue early frees capacity and defeats the overflow this test intends to create.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with collector.lock:
                if collector.error is not None:
                    break
            time.sleep(.001)
        events, _, error = self.collect(collector, eof=True)
        self.assertEqual(len(events), 4096)
        self.assertEqual(error, 'lifecycle-reader-failed')

    def test_write_end_is_rejected_before_starting_reader(self):
        _, writer, _ = self.pipe()
        with self.assertRaisesRegex(RuntimeError, 'lifecycle-not-readable'):
            G.LifecyclePipe(writer.fileno())

    def test_regular_file_is_not_accepted_as_live_pipe(self):
        with tempfile.TemporaryFile() as file:
            with self.assertRaisesRegex(RuntimeError, 'lifecycle-not-pipe'):
                G.LifecyclePipe(file.fileno())

    def test_connection_formats_are_anonymous_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'observations.jsonl'
            _, writer, collector = self.pipe(path)
            io_event = dict(type='connection-observation', clock='mach_continuous_time/ns', role='controller',
                observerStartedAtNanoseconds=10, continuousNs=11, event='interest', candidateOrdinal=1,
                candidate=dict(role='registeredExternal', service='DCPAVDeviceProxy', rawID=999),
                registryScope='target', messageType=12, messageArgument='one', messageClassification='unknown',
                observedLocation='external', initial=False, disposition='revoked', invalidated=True,
                pid=999, rawID=999)
            cg_event = dict(type='display-connection-observation', clock='mach_continuous_time/ns', role='controller', continuousNs=12,
                            flags=8, scope='other', invalidationReason='cg-remove', rawID=999)
            sources = ('cg-remove', 'cg-disabled', 'io-negative', 'io-role-conflict', 'io-candidate-changed',
                       'controlled-link-budget-expired', 'controlled-link-reconfiguration-failed',
                       'power-observer', 'protection-communication', 'debug-command')
            causes = [dict(type='connection-invalidation', clock='mach_continuous_time/ns', role='controller',
                           source=source, observedAtNanoseconds=12, recoveryStartedAtNanoseconds=10,
                           connection=io_event, display=cg_event, private=999) for source in sources]
            causes[0]['observedAtNanoseconds'] = None
            causes[0]['recoveryStartedAtNanoseconds'] = None
            del causes[1]['observedAtNanoseconds']
            writer.write(('\n'.join(map(json.dumps, (io_event, cg_event, *causes))) + '\n').encode())
            writer.close()
            events, ended, error = self.collect(collector, eof=True)
            self.assertEqual(events, [])
            self.assertTrue(ended)
            self.assertIsNone(error)
            saved = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(saved[0]['candidate'], {'role': 'registeredExternal', 'service': 'DCPAVDeviceProxy'})
            self.assertEqual(saved[1]['invalidationReason'], 'cg-remove')
            self.assertEqual([event['source'] for event in saved[2:]], list(sources))
            self.assertIsNone(saved[2]['observedAtNanoseconds'])
            self.assertIsNone(saved[2]['recoveryStartedAtNanoseconds'])
            self.assertNotIn('observedAtNanoseconds', saved[3])
            self.assertEqual((saved[4]['recoveryStartedAtNanoseconds'], saved[4]['observedAtNanoseconds']), (10, 12))
            self.assertEqual(saved[4]['connection'], saved[0])
            self.assertEqual(saved[4]['display'], saved[1])
            self.assertNotIn('999', path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_connection_rejects_unknown_strings_and_cannot_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'observations.jsonl'
            _, writer, collector = self.pipe(path)
            with self.assertRaises(FileExistsError):
                G.LifecyclePipe(collector.fd, path)
            event = dict(type='display-connection-observation', clock='mach_continuous_time/ns',
                         role='private-canary', continuousNs=1, flags=8, scope='other')
            writer.write((json.dumps(event) + '\n').encode())
            writer.close()
            collector.thread.join(timeout=2)
            _, ended, error = self.collect(collector, eof=True)
            self.assertTrue(ended)
            self.assertEqual(error, 'lifecycle-reader-failed')
            self.assertTrue(collector.connection_error)
            self.assertNotIn('private-canary', path.read_text())

    def test_recovery_boundaries_remain_lifecycle_and_are_saved_without_extra_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'observations.jsonl'
            _, writer, collector = self.pipe(path)
            events = [dict(type='internal-lifecycle', clock='mach_continuous_time/ns', role='controller',
                           stage=stage, continuousNs=number, private='canary')
                      for number, stage in enumerate(sorted(G.RECOVERY_ENABLE_BOUNDARIES))]
            writer.write(('\n'.join(map(json.dumps, events)) + '\n').encode())
            writer.close()
            pending, ended, error = self.collect(collector, eof=True)
            self.assertTrue(ended)
            self.assertIsNone(error)
            self.assertEqual(pending, events)
            saved = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(saved, [{k: v for k, v in event.items() if k != 'private'} for event in events])
            self.assertTrue(G.RECOVERY_ENABLE_BOUNDARIES <= G.LIFECYCLE_STAGES)

    def test_connection_observation_limit_reports_missing_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'observations.jsonl'
            _, writer, collector = self.pipe(path)
            event = dict(type='display-connection-observation', clock='mach_continuous_time/ns',
                         role='controller', continuousNs=1, flags=8, scope='other')
            line = (json.dumps(event) + '\n').encode()
            for _ in range(4097): writer.write(line)
            writer.close()
            collector.thread.join(timeout=2)
            _, ended, error = self.collect(collector, eof=True)
            self.assertTrue(ended)
            self.assertEqual(error, 'lifecycle-reader-failed')
            self.assertTrue(collector.connection_error)
            self.assertEqual(len(path.read_text().splitlines()), 4096)

    def test_connection_helper_rejects_unknown_type_and_clock(self):
        event = dict(type='display-connection-observation', clock='mach_continuous_time/ns',
                     role='controller', continuousNs=1, flags=8, scope='other')
        for replacement in (dict(type='unknown'), dict(clock='unknown'), dict(clock=None)):
            with self.subTest(replacement=replacement), self.assertRaisesRegex(RuntimeError, 'invalid-connection-observation'):
                G.anonymous_connection(dict(event, **replacement))

    def test_invalidation_rejects_invalid_sources_timestamps_and_nested_types(self):
        event = dict(type='connection-invalidation', clock='mach_continuous_time/ns', role='controller',
                     source='power-observer', observedAtNanoseconds=12, recoveryStartedAtNanoseconds=10)
        for replacement in (dict(source='unknown'), dict(source=True), dict(role='helper'), dict(clock='unknown'),
                            dict(observedAtNanoseconds=True), dict(recoveryStartedAtNanoseconds=False),
                            dict(observedAtNanoseconds=-1), dict(observedAtNanoseconds=2**64),
                            dict(recoveryStartedAtNanoseconds=13), dict(connection='private'),
                            dict(display=dict(type='connection-observation'))):
            with self.subTest(replacement=replacement), self.assertRaises(RuntimeError):
                G.anonymous_invalidation(dict(event, **replacement))

    def test_connection_and_recovery_boundaries_share_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'observations.jsonl'
            _, writer, collector = self.pipe(path)
            event = dict(type='display-connection-observation', clock='mach_continuous_time/ns',
                         role='controller', continuousNs=1, flags=8, scope='other')
            boundary = dict(type='internal-lifecycle', clock='mach_continuous_time/ns', role='controller',
                            stage='recoveryEnableNativeStarted', continuousNs=2)
            cause = dict(type='connection-invalidation', clock='mach_continuous_time/ns', role='controller',
                         source='power-observer')
            line = (json.dumps(event) + '\n').encode()
            for _ in range(4094): writer.write(line)
            writer.write((json.dumps(boundary) + '\n' + json.dumps(cause) + '\n' + json.dumps(cause) + '\n').encode())
            writer.close()
            collector.thread.join(timeout=2)
            self.assertFalse(collector.thread.is_alive())
            self.assertTrue(collector.eof)
            self.assertEqual(collector.error, 'lifecycle-reader-failed')
            self.assertTrue(collector.connection_error)
            saved = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(len(saved), 4096)
            self.assertEqual(saved[-2:], [boundary, cause])

    def test_connection_fsync_failure_reports_missing_evidence(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(G.os, 'fsync', side_effect=OSError('private')), \
             patch.object(G.sys, 'stderr', new_callable=io.StringIO) as stderr:
            path = Path(directory) / 'observations.jsonl'
            _, writer, collector = self.pipe(path)
            writer.close()
            collector.thread.join(timeout=2)
            self.assertFalse(collector.thread.is_alive())
            self.assertTrue(collector.eof)
            self.assertTrue(collector.connection_error)
            self.assertEqual(collector.error, 'lifecycle-reader-failed')
            self.assertEqual(stderr.getvalue(), 'connection-evidence-incomplete\n')


class KernelIdentityTests(unittest.TestCase):
    def test_exited_process_path_race_requires_absent_or_same_zombie(self):
        identity = dict(pid=10, uid=501, parentPID=9, startSeconds=10, startMicroseconds=1)
        binding = dict(identity, executable='/fixture')
        live = SimpleNamespace(**identity, status=2)
        zombie = SimpleNamespace(**dict(identity, parentPID=1), status=5)
        with patch.object(G, '_query_process_info', return_value=live), \
             patch.object(G.D.Mac, 'pid_path', return_value='/fixture'):
            self.assertFalse(G.process_has_exited(binding))
        for after in (None, zombie):
            with self.subTest(after=after), patch.object(G, '_query_process_info', side_effect=[live, after]), \
                 patch.object(G.D.Mac, 'pid_path', return_value=None):
                self.assertTrue(G.process_has_exited(binding))
        for changed in (dict(pid=11), dict(uid=502), dict(startSeconds=11), dict(startMicroseconds=2)):
            after = SimpleNamespace(**dict(identity, **changed), status=5)
            with self.subTest(changed=changed), patch.object(G, '_query_process_info', side_effect=[live, after]), \
                 patch.object(G.D.Mac, 'pid_path', return_value=None):
                with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
                    G.process_has_exited(binding)
        with patch.object(G, '_query_process_info', side_effect=[live, live]), \
             patch.object(G.D.Mac, 'pid_path', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'role-image-mismatch'):
                G.process_has_exited(binding)
        with patch.object(G, '_query_process_info', return_value=live), \
             patch.object(G.D.Mac, 'pid_path', return_value='/different'):
            with self.assertRaisesRegex(RuntimeError, 'role-image-mismatch'):
                G.process_has_exited(binding)
        with patch.object(G, '_query_process_info', return_value=live), \
             patch.object(G.D.Mac, 'pid_path', side_effect=OSError('unavailable')):
            with self.assertRaises(OSError):
                G.process_has_exited(binding)
        with patch.object(G, '_query_process_info', side_effect=[live, RuntimeError('process-info-unavailable')]), \
             patch.object(G.D.Mac, 'pid_path', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'process-info-unavailable'):
                G.process_has_exited(binding)

    def test_known_read_only_witness_can_exit_during_second_sample(self):
        identity = dict(pid=10, uid=os.getuid(), parentPID=9, startSeconds=10, startMicroseconds=1)
        witness = dict(identity, executable='/fixture')
        live = SimpleNamespace(**identity, status=2)
        zombie = SimpleNamespace(**dict(identity, parentPID=1), status=5)
        for after in (None, zombie):
            with self.subTest(after=after), patch.object(G, '_query_process_info', side_effect=[live, after]), \
                 patch.object(G.D.Mac, 'pid_path', return_value='/fixture'):
                self.assertIsNone(G.read_process_identity(10, known_witness=witness))
        with patch.object(G, '_query_process_info', side_effect=[live, live, None]), \
             patch.object(G.D.Mac, 'pid_path', side_effect=['/fixture', None]):
            self.assertIsNone(G.read_process_identity(10, known_witness=witness))

    def test_known_read_only_witness_rejects_changed_identity_before_disappearance(self):
        identity = dict(pid=10, uid=os.getuid(), parentPID=9, startSeconds=10, startMicroseconds=1)
        witness = dict(identity, executable='/fixture')
        for changed, status in ((dict(startMicroseconds=2), 5), (dict(parentPID=1), 2)):
            with self.subTest(changed=changed), patch.object(G, '_query_process_info', side_effect=[
                SimpleNamespace(**dict(identity, **changed), status=status), None
            ]):
                with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
                    G.read_process_identity(10, known_witness=witness)
        with patch.object(G, '_query_process_info', side_effect=[SimpleNamespace(**identity, status=2), None]), \
             patch.object(G.D.Mac, 'pid_path', return_value='/other'):
            with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
                G.read_process_identity(10, known_witness=witness)

    def test_reused_process_during_read_is_rejected(self):
        before = dict(pid=10, uid=os.getuid(), parentPID=9, startSeconds=10, startMicroseconds=1)
        with patch.object(G, '_read_process_info', side_effect=[before, dict(before, startMicroseconds=2)]), \
             patch.object(G.D.Mac, 'pid_path', return_value='/fixture'):
            with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
                G.read_process_identity(10)

    def test_exec_changed_during_read_is_rejected(self):
        info = dict(pid=10, uid=os.getuid(), parentPID=9, startSeconds=10, startMicroseconds=1)
        with patch.object(G, '_read_process_info', return_value=info), \
             patch.object(G.D.Mac, 'pid_path', side_effect=['/first', '/second']):
            with self.assertRaisesRegex(RuntimeError, 'process-reused-or-changed'):
                G.read_process_identity(10)

    def test_bad_pid_is_rejected_before_native_call(self):
        with patch.object(G, '_read_process_info') as read:
            for pid in (True, -1, 0, 1, 2**31, '10'):
                with self.assertRaisesRegex(RuntimeError, 'invalid-process-binding'):
                    G.read_process_identity(pid)
            read.assert_not_called()

    @unittest.skipUnless(sys.platform == 'darwin', 'Darwin kernel API')
    def test_gate_defaults_to_real_kernel_reader(self):
        identity = G.read_process_identity(os.getpid())
        binaries = {role: dict(executable=identity['executable'], sha256=G.D.digest(identity['executable']))
                    for role in G.ROLES}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            gate = G.RecoveryBatchGate(root, str(uuid.uuid4()), 'a'*64, binaries, lambda: 0)
            try:
                gate.bind('app', identity)
                self.assertEqual(gate.roles['app'], identity)
            finally:
                gate.close()

    @unittest.skipUnless(sys.platform == 'darwin', 'Darwin kernel API')
    def test_real_child_identity_and_exit(self):
        with subprocess.Popen(['/bin/cat'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as child:
            first = G.read_process_identity(child.pid)
            self.assertEqual(first['parentPID'], os.getpid())
            self.assertEqual(first['uid'], os.getuid())
            self.assertEqual(Path(first['executable']).resolve(), Path('/bin/cat').resolve())
            self.assertEqual(G.read_process_identity(child.pid), first)
            self.assertFalse(G.process_has_exited(first))
            child.stdin.close()
            child.wait(timeout=5)
            self.assertTrue(G.process_has_exited(first))
            with self.assertRaisesRegex(RuntimeError, 'process-info-unavailable|process-exited-or-changed'):
                G.read_process_identity(child.pid)


if __name__ == '__main__': unittest.main()
