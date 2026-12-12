"""Two hardware stops on the candidate owner already attached by the recovery batch."""
from contextlib import contextmanager
import time

import lldb


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


@contextmanager
def observe_owner(owner, site, branch='F4'):
    lldb.SBDebugger.Initialize()
    debugger = lldb.SBDebugger.Create(False)
    process = lldb.SBProcess()
    try:
        debugger.SetAsync(False)
        target = debugger.CreateTarget(owner['executable'])
        require(target.IsValid(), 'owner-complete-target-unavailable')
        debugger.SetSelectedTarget(target)
        error = lldb.SBError()
        process = target.AttachToProcessWithID(debugger.GetListener(), owner['pid'], error)
        require(error.Success() and process.GetProcessID() == owner['pid'], 'owner-complete-attach-failed')
        observer = OwnerCompleteBreakpoints(debugger, target, process, site, branch)
        observer.arm()
        yield observer
    finally:
        try:
            if process.IsValid() and process.GetState() not in (lldb.eStateInvalid, lldb.eStateExited, lldb.eStateDetached):
                debugger.SetAsync(False)
                require(process.Detach().Success(), 'owner-complete-detach-failed')
        finally:
            lldb.SBDebugger.Destroy(debugger)
            lldb.SBDebugger.Terminate()


class OwnerCompleteBreakpoints:
    def __init__(self, debugger, target, process, site, branch='F4'):
        require(process.IsValid() and process.GetState() == lldb.eStateStopped, 'owner-complete-target-not-stopped')
        require(branch in ('F1', 'F4'), 'owner-complete-branch-unavailable')
        self.debugger = debugger
        self.target = target
        self.process = process
        self.site = site
        self.dispatch = self.body = self.dispatch_proof = None
        self.app_base = self.module_base(site['arm64ImageUUID'])
        self.native_base = self.module_base(site['nativeImageUUID'])
        self.resume_pc = self.app_base + site['callerOffsets'][branch]
        self.dispatch_instruction = site[branch.lower() + 'DispatchInstruction']
        self.dispatch_pc = self.resume_pc - 4
        self.native_entry = self.native_base + site['nativeEntryOffset']
        self.native_body = self.native_base + site['nativeBodyOffset']

        word = self.instruction(self.dispatch_pc)
        require(word == self.dispatch_instruction and word & 0xFFFFFC1F == 0xD63F0000,
                'owner-complete-dispatch-instruction-changed')
        self.destination_register = f'x{(word >> 5) & 31}'
        entry = self.instruction(self.native_entry)
        steps = entry & 0x03FFFFFF
        if steps & 0x02000000:
            steps -= 0x04000000
        require(entry >> 26 == 5 and self.native_entry + 4 * steps + 4 == self.native_body
                and self.instruction(self.native_body - 4) == 0xD503237F
                and self.instruction(self.native_body) == site['nativeInstruction'],
                'owner-complete-system-entry-changed')

    def module_base(self, uuid):
        modules = [module for module in self.target.modules if module.GetUUIDString() == uuid]
        require(len(modules) == 1, 'owner-complete-image-unbound')
        address = modules[0].GetObjectFileHeaderAddress().GetLoadAddress(self.target)
        require(0 < address < lldb.LLDB_INVALID_ADDRESS, 'owner-complete-image-not-loaded')
        return address

    def instruction(self, address):
        error = lldb.SBError()
        word = self.process.ReadUnsignedFromMemory(address, 4, error)
        require(error.Success(), 'owner-complete-instruction-unreadable')
        return word

    def code_register(self, frame, name):
        register = frame.FindRegister(name)
        require(register.IsValid(), 'owner-complete-address-register-unavailable')
        return self.process.FixAddress(register.GetValueAsUnsigned(), lldb.eAddressMaskTypeCode)

    def hardware_breakpoint(self, pc, thread_id=None):
        output = lldb.SBCommandReturnObject()
        command = f'breakpoint set -H -a {pc:#x}'
        if thread_id is not None:
            command += f' -t {thread_id}'
        count = self.target.GetNumBreakpoints()
        self.debugger.GetCommandInterpreter().HandleCommand(command, output)
        require(output.Succeeded() and self.target.GetNumBreakpoints() == count + 1,
                'owner-complete-breakpoint-unavailable')
        breakpoint = self.target.GetBreakpointAtIndex(count)
        require(breakpoint.IsHardware() and breakpoint.GetNumResolvedLocations() == 1
                and (thread_id is None or breakpoint.GetThreadID() == thread_id),
                'owner-complete-breakpoint-unresolved')
        return breakpoint

    def arm(self):
        require(self.dispatch is None and self.body is None, 'owner-complete-already-armed')
        self.dispatch = self.hardware_breakpoint(self.dispatch_pc)

    def continue_to_stop(self, deadline):
        require(self.process.GetState() == lldb.eStateStopped, 'owner-complete-continue-without-stop')
        stop_id = self.process.GetStopID()
        listener = self.debugger.GetListener()
        self.debugger.SetAsync(True)
        require(time.monotonic() < deadline and self.process.Continue().Success(), 'owner-complete-continue-failed')
        event = lldb.SBEvent()
        while time.monotonic() < deadline:
            while time.monotonic() < deadline and listener.GetNextEvent(event):
                if not lldb.SBProcess.EventIsProcessEvent(event):
                    continue
                observed = lldb.SBProcess.GetProcessFromEvent(event)
                if observed.GetUniqueID() == self.process.GetUniqueID():
                    state = lldb.SBProcess.GetStateFromEvent(event)
                    require(state not in (lldb.eStateExited, lldb.eStateDetached), 'owner-complete-ended-before-stop')
            state = self.process.GetState()
            require(state not in (lldb.eStateExited, lldb.eStateDetached), 'owner-complete-ended-before-stop')
            if state == lldb.eStateStopped and self.process.GetStopID() > stop_id and time.monotonic() < deadline:
                return
            time.sleep(.005)
        raise RuntimeError('owner-complete-stop-timeout')

    def stopped_at(self, breakpoint, pc):
        require(self.process.GetState() == lldb.eStateStopped, 'owner-complete-not-stopped')
        threads = [thread for thread in self.process if thread.GetStopReason() == lldb.eStopReasonBreakpoint]
        require(len(threads) == 1, 'owner-complete-breakpoint-thread-unbound')
        thread = threads[0]
        require(thread.GetStopReasonDataCount() == 2 and thread.GetStopReasonDataAtIndex(0) == breakpoint.GetID(),
                'owner-complete-breakpoint-unbound')
        location = breakpoint.FindLocationByID(thread.GetStopReasonDataAtIndex(1))
        frame = thread.GetFrameAtIndex(0)
        require(location.IsResolved() and frame.GetPC() == location.GetAddress().GetLoadAddress(self.target) == pc,
                'owner-complete-pc-unbound')
        proof = dict(processUniqueID=self.process.GetUniqueID(), stopID=self.process.GetStopID(),
                     threadID=thread.GetThreadID(), breakpointID=breakpoint.GetID(),
                     locationID=location.GetID(), hardwareBreakpoint=True, instruction=self.instruction(pc))
        return thread, frame, proof

    def enter_call(self):
        require(self.dispatch is not None and self.body is None, 'owner-complete-dispatch-not-armed')
        thread, frame, proof = self.stopped_at(self.dispatch, self.dispatch_pc)
        destination = self.code_register(frame, self.destination_register)
        require(frame.GetModule().GetUUIDString() == self.site['arm64ImageUUID']
                and proof['instruction'] == self.dispatch_instruction and destination == self.native_entry,
                'owner-complete-native-destination-unbound')
        self.body = self.hardware_breakpoint(self.native_body, thread.GetThreadID())
        self.dispatch.SetEnabled(False)
        self.dispatch_proof = dict(proof, imageUUID=self.site['arm64ImageUUID'],
                                   offset=self.dispatch_pc - self.app_base,
                                   destinationImageUUID=self.site['nativeImageUUID'],
                                   destinationOffset=destination - self.native_base)
        return dict(self.dispatch_proof)

    def inspect_body(self):
        require(self.body is not None and self.dispatch_proof is not None, 'owner-complete-body-not-armed')
        thread, frame, proof = self.stopped_at(self.body, self.native_body)
        caller = thread.GetFrameAtIndex(1)
        lr = self.code_register(frame, 'lr')
        require(proof['threadID'] == self.dispatch_proof['threadID']
                and proof['stopID'] > self.dispatch_proof['stopID']
                and frame.GetModule().GetUUIDString() == self.site['nativeImageUUID']
                and proof['instruction'] == self.site['nativeInstruction']
                and caller.IsValid() and caller.GetModule().GetUUIDString() == self.site['arm64ImageUUID']
                and lr == caller.GetPC() == self.resume_pc, 'owner-complete-body-context-unbound')
        return dict(proof, bodyImageUUID=self.site['nativeImageUUID'], bodyOffset=self.native_body - self.native_base,
                    callerImageUUID=self.site['arm64ImageUUID'], callerOffset=lr - self.app_base,
                    unwoundCallerOffset=caller.GetPC() - self.app_base)

    def clear(self):
        for breakpoint in (self.dispatch, self.body):
            if breakpoint is not None:
                require(self.target.BreakpointDelete(breakpoint.GetID()), 'owner-complete-breakpoint-not-removed')
        self.dispatch = self.body = self.dispatch_proof = None

    def terminate(self, expected, authorize):
        require(self.inspect_body() == expected, 'owner-complete-stop-changed-before-fault')
        self.debugger.SetAsync(False)
        authorize()
        require(self.process.Kill().Success(), 'owner-complete-fault-unconfirmed')
