"""恢复批次的离线可测门禁；控制适配器仅由已记账请求调用，本模块没有现场运行入口。"""
import ctypes
from contextlib import contextmanager
import errno
import importlib.util
import os
import json
import subprocess
import select
import fcntl
import stat
import sys
import threading
import time
from pathlib import Path
import uuid

spec = importlib.util.spec_from_file_location('dg1', Path(__file__).with_name('diagnose-recovery-baseline.py'))
D = importlib.util.module_from_spec(spec)
spec.loader.exec_module(D)

ACTIONS = ('start', 'restore', 'confirm-user', 'sleep', 'stop')
EXIT_ACTIONS = ('start', 'stop')
CONFIRMED_C_EXIT_ACTIONS = ('start', 'restore', 'confirm-user', 'stop')
PAUSED_SLEEP_ACTIONS = ('start', 'restore', 'sleep', 'stop')
PRIMARY_RETURN_ACTIONS = ('start', 'primary', 'stop')
ROLES = ('app', 'owner', 'helper')
LIFECYCLE_STAGES = frozenset("""
sleepRequested sleepWaitFinished powerAcknowledged systemHasPoweredOn firstConnectionInvalidation restorationStarted
helperFaultExitObserved initialOwnerFaultExitObserved initialOwnerCompleteFaultExitObserved wakeRestorationOwnerFaultExitObserved
wakeOwnerCompleteFaultExitObserved appliedOwnerFaultExitObserved
manualPauseRequested stopRequested stopWhileWakeWaiting wakeReapplicationStarted
internalReadStarted internalReadFinished enableStarted enableFinished layoutReadStarted layoutReadFinished
originsStarted originsFinished restorationVerified layoutRestoreRejected recoveryTopologyObserved observerDrainStarted
observerDrainFinished pauseVerificationStarted pauseVerificationFinished enableIdentityReadStarted enableIdentityReadFinished enablePreValidationStarted
enablePreValidationFinished enableBeginStarted enableBeginFinished enableConfigureStarted enableConfigureFinished enablePostValidationStarted
enablePostValidationFinished enableCompleteStarted enableCompleteFinished enableCancelStarted enableCancelFinished restorationFailed
powerAcknowledgementStarted powerAcknowledgementFinished internalIdentityRejected internalCandidateUnavailable witnessSpawnStarted witnessSpawnFinished
witnessRequestStarted witnessRequestFinished witnessReplyStarted witnessReplyFinished witnessExitStarted witnessExitFinished
witnessFailed witnessCleanupStarted witnessCleanupFinished witnessRequestReceived witnessReadStarted witnessReadFinished
internalOnlineReadStarted internalOnlineReadFinished internalActiveReadStarted internalActiveReadFinished internalCandidateReadStarted internalCandidateReadFinished
configurationConfirmationStarted configurationConfirmationFinished configurationConfirmationFailed
disableStarted disableFinished disableFailed wakeTopologyCheckStarted wakeTopologyWaiting wakeTopologyReady
wakeTopologyRejected linkReconfigurationStarted linkReconfigurationCollected linkReconfigurationVerified linkReconfigurationFailed
recoveryEnableNativeStarted recoveryEnableNativeFinished recoveryEnableNativeBoundaryUnavailable
""".split())

RECOVERY_ENABLE_BOUNDARIES = {'recoveryEnableNativeStarted', 'recoveryEnableNativeFinished',
                              'recoveryEnableNativeBoundaryUnavailable'}

NATIVE_FAILURE_CODES = frozenset("""
connection-confirmation-required enable-symbol-unavailable enable-invalid-display enable-begin-failed
enable-configure-failed enable-complete-failed enable-unsafe-topology online-list active-list display-read
identity-conflict recovery-invalid-record recovery-unresolved-source recovery-unfinished-transaction
recovery-invalid-transition guard-spawn guard-identity guard-missing-record guard-protection-lost
guard-access-denied guard-unstable guard-external-topology-pending power-access-denied recovery-store
channel-timeout channel-closed channel-system-call channel-invalid witness-spawn witness-communication
witness-timeout witness-invalid-state witness-unavailable witness-exit witness-cleanup
internal-state-changed internal-information-unavailable external-state-changed unclassified
wake-display-set wake-external-identity wake-external-inactive wake-external-mode wake-external-layout
""".split())


def process_key(value):
    D.require(isinstance(value, dict) and set(value) == {
        'pid', 'uid', 'parentPID', 'startSeconds', 'startMicroseconds', 'executable'}, 'invalid-process-binding')
    for key in ('pid', 'uid', 'parentPID', 'startSeconds', 'startMicroseconds'):
        D.require(type(value[key]) is int and value[key] >= 0, 'invalid-process-binding')
    D.require(value['pid'] > 1 and value['parentPID'] > 0 and value['startSeconds'] > 0
              and value['startMicroseconds'] < 1_000_000
              and value['uid'] == os.getuid(), 'invalid-process-binding')
    D.require(isinstance(value['executable'], str) and Path(value['executable']).is_absolute(),
              'invalid-process-binding')
    return tuple(value[key] for key in sorted(value))


# Darwin proc_bsdinfo, from the SDK sys/proc_info.h (MAXCOMLEN = 16).
class ProcessBSDInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in (
        'flags', 'status', 'xstatus', 'pid', 'parentPID', 'uid', 'gid', 'ruid',
        'rgid', 'svuid', 'svgid', 'reserved')]
    _fields_ += [('comm', ctypes.c_char * 16), ('name', ctypes.c_char * 32)]
    _fields_ += [(name, ctypes.c_uint32) for name in ('nfiles', 'pgid', 'jobc', 'tdev', 'tpgid')]
    _fields_ += [('nice', ctypes.c_int32), ('startSeconds', ctypes.c_uint64),
                ('startMicroseconds', ctypes.c_uint64)]


def _query_process_info(pid):
    library = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    library.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                    ctypes.c_void_p, ctypes.c_int]
    library.proc_pidinfo.restype = ctypes.c_int
    info = ProcessBSDInfo()
    size = ctypes.sizeof(info)
    ctypes.set_errno(0)
    result = library.proc_pidinfo(pid, 3, 0, ctypes.byref(info), size)
    if result == 0 and ctypes.get_errno() == errno.ESRCH:
        return None
    D.require(result == size, 'process-info-unavailable')
    return info


def _read_process_info(pid, known_witness=None):
    info = _query_process_info(pid)
    if known_witness is not None and info is None:
        return None
    D.require(info is not None, 'process-exited-or-changed')
    if known_witness is not None:
        keys = ('pid', 'uid', 'startSeconds', 'startMicroseconds')
        D.require(all(getattr(info, key) == known_witness[key] for key in keys), 'process-reused-or-changed')
        if info.status == 5:
            return None
        D.require(info.parentPID == known_witness['parentPID'], 'process-reused-or-changed')
    D.require(info.pid == pid and info.status != 5, 'process-exited-or-changed')
    return {key: getattr(info, key) for key in (
        'pid', 'uid', 'parentPID', 'startSeconds', 'startMicroseconds')}


def read_process_identity(pid, *, known_witness=None):
    D.require(type(pid) is int and 1 < pid <= 2**31 - 1, 'invalid-process-binding')
    if known_witness is not None:
        process_key(known_witness)
        D.require(known_witness['pid'] == pid, 'invalid-process-binding')
    samples = []
    for _ in range(2):
        info = _read_process_info(pid, known_witness)
        if info is None:
            return None
        path = D.Mac.pid_path(pid)
        if known_witness is not None:
            if path is None:
                D.require(process_has_exited(known_witness), 'process-reused-or-changed')
                return None
            D.require(path == known_witness['executable'], 'process-reused-or-changed')
        samples.append(dict(info, executable=path))
    D.require(samples[0] == samples[1], 'process-reused-or-changed')
    result = samples[-1]
    process_key(result)
    return result


def traced_owner_parent(owner, debugserver, read_process):
    current = read_process(owner['pid'])
    tracer = read_process(current['parentPID'])
    info = _query_process_info(owner['pid'])
    D.require(current['parentPID'] != owner['parentPID'] and info is not None and info.flags & 2
              and tracer['parentPID'] == os.getpid() and tracer['executable'] == str(debugserver)
              and process_key(current) == process_key(dict(owner, parentPID=tracer['pid'])),
              'owner-complete-tracer-unbound')
    return tracer


def process_has_exited(binding):
    process_key(binding)

    def exited():
        info = _query_process_info(binding['pid'])
        if info is None:
            return True
        D.require(all(getattr(info, key) == binding[key] for key in
                      ('pid', 'uid', 'startSeconds', 'startMicroseconds')), 'process-reused-or-changed')
        return info.status == 5  # Never reap a child owned by the App.

    if exited():
        return True
    path = D.Mac.pid_path(binding['pid'])
    if path is None:
        # The process can exit between the BSD and executable queries.
        D.require(exited(), 'role-image-mismatch')
        return True
    D.require(path == binding['executable'], 'role-image-mismatch')
    return False


class ProcessResourceUsage(ctypes.Structure):
    _fields_ = [('imageUUID', ctypes.c_uint8 * 16)] + [(name, ctypes.c_uint64) for name in (
        'userTime', 'systemTime', 'idleWakeups', 'interruptWakeups', 'pageins', 'wiredSize',
        'residentSize', 'physicalFootprint', 'processStart', 'processExit', 'childUserTime',
        'childSystemTime', 'childIdleWakeups', 'childInterruptWakeups', 'childPageins',
        'childElapsed', 'diskBytesRead', 'diskBytesWritten')]


class MachTimebase(ctypes.Structure):
    _fields_ = [('numer', ctypes.c_uint32), ('denom', ctypes.c_uint32)]


def sample_helper_resources(binding):
    expected = process_key(binding)
    D.require(process_key(read_process_identity(binding['pid'])) == expected, 'resource-process-changed')
    library = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    library.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    library.proc_pid_rusage.restype = ctypes.c_int
    usage = ProcessResourceUsage()
    D.require(library.proc_pid_rusage(binding['pid'], 2, ctypes.byref(usage)) == 0,
              'resource-sample-unavailable')
    sampled_at = time.monotonic_ns()
    system = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
    system.mach_timebase_info.argtypes = [ctypes.POINTER(MachTimebase)]
    system.mach_timebase_info.restype = ctypes.c_int
    timebase = MachTimebase()
    D.require(system.mach_timebase_info(ctypes.byref(timebase)) == 0
              and timebase.numer > 0 and timebase.denom > 0, 'resource-timebase-unavailable')
    D.require(process_key(read_process_identity(binding['pid'])) == expected, 'resource-process-changed')
    D.require(usage.processStart > 0 and usage.processExit == 0 and usage.residentSize > 0,
              'resource-sample-invalid')
    return dict(binding=dict(binding), sampledNs=sampled_at, imageUUID=bytes(usage.imageUUID).hex(),
                processStart=usage.processStart, residentBytes=usage.residentSize,
                userTicks=usage.userTime, systemTicks=usage.systemTime, idleWakeups=usage.idleWakeups,
                interruptWakeups=usage.interruptWakeups, timebaseNumer=timebase.numer,
                timebaseDenom=timebase.denom)


def helper_resource_interval(first, last):
    D.require(process_key(first['binding']) == process_key(last['binding'])
              and first['imageUUID'] == last['imageUUID']
              and first['processStart'] == last['processStart']
              and first['timebaseNumer'] == last['timebaseNumer']
              and first['timebaseDenom'] == last['timebaseDenom'], 'resource-identity-changed')
    elapsed = (last['sampledNs'] - first['sampledNs']) / 1_000_000_000
    D.require(elapsed > 0, 'resource-duration-invalid')
    counters = ('userTicks', 'systemTicks', 'idleWakeups', 'interruptWakeups')
    changes = {key: last[key] - first[key] for key in counters}
    D.require(all(value >= 0 for value in changes.values()), 'resource-counter-regressed')
    cpu = ((changes['userTicks'] + changes['systemTicks']) * first['timebaseNumer']
           / first['timebaseDenom'] / 1_000_000_000)
    return dict(observedSeconds=elapsed, startRssMiB=first['residentBytes'] / 2**20,
                endRssMiB=last['residentBytes'] / 2**20, cpuSeconds=cpu,
                averageSingleCorePercent=100 * cpu / elapsed, idleWakeups=changes['idleWakeups'],
                idleWakeupsPerSecond=changes['idleWakeups'] / elapsed,
                interruptWakeups=changes['interruptWakeups'],
                interruptWakeupsPerSecond=changes['interruptWakeups'] / elapsed)


def stable_helper_loss_record(expected_C, expected_hardware, record, *, owned_record=None):
    expected = D.signature(expected_C)
    inner, external = expected['builtIn'], expected['physical']
    layout = dict(main=inner['identity'], origins=[inner['identity'], dict(x=inner['x'], y=inner['y']),
                                                   external['identity'], dict(x=external['x'], y=external['y'])])
    applied = dict(main=external['identity'], origins=[external['identity'], dict(x=0, y=0)])
    D.require(uuid.UUID(expected_hardware['bootSession']).int != 0
              and type(expected_hardware['registryEntryID']) is int
              and expected_hardware['registryEntryID'] > 0, 'invalid-internal-proof')
    D.require(uuid.UUID(record['session']).int != 0 and type(record['generation']) is int
              and record['generation'] > 0 and record['sourceUnresolved'] is False
              and record.get('externalDisplay') is None
              and D.WIRE.layout_key(record['baseline']) == D.WIRE.layout_key(layout)
              and isinstance(record.get('applied'), dict)
              and D.WIRE.layout_key(record['applied']) == D.WIRE.layout_key(applied)
              and record.get('independentGuardVerified') is None, 'invalid-helper-loss-record')
    responsibility = record.get('internalDisplay') or {}
    D.require(str(uuid.UUID(responsibility['identity'])) == inner['identity']
              and responsibility.get('hardwareIdentity') == expected_hardware
              and responsibility.get('baseline') is True and responsibility.get('applied') is False,
              'invalid-helper-loss-record')
    if owned_record is None:
        D.require(record['phase'] == 'owned' and record['layoutPending'] is True
                  and responsibility.get('pending') is True, 'invalid-helper-loss-record')
    else:
        stable_helper_loss_record(expected_C, expected_hardware, owned_record)
        D.restored(record)
        D.require(record['session'] == owned_record['session']
                  and record['generation'] == owned_record['generation']
                  and responsibility['identity'] == owned_record['internalDisplay']['identity'],
                  'invalid-helper-loss-record')
    return True


def record_key(record):
    fields = dict(record)
    for key in ('baseline', 'applied', 'preDisableLayout'):
        if fields.get(key) is not None:
            fields[key] = D.WIRE.layout_key(fields[key])
    return fields


def primary_layouts(expected_C):
    displays = D.signature(expected_C)
    internal, external = displays['builtIn'], displays['physical']
    baseline = dict(main=internal['identity'], origins=[])
    applied = dict(main=external['identity'], origins=[])
    for display in (internal, external):
        identity, x, y = display['identity'], display['x'], display['y']
        baseline['origins'].extend((identity, dict(x=x, y=y)))
        applied['origins'].extend((identity, dict(x=x - external['x'], y=y - external['y'])))
    return baseline, applied


def primary_return_record(expected_C, record, original=None):
    baseline, target = primary_layouts(expected_C)
    D.require(type(record.get('version')) is int and record['version'] == 2 and uuid.UUID(record['session']).int
              and type(record.get('generation')) is int and record['generation'] == 1
              and record.get('sourceUnresolved') is False
              and all(record.get(k) is None for k in ('internalDisplay', 'externalDisplay', 'preDisableLayout',
                                                     'independentGuardVerified'))
              and D.WIRE.layout_key(record['baseline']) == D.WIRE.layout_key(baseline)
              and D.WIRE.layout_key(record['applied']) == D.WIRE.layout_key(target), 'primary-layout-unbound')
    if original is None:
        D.require(record.get('phase') == 'owned' and record.get('layoutPending') is True, 'primary-not-owned')
    else:
        D.restored(record)
        D.require(record_key(record) == record_key(dict(original, phase='restored', layoutPending=False)),
                  'primary-restoration-unbound')


def initial_owner_applying_record(expected_C, expected_hardware, record, generation=1):
    internal = D.signature(expected_C)['builtIn']
    baseline, applied = primary_layouts(expected_C)
    inner = record.get('internalDisplay') or {}
    D.require(type(record.get('version')) is int and record['version'] == 3
              and uuid.UUID(record['session']).int != 0 and type(record.get('generation')) is int
              and record['generation'] == generation and record.get('phase') == 'applying'
              and record.get('layoutPending') is True and record.get('sourceUnresolved') is False
              and all(record.get(key) is None for key in ('externalDisplay', 'preDisableLayout', 'independentGuardVerified'))
              and D.WIRE.layout_key(record['baseline']) == D.WIRE.layout_key(baseline)
              and D.WIRE.layout_key(record['applied']) == D.WIRE.layout_key(applied)
              and str(uuid.UUID(inner['identity'])) == internal['identity']
              and inner.get('hardwareIdentity') == expected_hardware
              and inner.get('baseline') is True and inner.get('applied') is False and inner.get('pending') is True,
              'initial-owner-applying-unbound')


def wake_confirmed_record(expected_C, expected_hardware, confirmed):
    inner = confirmed['internalDisplay']
    D.require(type(confirmed.get('generation')) is int and confirmed['generation'] == 1
              and confirmed.get('phase') == 'owned' and confirmed.get('layoutPending') is False
              and inner.get('pending') is False, 'wake-owner-confirmed-record-unbound')
    # The first disable retains the translated two-screen layout when C is restored.
    initial_owner_applying_record(expected_C, expected_hardware, dict(confirmed, phase='applying',
        layoutPending=True, applied=confirmed['preDisableLayout'], preDisableLayout=None,
        internalDisplay=dict(inner, pending=True)))
    external = D.signature(expected_C)['physical']['identity']
    D.require(D.WIRE.layout_key(confirmed['applied']) == D.WIRE.layout_key(
        dict(main=external, origins=[external, dict(x=0, y=0)])), 'wake-owner-confirmed-record-unbound')


def wake_owner_applying_record(expected_C, expected_hardware, record, confirmed):
    wake_confirmed_record(expected_C, expected_hardware, confirmed)
    initial_owner_applying_record(expected_C, expected_hardware, record, generation=2)
    D.require(confirmed['session'] == record['session']
              and confirmed['internalDisplay'] == dict(record['internalDisplay'], pending=False),
              'wake-owner-confirmed-record-unbound')


def owner_native_stop(evidence, site):
    """Check a captured stop twice against the frozen Complete entry and exact caller."""
    branch = evidence['branch']
    D.require(branch in ('F1', 'F2', 'F4') and evidence['appSHA256'] == site['appSHA256'],
              'owner-stop-image-unbound')
    callsite = 'F4' if branch == 'F2' else branch
    app, owner, helper = (evidence['processes'][role] for role in ROLES)
    D.require(len({process_key(person) for person in (app, owner, helper)}) == 3
              and len({person['pid'] for person in (app, owner, helper)}) == 3
              and owner['parentPID'] == app['pid'] and helper['parentPID'] == owner['pid']
              and app['executable'] == owner['executable'] == helper['executable'],
              'owner-stop-processes-unbound')
    record = evidence['recordAtStop']
    expected, hardware = evidence['expectedC'], evidence['internalHardwareIdentity']
    if branch == 'F4':
        initial_owner_applying_record(expected, hardware, record)
    elif branch == 'F2':
        wake_owner_applying_record(expected, hardware, record, evidence['recordBeforeSleep'])
        wake, ready, consumed = (D.CLOCK.uint(evidence[key]) for key in
            ('wakeAtNanoseconds', 'configurationReadyAtNanoseconds', 'consumedAtNanoseconds'))
        D.require(wake <= ready <= consumed < ready + 10 * D.NS, 'wake-owner-window-unbound')
    else:
        awake = evidence['recordAfterWake']
        stable_helper_loss_record(expected, hardware, awake)
        D.require(awake['generation'] > 1
                  and record_key(record) == record_key(dict(awake, phase='restoring')),
                  'owner-stop-restoring-unbound')
    armed, checked = evidence['firstStop'], evidence['checkedStop']
    identifiers = ('processUniqueID', 'stopID', 'threadID', 'breakpointID', 'locationID')
    D.require(armed == checked and all(type(checked.get(key)) is int and checked[key] > 0 for key in identifiers)
              and checked['owner'] == owner and checked['bootSession'] == hardware['bootSession']
              and checked['session'] == record['session'] and type(checked['generation']) is int
              and checked['generation'] == record['generation']
              and checked['hardwareBreakpoint'] is True
              and checked['bodyImageUUID'] == site['nativeImageUUID']
              and checked['bodyOffset'] == site['nativeBodyOffset']
              and checked['instruction'] == site['nativeInstruction']
              and checked['callerImageUUID'] == site['arm64ImageUUID']
              and checked['callerOffset'] == checked['unwoundCallerOffset'] == site['callerOffsets'][callsite],
              'owner-stop-position-unbound')
    dispatch = evidence['dispatchStop']
    D.require(dispatch['owner'] == owner and dispatch['bootSession'] == checked['bootSession']
              and dispatch['session'] == checked['session'] and dispatch['generation'] == checked['generation']
              and dispatch['processUniqueID'] == checked['processUniqueID'] and dispatch['threadID'] == checked['threadID']
              and type(dispatch['stopID']) is int and 0 < dispatch['stopID'] < checked['stopID']
              and type(dispatch['breakpointID']) is int and dispatch['breakpointID'] > 0
              and dispatch['breakpointID'] != checked['breakpointID'] and dispatch['hardwareBreakpoint'] is True
              and dispatch['imageUUID'] == site['arm64ImageUUID']
              and dispatch['offset'] == site['callerOffsets'][callsite] - 4
              and dispatch['instruction'] == site[callsite.lower() + 'DispatchInstruction']
              and dispatch['destinationImageUUID'] == site['nativeImageUUID']
              and dispatch['destinationOffset'] == site['nativeEntryOffset'],
              'owner-stop-dispatch-unbound')
    return dict(stopVerified=True, branch=branch, hardwareAcceptance=False)


def stable_helper_loss_displays(expected_C, expected_hardware, snapshot, internal_reply):
    expected = D.signature(expected_C)
    D.require(uuid.UUID(expected_hardware['bootSession']).int != 0
              and type(expected_hardware['registryEntryID']) is int
              and expected_hardware['registryEntryID'] > 0, 'invalid-internal-proof')
    displays = snapshot['displays']
    D.require(isinstance(displays, list) and 1 <= len(displays) <= 2, 'invalid-helper-loss-displays')
    physical = [d for d in displays if D.WIRE.identity_case(d['identity']) == 'physical']
    built_in = [d for d in displays if D.WIRE.identity_case(d['identity']) == 'builtIn']
    D.require(len(physical) == 1 and len(physical) + len(built_in) == len(displays)
              and len(built_in) <= 1, 'invalid-helper-loss-displays')
    display = physical[0]
    external = expected['physical']
    D.require(str(uuid.UUID(display['identityUUID'])) == external['identity']
              and display['isOnline'] is True and display['isActive'] is True
              and display['isMain'] is True and display['isMirrored'] is False
              and D.WIRE.int32(display['originX']) == D.WIRE.int32(display['originY']) == 0
              and display['rotation'] == external['rotation']
              and all(display['mode'][key] == value for key, value in external['mode'].items()),
              'invalid-helper-loss-displays')
    state = internal_reply.get('state', {}).get('_0', {})
    D.require(state.get('isBuiltIn') is True and type(state.get('isOnline')) is bool
              and state.get('isActive') is False
              and type(state.get('id')) is int and state['id'] > 0
              and str(uuid.UUID(state['identityUUID'])) == expected['builtIn']['identity']
              and state.get('hardwareIdentity') == expected_hardware, 'invalid-helper-loss-displays')
    if uuid.UUID(state['reportedIdentityUUID']).int == 0:
        # CoreDisplay can report zero for the offline panel. Require its original slot and same-boot hardware.
        original = next(d for d in expected_C['displays'] if D.WIRE.identity_case(d['identity']) == 'builtIn')
        D.require(not built_in and state['isOnline'] is False
                  and type(original['id']) is int and state['id'] == original['id'] != display['id'],
                  'invalid-helper-loss-displays')
    if built_in:
        inner = built_in[0]
        D.require(inner['id'] == state['id'] and inner['isActive'] is False
                  and str(uuid.UUID(inner['identityUUID'])) == str(uuid.UUID(state['reportedIdentityUUID'])),
                  'invalid-helper-loss-displays')
    return True


def physical_unplug_endpoint(evidence):
    """Validate the measured F5 endpoint before replug; the batch still proves fault and cleanup."""
    expected_C, hardware = evidence['expectedC'], evidence['internalHardwareIdentity']
    before, first, second = evidence['observations']
    stable_helper_loss_displays(expected_C, hardware, before['snapshot'], before['internal'])
    expected = D.signature(expected_C)['builtIn']
    arm, confirmed, replug, _ = physical_connection_marker_times(evidence['markers'])

    windows = []
    for sample in (before, first, second):
        start, end = sample['start'], sample['end']
        D.require(all(uuid.UUID(value['bootSession']) == uuid.UUID(hardware['bootSession'])
                      for value in (start, end)), 'unplug-boot-changed')
        windows.append((D.CLOCK.wrapped_bounds(start), D.CLOCK.wrapped_bounds(end)))
        D.require(windows[-1][0][1] < windows[-1][1][0], 'unplug-readback-window-invalid')
    (_, stable_end), (first_start, first_end), (second_start, second_end) = windows
    D.require(stable_end[1] <= arm < first_start[0] and first_end[1] <= confirmed <= second_start[0]
              and second_end[1] < replug, 'unplug-readback-window-invalid')
    D.require(D.CLOCK.sleep_bounds(stable_end, second_end)[0] == 0, 'unplug-readback-crossed-sleep')

    for sample in (first, second):
        physical_unplug_readback(expected, hardware, sample)
    restored = second_end[1]
    D.require(restored - arm <= 10 * D.NS, 'unplug-recovery-time-exceeded')
    return dict(endpointVerified=True, faultEarliestNs=arm, faultLatestNs=first_end[1],
                restorationVerifiedByNs=restored, conservativeElapsedNs=restored - arm, sleepDeductionNs=0)


def physical_unplug_readback(expected, hardware, sample):
    displays = sample['snapshot']['displays']
    D.require(len(displays) == 1, 'unplug-physical-display-still-present')
    inner = displays[0]
    D.require(D.WIRE.identity_case(inner['identity']) == 'builtIn'
              and str(uuid.UUID(inner['identityUUID'])) == expected['identity']
              and inner['isOnline'] is True and inner['isActive'] is True
              and inner['isMain'] is True and inner['isMirrored'] is False
              and D.WIRE.int32(inner['originX']) == D.WIRE.int32(inner['originY']) == 0
              and inner['rotation'] == expected['rotation']
              and all(inner['mode'][key] == value for key, value in expected['mode'].items()),
              'unplug-internal-layout-unverified')
    state = sample['internal'].get('state', {}).get('_0', {})
    D.require(state.get('isBuiltIn') is True and state.get('isOnline') is True and state.get('isActive') is True
              and type(inner['id']) is int and inner['id'] > 0 and state.get('id') == inner['id']
              and state.get('hardwareIdentity') == hardware
              and all(str(uuid.UUID(state[key])) == expected['identity']
                      for key in ('identityUUID', 'reportedIdentityUUID')), 'unplug-internal-proof-unverified')


def physical_connection_marker_times(markers):
    actions = ('unplug-armed', 'unplug-confirmed', 'reconnect-armed', 'reconnect-confirmed')
    D.require(len(markers) == len(actions), 'unplug-markers-invalid')
    times = []
    for marker, action in zip(markers, actions):
        D.require(marker['type'] == 'manual-connection-marker' and marker['clock'] == 'mach_continuous_time/ns'
                  and marker['action'] == action, 'unplug-markers-invalid')
        times.append(D.CLOCK.uint(marker['continuousNs']))
    D.require(all(earlier < later for earlier, later in zip(times, times[1:])), 'unplug-markers-invalid')
    return times


def application_checkpoint(action, reply, events, requested_at, observed_at, deadline):
    """核验绑定采集器给出的请求后事件与最新App状态；人工确认和退出使用各自凭证。"""
    D.require(action in ('start', 'restore', 'confirm-user'), 'unsupported-application-checkpoint')
    D.require(all(type(value) is int for value in (requested_at, observed_at, deadline))
              and 0 <= requested_at <= observed_at < deadline, 'invalid-completion-window')
    expected = 'applied' if action == 'start' else 'manualConfiguration'
    D.require(isinstance(reply, dict) and reply.get('result') == 'status'
              and reply.get('sessionState') == {expected: {}}
              and reply.get('selectedMode') == reply.get('stateMode') == 'externalOnly'
              and reply.get('requiresExplicitActivation') is False, 'application-not-completed')
    stages = {'start': ('disableStarted', 'disableFinished'),
              'restore': ('restorationStarted', 'restorationVerified', 'pauseVerificationStarted', 'pauseVerificationFinished'),
              'confirm-user': ('configurationConfirmationStarted', 'configurationConfirmationFinished')}[action]
    D.require(isinstance(events, list), 'invalid-completion-events')
    position, previous = 0, requested_at
    for event in events:
        D.require(isinstance(event, dict) and event.get('type') == 'internal-lifecycle'
                  and event.get('role') == 'controller'
                  and event.get('clock') == 'mach_continuous_time/ns', 'invalid-completion-events')
        at, stage = event.get('continuousNs'), event.get('stage')
        D.require(type(at) is int and previous <= at <= observed_at and isinstance(stage, str) and stage in LIFECYCLE_STAGES,
                  'invalid-completion-events')
        previous = at
        D.require(event.get('succeeded') is not False and 'failureCode' not in event
                  and not stage.endswith(('Failed', 'Rejected'))
                  and stage not in ('firstConnectionInvalidation', 'sleepRequested'), 'completion-fault')
        if action == 'start':
            D.require(stage not in ('restorationStarted', 'enableStarted')
                      and (stage != 'enableBeginStarted' or event.get('operation') == 'disable'),
                      'unexpected-restoration')
        if action in ('restore', 'confirm-user'):
            D.require(stage not in ('disableStarted', 'disableFinished'), 'unexpected-disable')
        if action == 'confirm-user':
            D.require(stage not in ('restorationStarted', 'enableStarted', 'enableBeginStarted', 'originsStarted'),
                      'unexpected-confirmation-write')
        if stage == 'configurationConfirmationFinished':
            D.require(event.get('succeeded') is True, 'configuration-not-confirmed')
        if stage in stages:
            D.require(position < len(stages) and stage == stages[position], 'completion-event-order')
            if stage == 'disableFinished':
                D.require(event.get('succeeded') is True and event.get('operation') == 'disable',
                          'disable-not-confirmed')
            position += 1
    D.require(position == len(stages), 'completion-endpoint-missing')
    return True


CONNECTION_ENUMS = {
    'role': {'controller', 'helper', 'recoveryEntry', 'witness', 'observer'},
    'event': {'matched', 'interest', 'terminated', 'watchFailed'},
    'registryScope': {'unknown', 'target', 'other', 'expected-internal', 'identity-conflict'},
    'messageArgument': {'zero', 'one', 'two', 'other'},
    'messageClassification': {'protectionChanged', 'audioLinkStart', 'videoLinkStart', 'audioLinkStarted',
                              'videoLinkStarted', 'audioLinkStop', 'videoLinkStop', 'audioLinkStopped',
                              'videoLinkStopped', 'unknown'},
    'observedLocation': {'external', 'embedded', 'unavailable', 'other'},
    'disposition': {'registered', 'unchanged', 'revoked', 'controlledEmbeddedTermination',
                    'informational', 'pendingReconfiguration'},
    'scope': {'unknown', 'other', 'expected-internal'},
    'invalidationReason': {'cg-remove', 'cg-disabled'},
}
CONNECTION_CANDIDATE_ENUMS = {
    'role': {'unidentified', 'unregistered', 'registeredExternal', 'registeredEmbedded', 'retiredEmbedded'},
    'service': {'DCPAVDeviceProxy', 'DCPAVServiceProxy', 'DCPAVVideoInterfaceProxy'},
}


def anonymous_connection(event):
    D.require(isinstance(event, dict), 'invalid-connection-observation')
    kind = event.get('type')
    D.require(kind in ('connection-observation', 'display-connection-observation')
              and event.get('clock') == 'mach_continuous_time/ns', 'invalid-connection-observation')
    fields = {'role', 'observerStartedAtNanoseconds', 'continuousNs'}
    if kind == 'connection-observation':
        fields |= {'event', 'candidateOrdinal', 'registryScope', 'messageType', 'messageArgument',
                   'messageClassification', 'observedLocation', 'initial', 'disposition', 'invalidated'}
    else:
        fields |= {'flags', 'scope', 'invalidationReason'}
    result = {'type': kind, 'clock': 'mach_continuous_time/ns'}
    for key in fields & event.keys():
        value = event[key]
        if key in CONNECTION_ENUMS:
            D.require(type(value) is str and value in CONNECTION_ENUMS[key], 'invalid-connection-observation')
        elif key in ('initial', 'invalidated'):
            D.require(type(value) is bool, 'invalid-connection-observation')
        else:
            limit = 2**32 - 1 if key in ('flags', 'messageType') else 2**64 - 1
            D.require(type(value) is int and 0 <= value <= limit, 'invalid-connection-observation')
        result[key] = value
    required = {'role', 'continuousNs'} | ({'event', 'candidate', 'registryScope', 'disposition', 'invalidated'}
               if kind == 'connection-observation' else {'flags', 'scope'})
    D.require(required <= event.keys(), 'invalid-connection-observation')
    if kind == 'connection-observation':
        candidate = event['candidate']
        D.require(isinstance(candidate, dict) and 'role' in candidate, 'invalid-connection-observation')
        result['candidate'] = {}
        for key in CONNECTION_CANDIDATE_ENUMS.keys() & candidate.keys():
            value = candidate[key]
            D.require(type(value) is str and value in CONNECTION_CANDIDATE_ENUMS[key], 'invalid-connection-observation')
            result['candidate'][key] = value
    return result


def anonymous_invalidation(event):
    sources = {'cg-remove', 'cg-disabled', 'io-negative', 'io-role-conflict', 'io-candidate-changed',
               'controlled-link-budget-expired', 'controlled-link-reconfiguration-failed',
               'power-observer', 'protection-communication', 'debug-command'}
    D.require(event.get('type') == 'connection-invalidation' and event.get('clock') == 'mach_continuous_time/ns'
              and event.get('role') == 'controller' and type(event.get('source')) is str
              and event['source'] in sources, 'invalid-connection-invalidation')
    result = {key: event[key] for key in ('type', 'clock', 'role', 'source')}
    for key in ('observedAtNanoseconds', 'recoveryStartedAtNanoseconds'):
        if key in event:
            value = event[key]
            D.require(value is None or (type(value) is int and 0 <= value < 2**64), 'invalid-connection-invalidation')
            result[key] = value
    observed, started = result.get('observedAtNanoseconds'), result.get('recoveryStartedAtNanoseconds')
    D.require(observed is None or started is None or started <= observed, 'invalid-connection-invalidation')
    for key, kind in (('connection', 'connection-observation'), ('display', 'display-connection-observation')):
        if key in event:
            D.require(isinstance(event[key], dict) and event[key].get('type') == kind, 'invalid-connection-invalidation')
            result[key] = anonymous_connection(event[key])
    return result


def unplug_information_before_negative(events, native, started, endpoint):
    """Supply S7 evidence only inside an independently verified F5 session."""
    losses = [event for event in events if event.get('type') == 'connection-invalidation']
    markers = [event for event in native if event['stage'] == 'firstConnectionInvalidation']
    if len(losses) != 1 or len(markers) != 1:
        return False
    cause, marker = anonymous_invalidation(losses[0]), markers[0]
    source = cause['source']
    if source not in ('io-negative', 'cg-remove', 'cg-disabled'):
        return False
    key = 'connection' if source == 'io-negative' else 'display'
    negative = cause.get(key, {})
    epoch = negative.get('observerStartedAtNanoseconds')
    recovery, observed = cause.get('recoveryStartedAtNanoseconds'), cause.get('observedAtNanoseconds')
    arm = endpoint['faultEarliestNs']
    if not (marker['role'] == negative.get('role') == 'controller' and marker.get('invalidationSource') == source
            and all(type(t) is int for t in (epoch, recovery, observed))
            and marker['continuousNs'] == recovery and negative.get('continuousNs') == observed
            and started <= epoch < arm <= recovery <= observed <= endpoint['restorationVerifiedByNs']):
        return False
    if key == 'connection':
        if negative.get('invalidated') is not True or negative.get('disposition') != 'revoked':
            return False
    elif negative.get('invalidationReason') != source or negative.get('scope') != 'other':
        return False
    for event in events:
        if event.get('type') != 'connection-observation':
            continue
        info = anonymous_connection(event)
        candidate = info['candidate']
        if (info['role'] == 'controller' and info.get('observerStartedAtNanoseconds') == epoch
                and epoch < info['continuousNs'] < arm and info['event'] == 'interest'
                and info['registryScope'] in ('target', 'other') and info['disposition'] == 'informational'
                and not info['invalidated'] and candidate['role'] == 'registeredExternal'
                and 'service' in candidate and info.get('candidateOrdinal', 0) > 0
                and info.get('messageClassification') == 'protectionChanged'
                and info.get('messageType') == 0xe0115006 and info.get('messageArgument') in ('zero', 'one', 'two')
                and (key == 'display' or (negative['candidate'] == candidate
                     and negative.get('candidateOrdinal') == info['candidateOrdinal']))):
            return True
    return False


def anonymous_recovery_boundary(event):
    D.require(event.get('type') == 'internal-lifecycle' and event.get('clock') == 'mach_continuous_time/ns'
              and type(event.get('role')) is str and event['role'] in CONNECTION_ENUMS['role']
              and type(event.get('stage')) is str and event['stage'] in RECOVERY_ENABLE_BOUNDARIES
              and type(event.get('continuousNs')) is int and 0 <= event['continuousNs'] < 2**64,
              'invalid-recovery-boundary')
    fields = ('type', 'clock', 'role', 'stage', 'continuousNs', 'cgErrorCode')
    if 'cgErrorCode' in event:
        D.require(type(event['cgErrorCode']) is int and -(2**31) <= event['cgErrorCode'] < 2**31,
                  'invalid-recovery-boundary')
    return {key: event[key] for key in fields if key in event}


class LifecyclePipe:
    """消费启动器交付的独占stdout管道；只关闭自己的副本，不向进程发信号。"""
    def __init__(self, fd, connection_path=None):
        D.require(stat.S_ISFIFO(os.fstat(fd).st_mode), 'lifecycle-not-pipe')
        D.require(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY, 'lifecycle-not-readable')
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.pending = []
        self.error = None
        self.eof = False
        self.connection_file = None
        self.connection_context = None
        self.connection_count = 0
        self.connection_error = False
        self.thread = threading.Thread(target=self.read, daemon=False)
        self.fd = os.dup(fd)
        try:
            if connection_path is not None:
                self.connection_context = D.CLOCK.private_file(connection_path, create=True)
                self.connection_file = self.connection_context.__enter__()
            os.set_blocking(self.fd, False)
            self.thread.start()
        except BaseException:
            if self.connection_file is not None:
                self.connection_context.__exit__(None, None, None)
            os.close(self.fd)
            raise

    def read(self):
        buffer = b''
        reached_eof = False
        try:
            while not self.stop.is_set():
                if not select.select([self.fd], [], [], 0.1)[0]:
                    continue
                try:
                    chunk = os.read(self.fd, 4096)
                except BlockingIOError:
                    continue
                with self.lock:
                    if not chunk:
                        reached_eof = True
                        if buffer and self.error is None:
                            self.error = 'lifecycle-truncated'
                            self.connection_error = self.connection_file is not None
                        return
                    if self.error is not None:
                        continue  # Keep draining so diagnostic output cannot block the owner.
                    buffer += chunk
                    while b'\n' in buffer:
                        line, buffer = buffer.split(b'\n', 1)
                        D.require(len(line) <= 8192, 'lifecycle-line-too-large')
                        if not line.lstrip().startswith(b'{'):
                            D.require(b'internal-lifecycle' not in line
                                      and '内屏生命周期计时不可用'.encode() not in line, 'lifecycle-invalid-line')
                            continue
                        try:
                            event = json.loads(line)
                        except (ValueError, UnicodeError):
                            raise RuntimeError('lifecycle-invalid-line') from None
                        D.require(isinstance(event, dict), 'lifecycle-invalid-line')
                        if event.get('type') in ('connection-observation', 'display-connection-observation', 'connection-invalidation'):
                            if self.connection_file is not None:
                                try:
                                    D.require(self.connection_count < 4096, 'connection-observation-overflow')
                                    clean = anonymous_invalidation(event) if event['type'] == 'connection-invalidation' else anonymous_connection(event)
                                    self.connection_file.write(json.dumps(clean, separators=(',', ':')) + '\n')
                                    self.connection_file.flush()
                                    self.connection_count += 1
                                except (OSError, ValueError, RuntimeError):
                                    self.connection_error = True
                                    raise
                            continue
                        if (self.connection_file is not None and event.get('type') == 'internal-lifecycle'
                                and type(event.get('stage')) is str and event['stage'] in RECOVERY_ENABLE_BOUNDARIES):
                            try:
                                D.require(self.connection_count < 4096, 'connection-observation-overflow')
                                self.connection_file.write(json.dumps(anonymous_recovery_boundary(event), separators=(',', ':')) + '\n')
                                self.connection_file.flush()
                                self.connection_count += 1
                            except (OSError, ValueError, RuntimeError):
                                self.connection_error = True
                                raise
                        if 'stage' in event or event.get('type') == 'internal-lifecycle':
                            D.require(event.get('type') == 'internal-lifecycle', 'lifecycle-invalid-line')
                            D.require(len(self.pending) < 4096, 'lifecycle-overflow')
                            self.pending.append(event)
                    D.require(len(buffer) <= 8192, 'lifecycle-line-too-large')
        except (OSError, ValueError, RuntimeError):
            with self.lock:
                self.error = 'lifecycle-reader-failed'
                if self.connection_file is not None:
                    self.connection_error = True
            # No further writes are allowed once this is observed; keep the pipe drained until handoff.
            while not self.stop.is_set():
                try:
                    if select.select([self.fd], [], [], 0.1)[0] and not os.read(self.fd, 4096):
                        reached_eof = True
                        return
                except BlockingIOError:
                    continue
                except OSError:
                    return
        finally:
            if self.connection_file is not None:
                if not reached_eof:
                    self.connection_error = True
                try:
                    self.connection_file.flush()
                    os.fsync(self.connection_file.fileno())
                except (OSError, ValueError):
                    with self.lock:
                        self.connection_error = True
                        self.error = 'lifecycle-reader-failed'
                finally:
                    try:
                        self.connection_context.__exit__(None, None, None)
                    except (OSError, ValueError):
                        with self.lock:
                            self.connection_error = True
                            self.error = 'lifecycle-reader-failed'
                if self.connection_error:
                    print('connection-evidence-incomplete', file=sys.stderr, flush=True)
            with self.lock:
                self.eof = reached_eof

    def take(self):
        with self.lock:
            events, self.pending = self.pending, []
            return events, self.eof, self.error

    def close(self):
        if self.fd is None:
            return
        self.stop.set()
        self.thread.join(timeout=1)
        D.require(not self.thread.is_alive(), 'lifecycle-close-timeout')
        os.close(self.fd)
        self.fd = None


SLEEP_FLAGS = {'paused', 'resumeAfterWake', 'stopRequested', 'faulted', 'sleeping',
               'preparingForSleep', 'wakeRecoveryRequired', 'normalWakeReadiness'}


def sleep_context(value):
    D.require(isinstance(value, dict) and set(value) == SLEEP_FLAGS | {'cycle'}
              and type(value['cycle']) is int and 0 <= value['cycle'] < 2**64
              and all(type(value[key]) is bool for key in SLEEP_FLAGS), 'invalid-sleep-context')
    return dict(value)


class RecoveryBatchGate:
    def __init__(self, budget_directory, candidate, field_digest, binaries, now, read_process=None,
                 normal_wake_readiness=False, exit_only=False, confirmed_c_exit=False, stable_helper_loss=False,
                 physical_unplug=False, initial_owner_loss=False, initial_owner_complete=False,
                 wake_restoration_owner_loss=False, wake_owner_complete=False, applied_owner_loss=None,
                 sleep_stop=None, return_to_primary=False):
        D.require(type(normal_wake_readiness) is bool, 'invalid-normal-wake-readiness')
        D.require(type(exit_only) is bool and not (exit_only and normal_wake_readiness), 'invalid-exit-only')
        D.require(type(confirmed_c_exit) is bool and not (confirmed_c_exit and (exit_only or normal_wake_readiness)),
                  'invalid-confirmed-c-exit')
        D.require(type(stable_helper_loss) is bool and (not stable_helper_loss or exit_only),
                  'invalid-stable-helper-loss')
        D.require(type(physical_unplug) is bool and (not physical_unplug or (exit_only and not stable_helper_loss)),
                  'invalid-physical-unplug')
        D.require(type(initial_owner_loss) is bool
                  and (not initial_owner_loss or (exit_only and not stable_helper_loss and not physical_unplug)),
                  'invalid-initial-owner-loss')
        D.require(type(initial_owner_complete) is bool and (not initial_owner_complete
                  or (exit_only and not initial_owner_loss and not stable_helper_loss and not physical_unplug)),
                  'invalid-initial-owner-complete')
        D.require(type(wake_restoration_owner_loss) is bool and (not wake_restoration_owner_loss or
                  (normal_wake_readiness and not (exit_only or confirmed_c_exit))), 'invalid-wake-restoration-owner-loss')
        D.require(type(wake_owner_complete) is bool and (not wake_owner_complete or
                  (normal_wake_readiness and not (exit_only or confirmed_c_exit or wake_restoration_owner_loss))),
                  'invalid-wake-owner-complete')
        D.require(applied_owner_loss is None or (applied_owner_loss in ('first-success', 'stable') and exit_only
                  and not (stable_helper_loss or physical_unplug or initial_owner_loss or initial_owner_complete)),
                  'invalid-applied-owner-loss')
        self.applied_owner_loss = applied_owner_loss
        D.require(sleep_stop is None or (sleep_stop in ('manual-pause', 'wake-wait') and normal_wake_readiness
                  and not (wake_restoration_owner_loss or wake_owner_complete)), 'invalid-sleep-stop')
        self.sleep_stop = sleep_stop
        D.require(type(return_to_primary) is bool and (not return_to_primary or (exit_only and not (
                  stable_helper_loss or physical_unplug or initial_owner_loss or initial_owner_complete
                  or applied_owner_loss))), 'invalid-primary-return')
        self.return_to_primary = return_to_primary
        self.primary_request = None
        self.shared_candidate = any((stable_helper_loss, physical_unplug, initial_owner_loss, initial_owner_complete,
                                     applied_owner_loss, wake_restoration_owner_loss, wake_owner_complete,
                                     sleep_stop, return_to_primary))
        self.normal_wake_readiness = normal_wake_readiness
        self.exit_only = exit_only
        self.confirmed_c_exit = confirmed_c_exit
        self.stable_helper_loss = stable_helper_loss
        self.physical_unplug = physical_unplug
        self.initial_owner_loss = initial_owner_loss
        self.initial_owner_complete = initial_owner_complete
        self.wake_restoration_owner_loss = wake_restoration_owner_loss
        self.wake_owner_complete = wake_owner_complete
        self.complete_fault_at = None
        self.actions = CONFIRMED_C_EXIT_ACTIONS if confirmed_c_exit else (EXIT_ACTIONS if exit_only else ACTIONS)
        if initial_owner_loss or initial_owner_complete:
            self.actions = ('start',)
        if wake_owner_complete:
            self.actions = ACTIONS[:-1]
        if applied_owner_loss:
            self.actions = ('start', 'lose-owner')
        if sleep_stop == 'manual-pause':
            self.actions = PAUSED_SLEEP_ACTIONS
        if return_to_primary:
            self.actions = PRIMARY_RETURN_ACTIONS
        D.require(set(binaries) == set(ROLES), 'missing-role-binary')
        self.binaries = {role: dict(binding) for role, binding in binaries.items()}
        for binding in self.binaries.values():
            D.require(set(binding) == {'executable', 'sha256'}
                      and Path(binding['executable']).is_absolute()
                      and D.digest(binding['executable']) == binding['sha256'], 'candidate-binary-mismatch')
        D.require(len(field_digest) == 64 and all(c in '0123456789abcdef' for c in field_digest), 'invalid-field-binding')
        self.now = now
        self.read_process = read_process_identity if read_process is None else read_process
        self.started = now()
        D.require(type(self.started) is int and self.started >= 0, 'invalid-clock')
        self.deadline = self.started + 180 * D.NS
        self.last_time = self.started
        self.journal = D.Journal(budget_directory, str(uuid.UUID(candidate)), field_digest)
        self.native_budget_directory = None
        self.application_process = None
        self.configuration_visual_at = None
        self.configuration_dialog_started = False
        self.roles = {}
        self.owner_trace = None
        self.stream = None
        self.native_events = []
        self.request_event_start = 0
        self.native_disable_count = 0
        self.native_disable_pending = False
        self.next_action = self.confirmed_requests = 0
        self.sleep_request_at = self.wake = self.requested_at = None
        self.power_event = None
        self.verifying = False
        self.dispatched_controls = set()
        self.stopped = self.inflight = self.closed = False

    def launch_application(self, state_directory, boot_session, spawn=subprocess.Popen):
        """仅供获准的现场启动器调用；创建后一直保留管道与进程句柄供恢复交接。"""
        try:
            self.tick()
            D.require(self.application_process is None and self.stream is None and not self.roles,
                      'application-already-launched')
            D.require(Path(state_directory).is_absolute(), 'absolute-state-directory-required')
            state = D.private_directory(state_directory)
            D.require(not any(state.iterdir()), 'batch-state-not-empty')
            environment = os.environ.copy()
            environment.pop('EXTILUME_STABLE_HELPER_LOSS', None)
            environment.update(self.prepare_native_budget(boot_session))
            self.journal.append(dict(event='consume-before-application-launch'))
            self.tick()
            process = spawn([self.binaries['app']['executable'], '--recovery-batch', '--state-directory', str(state)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=environment, start_new_session=True)
            self.application_process = process
            self.stream = LifecyclePipe(process.stdout.fileno(), self.journal.path.with_suffix('.connections.jsonl'))
            self.bind('app', self.read_process(process.pid))
            return process
        except BaseException:
            self._latch_stop()
            raise

    def confirm_configuration_visual(self, spawn=subprocess.Popen, wait=lambda: time.sleep(.05), new_layout=False):
        process = None
        try:
            self.tick()
            D.require(not self.exit_only, 'exit-only-action')
            D.require(self.next_action == self.confirmed_requests == 2 and not self.inflight
                      and not self.configuration_dialog_started, 'visual-confirmation-order')
            self.check_roles(ROLES)
            self.configuration_dialog_started = True
            self.journal.append(dict(event='consume-before-configuration-dialog'))
            remaining = max(1, min(180, (self.deadline - self.last_time) // D.NS))
            process = spawn(['/usr/bin/osascript', '-e', D.CONFIRM_DIALOG, 'new-layout' if new_layout else 'before', str(remaining)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            while process.poll() is None:
                self.tick()
                wait()
            output, _ = process.communicate(timeout=.5)
            self.tick()
            self.check_roles(ROLES)
            D.require(process.returncode == 0 and isinstance(output, bytes) and len(output) <= 32,
                      'human-dialog-failed')
            answer = output.decode().strip()
            D.require(answer in ('normal', 'abnormal', 'rescue', 'cancel'), 'invalid-human-input')
            self.journal.append(dict(event='configuration-visual', answer=answer))
            D.require(answer == 'normal', 'configuration-not-visually-confirmed')
            self.tick()
            self.configuration_visual_at = self.last_time
            return True
        except BaseException:
            self._latch_stop()
            raise
        finally:
            if process is not None:
                try:
                    if process.poll() is None:
                        process.terminate()  # Only this task-owned dialog, never a display controller.
                        process.wait(timeout=1)
                except (OSError, subprocess.SubprocessError):
                    self._latch_stop()
                    raise RuntimeError('dialog-cleanup-unconfirmed') from None
                finally:
                    if process.stdout is not None:
                        process.stdout.close()

    def wait_for_standby(self, wait=lambda: time.sleep(.05), run=subprocess.run):
        try:
            D.require(self.application_process is not None and self.next_action == 0, 'standby-order')
            path = self.native_budget_directory / 'app-process.json'
            while not path.exists():
                self.tick()
                wait()
            self.bind_registered_process('app')
            while True:
                reply = self.control_application('status', run)
                D.require(reply.get('sessionState') == {'waiting': {}}
                          and reply.get('selectedMode') == 'externalOnly'
                          and reply.get('requiresExplicitActivation') is True, 'application-not-in-standby')
                if reply.get('stateMode') == 'externalOnly':
                    self.check_app_actions('standby', reply)
                    return reply
                self.tick()
                wait()
        except BaseException:
            self._latch_stop()
            raise

    def bind_registered_process(self, role):
        try:
            self.tick()
            D.require(self.native_budget_directory is not None and role in ROLES, 'native-registration-missing')
            value = D.CLOCK.load_private(self.native_budget_directory / (role + '-process.json'))
            D.require(isinstance(value, dict) and set(value) == {'pid', 'startSeconds', 'startMicroseconds'},
                      'invalid-process-registration')
            D.require(all(type(value[key]) is int for key in value), 'invalid-process-registration')
            observed = self.read_process(value['pid'])
            D.require(all(observed[key] == value[key] for key in value), 'stale-process-registration')
            if role in self.roles:
                D.require(process_key(observed) == process_key(self.roles[role]), 'process-reused-or-changed')
            else:
                self.bind(role, observed)
            self.tick()
            return observed
        except BaseException:
            self._latch_stop()
            raise

    def _latch_stop(self):
        self.stopped = True
        self.stop_native_budget()

    def stop_native_budget(self, exclusive=False):
        if self.native_budget_directory is None:
            return
        path = self.native_budget_directory / 'stopped'
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            D.require(not exclusive, 'native-budget-already-stopped')
            return
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        fd = os.open(self.native_budget_directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def prepare_native_budget(self, boot_session):
        """返回候选App专用环境；启动器必须传递，不能更新日常App环境。"""
        try:
            self.tick()
            D.require(not self.roles and self.next_action == 0 and self.native_budget_directory is None,
                      'native-budget-order')
            boot_session = str(uuid.UUID(boot_session))
            path = self.journal.path.with_suffix('.native')
            path.mkdir(mode=0o700)
            self.native_budget_directory = path
            with D.CLOCK.private_file(path / 'policy.json', create=True) as output:
                policy = dict(bootSession=boot_session, started=self.started, deadline=self.deadline)
                if self.exit_only or self.confirmed_c_exit:
                    policy['exitOnly'] = True
                if self.normal_wake_readiness:
                    policy['normalWakeReadiness'] = True
                if self.sleep_stop:
                    policy['noWakeDisable'] = True
                if self.return_to_primary:
                    policy['returnToPrimary'] = True
                if self.stable_helper_loss:
                    policy['stableHelperLoss'] = True
                if self.physical_unplug:
                    policy['physicalUnplug'] = True
                if self.initial_owner_loss:
                    policy['initialOwnerLoss'] = True
                if self.initial_owner_complete:
                    policy['initialOwnerCompleteObservation'] = True
                if self.wake_restoration_owner_loss:
                    policy['wakeRestorationOwnerObservation'] = True
                if self.wake_owner_complete:
                    policy['wakeOwnerCompleteObservation'] = True
                if self.applied_owner_loss:
                    policy['appliedOwnerLoss'] = self.applied_owner_loss
                json.dump(policy, output)
                output.flush()
                os.fsync(output.fileno())
            for directory in (path, path.parent):
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            self.journal.append(dict(event='native-budget-prepared'))
            self.tick()
            environment = {'EXTILUME_RECOVERY_BATCH_DIRECTORY': str(path)}
            if self.stable_helper_loss:
                environment['EXTILUME_STABLE_HELPER_LOSS'] = '1'
            return environment
        except BaseException:
            self._latch_stop()
            raise

    def tick(self):
        try:
            D.require(not self.closed and not self.stopped, 'batch-stopped')
            events, eof, error = self.stream.take() if self.stream else ([], False, None)
            current = self.now()
            D.require(type(current) is int and self.last_time <= current < self.deadline, 'batch-deadline')
            self.last_time = current
            for event in events:
                self._record_lifecycle(event)
            D.require(error is None, 'lifecycle-reader-failed')
            D.require(not eof or self.next_action == len(self.actions), 'lifecycle-unexpected-eof')
        except BaseException:
            self._latch_stop()
            raise

    def attach_stream(self, fd):
        try:
            self.tick()
            D.require(self.stream is None and self.next_action == 0 and 'app' in self.roles,
                      'lifecycle-attachment-order')
            self.stream = LifecyclePipe(fd, self.journal.path.with_suffix('.connections.jsonl'))
        except BaseException:
            self._latch_stop()
            raise

    def _record_lifecycle(self, event, *, helper_loss_started=None, unplug_started=None):
        D.require(isinstance(event, dict) and event.get('type') == 'internal-lifecycle'
                  and event.get('clock') == 'mach_continuous_time/ns'
                  and event.get('role') in ('controller', 'helper', 'witness', 'observer', 'recoveryEntry'),
                  'invalid-lifecycle-event')
        at, stage = event.get('continuousNs'), event.get('stage')
        D.require(type(at) is int and self.started <= at <= self.last_time and isinstance(stage, str) and stage in LIFECYCLE_STAGES,
                  'invalid-lifecycle-event')
        D.require(len(self.native_events) < 4096, 'lifecycle-overflow')
        observed = dict(event='native-observed', role=event['role'], stage=stage, continuousNs=at)
        if 'sleepContext' in event:
            D.require(event['role'] == 'controller', 'invalid-sleep-context')
            observed['sleepContext'] = sleep_context(event['sleepContext'])
        if stage in ('powerAcknowledgementFinished', 'powerAcknowledged') and 'succeeded' in event:
            D.require(type(event['succeeded']) is bool, 'invalid-power-acknowledgement')
            observed['succeeded'] = event['succeeded']
        if 'failureCode' in event:
            code = event['failureCode']
            observed['failureCode'] = code if type(code) is str and code in NATIVE_FAILURE_CODES else 'unclassified'
        source = event.get('invalidationSource')
        if stage == 'firstConnectionInvalidation' and source in ('protection-communication', 'io-negative', 'cg-remove', 'cg-disabled'):
            observed['invalidationSource'] = source
        if 'recoveryTopology' in event:
            counts = event['recoveryTopology']
            D.require(isinstance(counts, dict) and set(counts) == {
                'onlineDisplayCount', 'activeDisplayCount', 'activeBuiltInCount', 'activePhysicalCount', 'activeOtherCount'}
                and all(type(value) is int and value >= 0 for value in counts.values())
                and counts['activeDisplayCount'] == sum(counts[key] for key in (
                    'activeBuiltInCount', 'activePhysicalCount', 'activeOtherCount')), 'invalid-topology-counts')
            observed['recoveryTopology'] = dict(counts)
        self.native_events.append(event)
        self.journal.append(observed)
        D.require(not (self.exit_only or self.confirmed_c_exit) or stage not in {
            'sleepRequested', 'sleepWaitFinished', 'powerAcknowledged', 'powerAcknowledgementStarted',
            'powerAcknowledgementFinished', 'systemHasPoweredOn', 'wakeTopologyCheckStarted',
            'wakeTopologyWaiting', 'wakeTopologyReady', 'wakeTopologyRejected'}, 'exit-only-power-event')
        expected_helper_loss = (helper_loss_started is not None and self.stable_helper_loss and self.stopped
                                and event['role'] == 'controller' and at >= helper_loss_started
                                and event.get('invalidationSource') == 'protection-communication')
        expected_unplug = (unplug_started is not None and self.physical_unplug and self.stopped and at >= unplug_started
                           and event['role'] in ('controller', 'helper')
                           and ((stage == 'firstConnectionInvalidation' and source in ('io-negative', 'cg-remove', 'cg-disabled'))
                                or (stage == 'layoutRestoreRejected' and event.get('recoveryLayout', {}).get('isBaselineDisplaySubset') is True)
                                or (stage == 'restorationFailed' and event.get('failureCode') in (
                                    'recovery-unfinished-transaction', 'recovery-unresolved-source'))))
        D.require(expected_unplug or (event.get('succeeded') is not False and 'failureCode' not in event
                  and not stage.endswith(('Failed', 'Rejected')) and (stage != 'firstConnectionInvalidation' or expected_helper_loss)),
                  'native-fault')
        D.require(stage != 'helperFaultExitObserved'
                  or (self.stable_helper_loss and self.stopped and event['role'] == 'controller'),
                  'unexpected-helper-fault-exit')
        D.require(stage != 'initialOwnerFaultExitObserved'
                  or (self.initial_owner_loss and self.next_action == 1 and self.requested_at is not None
                      and at >= self.requested_at and event['role'] == 'controller'),
                  'unexpected-initial-owner-fault-exit')
        if stage == 'appliedOwnerFaultExitObserved':
            D.require(self.applied_owner_loss and self.next_action == 2 and self.complete_fault_at is not None
                      and self.native_disable_count == 1 and not self.native_disable_pending
                      and event['role'] == 'controller' and self.complete_fault_at <= at < self.complete_fault_at + 10 * D.NS
                      and sum(item['stage'] == stage for item in self.native_events) == 1, 'unexpected-applied-owner-exit')
        if stage in ('initialOwnerCompleteFaultExitObserved', 'wakeOwnerCompleteFaultExitObserved'):
            scoped = self.initial_owner_complete if stage == 'initialOwnerCompleteFaultExitObserved' else (
                self.wake_owner_complete and self.next_action == 4 and self.native_disable_count == 2)
            D.require(scoped and self.complete_fault_at is not None
                      and event['role'] == 'controller' and self.native_disable_pending
                      and self.complete_fault_at <= at < self.complete_fault_at + 10 * D.NS,
                      'unexpected-initial-owner-complete-exit')
            self.native_disable_pending = False
        if stage == 'wakeRestorationOwnerFaultExitObserved':
            D.require(self.wake_restoration_owner_loss and self.complete_fault_at is not None
                      and event['role'] == 'controller' and self.next_action == len(self.actions)
                      and self.native_disable_count == 2 and not self.native_disable_pending
                      and self.complete_fault_at <= at < self.complete_fault_at + 10 * D.NS,
                      'unexpected-wake-restoration-owner-exit')
        D.require(not self.initial_owner_loss or stage not in {
            'disableStarted', 'disableFinished', 'enableStarted', 'enableFinished', 'originsStarted', 'originsFinished',
            'enableConfigureStarted', 'enableCompleteStarted', 'recoveryEnableNativeStarted'},
            'initial-owner-unexpected-display-write')
        if stage == 'systemHasPoweredOn' and event['role'] == 'controller':
            D.require(self.actions[self.next_action - 1] == 'sleep' and self.sleep_request_at is not None
                      and at >= self.sleep_request_at, 'unexpected-native-wake')
            if self.wake is None:
                self.wake = at
                if not self.normal_wake_readiness:
                    self.deadline = min(self.deadline, at + 10 * D.NS)
                self.journal.append(dict(event='wake-boundary', continuousNs=at))
            else:
                D.require(at >= self.wake, 'invalid-wake-boundary')
            D.require(self.last_time < self.deadline, 'batch-deadline')
        if stage == 'disableStarted':
            was_pending = self.native_disable_pending
            self.native_disable_pending = True
            self.native_disable_count += 1
            self.journal.append(dict(event='native-disable-observed', count=self.native_disable_count))
            first = (self.native_disable_count == 1 and self.next_action == 1
                     and self.requested_at is not None and at >= self.requested_at)
            reapply = (not (self.exit_only or self.confirmed_c_exit or self.sleep_stop) and self.native_disable_count == 2 and self.next_action == 4
                       and self.wake is not None and at >= self.wake)
            D.require(event['role'] == 'controller' and event.get('operation') == 'disable'
                      and not was_pending and (first or reapply), 'native-disable-outside-budget')
            self.native_disable_pending = True
        elif stage == 'disableFinished':
            D.require(event['role'] == 'controller' and event.get('operation') == 'disable'
                      and event.get('succeeded') is True and self.native_disable_pending, 'native-disable-unpaired')
            self.native_disable_pending = False

    def bind(self, role, observed):
        try:
            self.tick()
            D.require(role in ROLES and role not in self.roles, 'role-already-bound')
            key = process_key(observed)
            D.require(observed['executable'] == self.binaries[role]['executable'], 'role-image-mismatch')
            D.require(all(observed['pid'] != value['pid'] for value in self.roles.values()), 'role-pid-alias')
            parent = {'owner': 'app', 'helper': 'owner'}.get(role)
            if parent:
                D.require(parent in self.roles and observed['parentPID'] == self.roles[parent]['pid'], 'role-parent-mismatch')
            D.require(process_key(self.read_process(observed['pid'])) == key, 'process-reused-or-changed')
            D.require(D.digest(observed['executable']) == self.binaries[role]['sha256'], 'candidate-binary-mismatch')
            self.journal.append(dict(event='role-bound', role=role))
            self.roles[role] = dict(observed)
            self.tick()
        except BaseException:
            self._latch_stop()
            raise

    @contextmanager
    def observe_traced_owner(self, debugserver):
        D.require((self.initial_owner_complete or self.wake_restoration_owner_loss or self.wake_owner_complete)
                  and self.owner_trace is None,
                  'owner-complete-trace-unavailable')
        # Darwin temporarily reports the LLDB debugserver as the traced owner's parent.
        self.owner_trace = dict(traced_owner_parent(self.roles['owner'], debugserver, self.read_process))
        try:
            self.check_roles(('owner',))
            yield
        finally:
            self.owner_trace = None

    def check_recovering_helper(self):
        # Only a read-only witness may be attributed to a helper adopted after owner exit.
        helper = self.roles['helper']
        actual = self.read_process(helper['pid'])
        if actual['parentPID'] != helper['parentPID']:
            D.require((self.initial_owner_loss or self.initial_owner_complete or self.wake_owner_complete
                       or self.wake_restoration_owner_loss or self.applied_owner_loss)
                      and actual['parentPID'] == 1 and process_has_exited(self.roles['owner']),
                      'process-reused-or-changed')
            helper = dict(helper, parentPID=1)
        D.require(process_key(actual) == process_key(helper), 'process-reused-or-changed')
        D.require(D.digest(helper['executable']) == self.binaries['helper']['sha256'], 'candidate-binary-mismatch')

    def check_roles(self, roles):
        for role in roles:
            D.require(role in self.roles, 'role-not-bound')
            binding = self.roles[role]
            expected = binding
            if role == 'owner' and self.owner_trace is not None:
                tracer = self.owner_trace
                info = _query_process_info(binding['pid'])
                # PROC_FLAG_TRACED from sys/proc_info.h.
                D.require(info is not None and info.flags & 2 and self.read_process(tracer['pid']) == tracer,
                          'owner-complete-tracer-unbound')
                expected = dict(binding, parentPID=tracer['pid'])
            D.require(process_key(self.read_process(binding['pid'])) == process_key(expected), 'process-reused-or-changed')
            D.require(D.digest(binding['executable']) == self.binaries[role]['sha256'], 'candidate-binary-mismatch')

    def request(self, action, send, verify):
        try:
            self.tick()
            D.require(not self.inflight and self.next_action < len(self.actions)
                      and action == self.actions[self.next_action], 'action-order-or-quota')
            D.require(callable(send) and callable(verify), 'missing-action-adapter')
            required = ('app',) if action == 'start' or (self.return_to_primary and action == 'stop') else ROLES
            self.check_roles(required)
            self.tick()
            # Durable consumption precedes dispatch; failure or a late result never refunds it.
            self.journal.append(dict(event='consume-before-request', action=action))
            if action == 'sleep':
                self.sleep_request_at = self.last_time
            self.next_action += 1
            self.inflight = True
            self.tick()
            self.requested_at = self.last_time
            self.request_event_start = len(self.native_events)
            if self.native_budget_directory is not None and (action == 'start' or (action == 'sleep' and not self.sleep_stop)):
                name = 'initial-authorized.json' if action == 'start' else 'wake-authorized.json'
                with D.CLOCK.private_file(self.native_budget_directory / name, create=True) as output:
                    json.dump(self.requested_at, output)
                    output.flush()
                    os.fsync(output.fileno())
                fd = os.open(self.native_budget_directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                self.tick()
            result = send()
            self.tick()
            D.require(result is True, 'action-not-accepted')
            self.journal.append(dict(event='action-accepted', action=action))
            self.tick()
            self.verifying = True
            D.require(verify() is True, 'action-not-confirmed')
            self.tick()
            if self.stream is not None and action in ('start', 'restore', 'confirm-user', 'sleep'):
                expected_count = 0 if self.initial_owner_loss else 2 if action == 'sleep' and not self.sleep_stop else 1
                D.require(self.native_disable_count == expected_count and not self.native_disable_pending,
                          'native-disable-incomplete')
            if action not in ('stop', 'lose-owner') and not (self.initial_owner_loss or self.initial_owner_complete
                                         or (action == 'sleep' and self.wake_owner_complete)):
                self.check_roles(('app',) if action == 'primary' else ROLES)
            self.tick()
            self.journal.append(dict(event='action-confirmed', action=action))
            self.tick()
            self.confirmed_requests += 1
        except BaseException:
            self._latch_stop()
            raise
        finally:
            self.inflight = self.verifying = False

    def control_application(self, action, run=subprocess.run):
        try:
            self.tick()
            reading = action == 'status'
            commands = {'start': 'apply-externalOnly', 'restore': 'restore-for-configuration',
                        'confirm-user': 'confirm-configuration', 'primary': 'apply-externalPrimary', 'stop': 'quit'}
            D.require((reading and (self.verifying or (self.next_action == 0 and 'app' in self.roles)))
                      or (self.inflight and self.next_action > 0 and not self.verifying
                          and action in commands and action == self.actions[self.next_action - 1]),
                      'control-outside-request')
            if action == 'confirm-user':
                D.require(self.configuration_visual_at is not None, 'configuration-needs-human-confirmation')
            if action == 'primary':
                D.require(self.return_to_primary and self.primary_request is not None
                          and self.primary_request['requestedAtNanoseconds'] == self.requested_at
                          and D.CLOCK.load_private(self.native_budget_directory / 'primary-authorized.json')
                          == self.primary_request, 'primary-permit-unbound')
            self.check_roles(('app',))
            app = self.roles['app']
            target = f"{app['pid']}:{app['startSeconds']}:{app['startMicroseconds']}"
            args = [app['executable'], '--control', 'status' if reading else commands[action]]
            if not reading:
                args.append('--allow-display-write')
            args += ['--target-process', target]
            if not reading:
                D.require(action not in self.dispatched_controls, 'control-already-dispatched')
                self.journal.append(dict(event='control-dispatch', action=action))
                self.dispatched_controls.add(action)
            self.tick()
            response = run(args, capture_output=True, timeout=min(10, (self.deadline - self.last_time) / D.NS))
            self.tick()
            if action != 'stop':
                self.check_roles(('app',))
            self.tick()
            D.require(response.returncode == 0 and isinstance(response.stdout, bytes)
                      and len(response.stdout) <= 65536, 'application-control-unconfirmed')
            reply = json.loads(response.stdout)
            D.require(isinstance(reply, dict) and reply.get('result') == ('status' if reading else 'accepted'),
                      'application-control-unconfirmed')
            return reply
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            self._latch_stop()
            raise RuntimeError('application-control-unconfirmed') from None
        except BaseException:
            self._latch_stop()
            raise

    def require_app_actions(self, phase, actions):
        expected = {'quit'} if phase in ('wake-wait', 'wake-applying') else {'apply-externalOnly', 'quit'}
        if self.return_to_primary:
            expected.add('apply-externalPrimary')
        if phase in ('start', 'wake', 'before-fault', 'before-primary'):
            expected.add('restore-for-configuration')
        elif phase in ('restore', 'confirm-user', 'manual-pause'):
            expected.update(('retry', 'confirm-configuration'))
        D.require(isinstance(actions, list) and len(actions) == len(expected)
                  and all(type(item) is str for item in actions) and set(actions) == expected,
                  'application-actions-unbound')

    def check_app_actions(self, phase, reply):
        if not self.shared_candidate:
            return
        actions = reply.get('actions')
        self.require_app_actions(phase, actions)
        self.journal.append(dict(event='application-checkpoint', phase=phase, continuousNs=self.last_time,
            sessionState=reply['sessionState'], selectedMode=reply['selectedMode'], stateMode=reply['stateMode'],
            requiresExplicitActivation=reply['requiresExplicitActivation'], actions=actions))

    def verify_wake_states(self, reply):
        # Polls may skip the entire reapplication. Bind each rendered state to this sleep's native event.
        expected = [('sleepRequested', 'wakeRecovery', 'wake-wait'),
                    ('pauseVerificationFinished', 'manualConfiguration', 'manual-pause'),
                    ('wakeReapplicationStarted', 'applying', 'wake-applying'),
                    ('disableFinished', 'applied', 'wake')]
        count = {'wake-wait': 1, 'manual-pause': 2}.get(self.sleep_stop, 3 if self.wake_owner_complete else 4)
        stages = [step[0] for step in expected]
        events = [e for e in self.native_events[self.request_event_start:]
                  if e['role'] == 'controller' and e['stage'] in stages]
        states = reply.get('wakeStates')
        D.require([e['stage'] for e in events] == stages[:count] and isinstance(states, list)
                  and (len(states) == count or (self.wake_owner_complete and 0 < len(states) < count))
                  and reply.get('result') == 'status', 'wake-application-history-missing')
        previous = self.requested_at
        for index, (native, observed, (_, state, phase)) in enumerate(zip(events, states, expected)):
            upper = events[index + 1]['continuousNs'] if index + 1 < count else self.last_time
            D.require(isinstance(observed, dict) and set(observed) == {'continuousNs', 'sessionState', 'stateMode',
                      'selectedMode', 'requiresExplicitActivation', 'appliedCheckmark', 'actions'}
                      and type(observed['continuousNs']) is int
                      and self.requested_at <= native['continuousNs'] <= observed['continuousNs'] <= upper <= self.last_time
                      and previous <= observed['continuousNs'] and observed['sessionState'] == {state: {}}
                      and observed['stateMode'] == observed['selectedMode'] == 'externalOnly'
                      and observed['requiresExplicitActivation'] is False
                      and observed['appliedCheckmark'] is (state == 'applied'), 'wake-application-history-unbound')
            self.require_app_actions(phase, observed['actions'])
            previous = observed['continuousNs']
        D.require(all(reply.get(key) == states[-1][key] for key in ('sessionState', 'stateMode', 'selectedMode', 'actions'))
                  and reply.get('requiresExplicitActivation') is False, 'wake-application-history-changed')
        if len(states) < count:
            return False
        self.journal.append(dict(event='verified-wake-application', states=states))
        return True

    def verify_application(self, action, reply, events=None):
        try:
            self.tick()
            D.require(self.inflight and self.verifying and action == self.actions[self.next_action - 1],
                      'no-matching-pending-action')
            if self.stream is not None:
                D.require(events is None, 'lifecycle-input-override')
                events = [event for event in self.native_events[self.request_event_start:] if event['role'] == 'controller'
                          and event['continuousNs'] >= self.requested_at]
            verified = application_checkpoint(action, reply, events, self.requested_at, self.last_time, self.deadline)
            self.check_app_actions(action, reply)
            return verified
        except BaseException:
            self._latch_stop()
            raise

    def observe_wake(self, at):
        try:
            self.tick()
            D.require(not (self.exit_only or self.confirmed_c_exit), 'exit-only-power-event')
            D.require(self.sleep_request_at is not None and self.wake is None
                      and type(at) is int and self.sleep_request_at <= at <= self.last_time,
                      'invalid-wake-boundary')
            self.wake = at
            if not self.normal_wake_readiness:
                self.deadline = min(self.deadline, at + 10 * D.NS)
            self.journal.append(dict(event='wake-boundary', continuousNs=at))
            self.tick()
        except BaseException:
            self._latch_stop()
            raise

    def observe_power(self, event, boot_session):
        try:
            self.tick()
            D.require(not (self.exit_only or self.confirmed_c_exit), 'exit-only-power-event')
            D.require(self.actions[self.next_action - 1] == 'sleep' and self.power_event is None and self.sleep_request_at is not None,
                      'unexpected-power-event')
            sleep = D.CLOCK.uint(event['willSleepAtNanoseconds'])
            wake = D.CLOCK.uint(event['didWakeAtNanoseconds'])
            D.require(str(uuid.UUID(event['bootSession'])) == str(uuid.UUID(boot_session))
                      and self.sleep_request_at <= sleep < wake <= self.last_time, 'invalid-power-event')
            self.power_event = event
            if not self.normal_wake_readiness:
                self.deadline = min(self.deadline, wake + 10 * D.NS)
            self.journal.append(dict(event='power-pair-observed', sleepAt=sleep, wakeAt=wake))
            self.tick()
        except BaseException:
            self._latch_stop()
            raise

    def verify_sleep_interval(self, before, after, evidence, probe_sha256):
        self.tick()
        D.require(not (self.exit_only or self.confirmed_c_exit), 'exit-only-power-event')
        D.require(self.inflight and self.verifying and self.actions[self.next_action - 1] == 'sleep' and self.power_event is not None
                  and self.wake is not None, 'sleep-checkpoint-order')
        assessment = D.CLOCK.compare(before, after, evidence)
        self.journal.append(dict(event='sleep-measurement', assessment=assessment))
        D.require(evidence['intervals'][0]['powerEvent'] == self.power_event, 'wake-marker-mismatch')
        D.require(before['probeSHA256'] == probe_sha256
                  and self.started <= D.CLOCK.native_bounds(before['before'])[0]
                  and D.CLOCK.native_bounds(before['after'])[1] <= self.sleep_request_at
                  and D.CLOCK.native_bounds(after['after'])[1] <= self.last_time, 'sleep-capture-outside-batch')
        D.require(assessment['measurementSupported'] is True, 'real-sleep-unproved')

    def verify_wake_preparation(self, preparation, consumed=None):
        wake = D.CLOCK.uint(preparation['wakeAtNanoseconds'])
        ready = D.CLOCK.uint(preparation['configurationReadyAtNanoseconds'])
        prepared = D.CLOCK.uint(preparation['readyAtNanoseconds'])
        stages = ['sleepRequested', 'systemHasPoweredOn', 'wakeTopologyReady', 'pauseVerificationFinished']
        if consumed is not None:
            stages.append('disableStarted')
        events = [e for e in self.native_events[self.request_event_start:] if e['role'] == 'controller'
                  and e['stage'] in (*stages, 'disableStarted', 'disableFinished', 'restorationStarted')]
        D.require(self.wake_owner_complete and self.wake == wake and self.power_event is not None
                  and [e['stage'] for e in events] == stages
                  and self.requested_at <= events[0]['continuousNs'] <= events[1]['continuousNs'] == wake
                  <= events[2]['continuousNs'] <= ready <= events[3]['continuousNs'] <= prepared <= self.last_time
                  and (consumed is None or prepared <= consumed <= events[4]['continuousNs'] <= self.last_time),
                  'wake-owner-preparation-unbound')

    def verify_sleep(self, before, after, evidence, reply, probe_sha256):
        try:
            self.verify_sleep_interval(before, after, evidence, probe_sha256)
            D.require(reply.get('result') == 'status' and reply.get('sessionState') == {'applied': {}}
                      and reply.get('selectedMode') == reply.get('stateMode') == 'externalOnly'
                      and reply.get('requiresExplicitActivation') is False, 'wake-reapplication-unconfirmed')
            self.check_app_actions('wake', reply)
            if self.wake_restoration_owner_loss:
                self.verify_wake_states(reply)
            readiness = ('wakeTopologyReady', 'pauseVerificationFinished') if self.normal_wake_readiness else (
                'restorationStarted', 'restorationVerified')
            required = iter(('sleepRequested', 'systemHasPoweredOn', *readiness, 'disableStarted', 'disableFinished'))
            stage = next(required)
            for event in self.native_events[self.request_event_start:]:
                if event['role'] == 'controller' and event['stage'] == stage:
                    stage = next(required, None)
                    if stage is None:
                        break
            D.require(stage is None and self.native_disable_count == 2 and not self.native_disable_pending,
                      'wake-reapplication-endpoint-missing')
            self.tick()
            return True
        except BaseException:
            self._latch_stop()
            raise

    def verify_exit(self, expected_snapshot, expected_hardware, snapshots, internal_reply,
                    has_exited=process_has_exited):
        try:
            self.tick()
            D.require(self.inflight and self.verifying and self.next_action == len(self.actions), 'exit-checkpoint-order')
            self.verify_restoration(expected_snapshot, expected_hardware, snapshots, internal_reply,
                                    self.primary_request['requestedAtNanoseconds'] if self.return_to_primary else self.requested_at,
                                    self.last_time, has_exited)
            self.journal.append(dict(event='independent-exit-verified'))
            self.tick()
            return True
        except BaseException:
            self._latch_stop()
            raise

    def verify_sleep_stop(self, original):
        """在管道 EOF 后核对受理时的代次、意图与最终责任，事件顺序取各角色实际采样时间。"""
        waiting = self.sleep_stop == 'wake-wait'
        D.require(self.sleep_stop and self.stream.eof and self.confirmed_requests == len(self.actions)
                  and self.native_disable_count == 1 and not self.native_disable_pending
                  and self.sleep_request_at is not None and self.wake is not None
                  and not any(os.path.lexists(self.native_budget_directory / name)
                              for name in ('wake-authorized.json', 'wake-consumed.json')),
                  'sleep-stop-quota-unbound')
        events = self.native_events

        def one(role, stage, **flags):
            matches = [e for e in events if e['role'] == role and e['stage'] == stage]
            D.require(len(matches) == 1, 'sleep-stop-stage-unbound')
            event = matches[0]
            if flags:
                c = sleep_context(event.get('sleepContext'))
                D.require(not c['faulted'] and all(c[k] == v for k, v in flags.items()),
                          'sleep-stop-intent-unbound')
            if stage == 'powerAcknowledged':
                D.require(event.get('succeeded') is True, 'sleep-stop-ack-unbound')
            return event['continuousNs']

        for role in ('controller', 'helper'):
            flags = dict(cycle=1, paused=True, resumeAfterWake=waiting, normalWakeReadiness=waiting,
                         stopRequested=False, wakeRecoveryRequired=True) if role == 'controller' else {}
            requested = one(role, 'sleepRequested', **dict(flags, sleeping=True, preparingForSleep=True) if flags else {})
            ack = one(role, 'powerAcknowledged', **dict(flags, sleeping=True, preparingForSleep=False) if flags else {})
            wake = one(role, 'systemHasPoweredOn', **dict(flags, sleeping=False, preparingForSleep=False) if flags else {})
            D.require(self.sleep_request_at <= requested <= ack < wake <= self.requested_at,
                      'sleep-stop-power-order')
        pause = one('controller', 'manualPauseRequested', cycle=0, resumeAfterWake=False, stopRequested=False)
        stop = one('controller', 'stopRequested', cycle=1, stopRequested=True, resumeAfterWake=False,
                   sleeping=False, normalWakeReadiness=False)
        D.require(pause <= self.sleep_request_at < self.wake <= self.requested_at <= stop <= self.last_time
                  and not any(e['stage'] == 'wakeReapplicationStarted' for e in events),
                  'sleep-stop-action-order')
        if waiting:
            received = one('controller', 'stopWhileWakeWaiting', cycle=1, normalWakeReadiness=True,
                           resumeAfterWake=True, stopRequested=False, sleeping=False, wakeRecoveryRequired=True)
            D.require(self.requested_at <= received <= stop
                      and any(e['role'] == 'controller' and e['stage'] == 'wakeTopologyWaiting'
                              and self.wake <= e['continuousNs'] <= self.requested_at
                              and sleep_context(e.get('sleepContext'))['cycle'] == 1 for e in events)
                      and not any(e['stage'] == 'wakeTopologyReady' for e in events),
                      'wake-wait-stop-missed')
        else:
            pauses = [e for e in events if e['role'] == 'controller' and e['stage'] == 'pauseVerificationFinished']
            D.require(len(pauses) == 2 and pause <= pauses[0]['continuousNs'] <= self.sleep_request_at
                      and self.wake <= pauses[1]['continuousNs'] < self.wake + 60 * D.NS
                      and pauses[1]['continuousNs'] <= self.requested_at
                      and not any(e['stage'] in ('configurationConfirmationStarted', 'stopWhileWakeWaiting') for e in events),
                      'manual-pause-not-preserved')
            if any(e['stage'] in ('wakeTopologyWaiting', 'wakeTopologyReady') for e in events):
                ready = one('controller', 'wakeTopologyReady', **dict(flags, sleeping=False, preparingForSleep=False))
                D.require(self.wake <= ready <= pauses[1]['continuousNs']
                          and all(self.wake <= e['continuousNs'] <= ready for e in events
                                  if e['stage'] == 'wakeTopologyWaiting'), 'manual-pause-not-preserved')
            for cycle, event in enumerate(pauses):
                state = sleep_context(event.get('sleepContext'))
                D.require(state['cycle'] == cycle and state['paused'] and not any(
                    state[key] for key in SLEEP_FLAGS - {'paused'}), 'manual-pause-not-preserved')
        receipt = D.CLOCK.load_private(self.native_budget_directory / 'restoration.json')
        D.require(all(receipt['record'][key] == original[key] for key in ('session', 'generation'))
                  and stop <= receipt['verifiedAtNanoseconds'], 'sleep-stop-restoration-unbound')
        return dict(phase=self.sleep_stop, cycle=1, wakeAtNanoseconds=self.wake, stopAtNanoseconds=stop)

    def restored_internal_record(self, expected_snapshot, expected_hardware, requested_at, observed_at):
        receipt = D.CLOCK.load_private(self.native_budget_directory / 'restoration.json')
        app = {key: self.roles['app'][key] for key in ('pid', 'startSeconds', 'startMicroseconds')}
        D.require(receipt.get('version') == 1 and receipt.get('app') == app
                  and type(receipt.get('verifiedAtNanoseconds')) is int
                  and requested_at <= receipt['verifiedAtNanoseconds'] <= observed_at,
                  'unbound-restoration-receipt')
        expectation, record = receipt['expectation'], receipt['record']
        D.restored(record)
        D.require(record.get('independentGuardVerified') is True
                  and record.get('externalDisplay') is None
                  and record['session'] == expectation['session']
                  and type(record['generation']) is int and record['generation'] > 0
                  and record['generation'] == expectation['generation'], 'unverified-restoration-receipt')
        expected = D.signature(expected_snapshot)
        layout = {'main': expected['builtIn']['identity'], 'origins': []}
        for role in ('builtIn', 'physical'):
            display = expected[role]
            layout['origins'].extend((display['identity'], dict(x=display['x'], y=display['y'])))
        D.require(D.WIRE.layout_key(record['baseline']) == D.WIRE.layout_key(expectation['baseline'])
                  == D.WIRE.layout_key(layout)
                  and str(uuid.UUID(expectation['internalIdentity'])) == expected['builtIn']['identity']
                  and expectation.get('hardware') == expected_hardware, 'restoration-C-mismatch')
        responsibility = record.get('internalDisplay', {})
        D.require(responsibility.get('baseline') is True and responsibility.get('pending') is False
                  and responsibility.get('hardwareIdentity') == expected_hardware
                  and responsibility.get('identity') == expectation['internalIdentity'], 'internal-restoration-unverified')
        return record

    def verify_restoration(self, expected_snapshot, expected_hardware, snapshots, internal_reply,
                           requested_at, observed_at, has_exited=process_has_exited):
        # 故障收尾复用同一终验，但不恢复动作许可或改变原失败结果。
        D.require(type(requested_at) is int and type(observed_at) is int
                  and self.started <= requested_at <= observed_at, 'invalid-restoration-window')
        D.require(isinstance(self.stream, LifecyclePipe) and self.stream.eof
                  and self.stream.error is None and not self.stream.connection_error
                  and self.native_budget_directory is not None, 'exit-checkpoint-order')
        D.require(self.application_process is not None and self.application_process.poll() == 0,
                  'application-exit-not-normal')
        D.require(set(self.roles) == set(ROLES) and all(has_exited(self.roles[role]) for role in ROLES),
                  'controller-still-running')
        self.restored_internal_record(expected_snapshot, expected_hardware, requested_at, observed_at)
        expected = D.signature(expected_snapshot)
        D.require(len(snapshots) == 2 and all(D.signature(snapshot) == expected for snapshot in snapshots),
                  'C-or-mode-mismatch')
        inner = next(d for d in snapshots[-1]['displays'] if D.WIRE.identity_case(d['identity']) == 'builtIn')
        state = internal_reply.get('state', {}).get('_0', {})
        D.require(state.get('isBuiltIn') is True and state.get('isOnline') is True and state.get('isActive') is True
                  and state.get('hardwareIdentity') == expected_hardware and state.get('id') == inner['id']
                  and str(uuid.UUID(state['identityUUID'])) == expected['builtIn']['identity']
                  and str(uuid.UUID(state['reportedIdentityUUID'])) == expected['builtIn']['identity'],
                  'internal-identity-unverified')
        D.require(all(has_exited(self.roles[role]) for role in ROLES), 'controller-still-running')
        return True

    def close(self):
        if self.closed:
            if isinstance(self.stream, LifecyclePipe) and self.stream.eof:
                self.stream.close()
                if self.application_process is not None:
                    self.application_process.stdout.close()
                D.require(not self.stream.connection_error, 'connection-evidence-incomplete')
            return
        self.closed = True
        try:
            self._latch_stop()
            self.journal.append(dict(event='gate-closed', consumed=self.next_action, confirmed=self.confirmed_requests,
                                     nativeDisableObserved=self.native_disable_count, nativeDisablePending=self.native_disable_pending,
                                     unconfirmedAction=self.actions[self.next_action - 1] if self.next_action > self.confirmed_requests else None,
                                     controllerCleanup='requires-bound-safety-handoff',
                                     readerCleanup='retained-until-eof' if isinstance(self.stream, LifecyclePipe) and not self.stream.eof else 'close-requested'))
        finally:
            try:
                # An active writer must keep a consumer while recovery is handed off.
                if self.stream is not None and (not isinstance(self.stream, LifecyclePipe) or self.stream.eof):
                    self.stream.close()
                    if self.application_process is not None:
                        self.application_process.stdout.close()
                    if isinstance(self.stream, LifecyclePipe):
                        D.require(not self.stream.connection_error, 'connection-evidence-incomplete')
            finally:
                self.journal.close()
