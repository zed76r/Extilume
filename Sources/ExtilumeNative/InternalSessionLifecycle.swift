import ExtilumeCore
import Foundation

enum InternalControlCancellation: Error, Equatable { case pauseRequested }

// 调用者持有授权锁；电源确认不等待恢复，唤醒后先恢复再重新接管。
struct InternalSessionLifecycle {
    private(set) var paused = false
    private(set) var sleeping = false
    private(set) var pauseRequested = false
    private(set) var resumeAfterWake = false
    private(set) var faulted = false
    private(set) var exiting = false
    private(set) var stopRequested = false
    private(set) var wakeRecoveryRequired = false
    private(set) var normalWakeReadiness = false
    private var confirmedWriteFreeConfiguration = false
    private(set) var sleepEpoch = UUID()
    private(set) var cycle: UInt64 = 0
    private var pendingSleepPreparations = 0

    var preparingForSleep: Bool { pendingSleepPreparations != 0 }

    var permitsRecovery: Bool { !sleeping && !preparingForSleep && !exiting }
    var permitsControls: Bool { permitsRecovery && !pauseRequested && !faulted && !stopRequested && !wakeRecoveryRequired }
    var shouldRecoverAfterWake: Bool { wakeRecoveryRequired && permitsRecovery }
    // 已完成的手动暂停只允许核对原双屏，不能由此取得重新停用资格。
    var pausedWakeReadiness: Bool {
        wakeRecoveryRequired && paused && confirmedWriteFreeConfiguration && !resumeAfterWake && !faulted && !stopRequested
    }
    var canCheckWakeTopology: Bool {
        shouldRecoverAfterWake && !faulted && !stopRequested &&
            (resumeAfterWake || pausedWakeReadiness)
    }
    var shouldResumeAfterWake: Bool { paused && permitsControls && resumeAfterWake }

    // A completed readback from before a power transition cannot describe the current desktop.
    var verifiedApplicationStatus: PrimarySessionStatus? {
        guard permitsControls else { return nil }
        return paused ? .manualConfiguration : .applied
    }

    func stoppedWhileWaiting(observedEpoch: UUID?) -> Bool {
        observedEpoch == sleepEpoch && normalWakeReadiness && !faulted && !stopRequested
    }

    @discardableResult
    mutating func willSleep() -> Bool {
        guard !exiting else { return false }
        if !sleeping {
            normalWakeReadiness = confirmedWriteFreeConfiguration && paused && resumeAfterWake
                && !pauseRequested && !faulted && !stopRequested
            resumeAfterWake = resumeAfterWake || (!paused && !pauseRequested && !faulted && !stopRequested)
            sleepEpoch = UUID()
            if cycle < UInt64.max { cycle += 1 }
        }
        sleeping = true
        pauseRequested = true
        wakeRecoveryRequired = true
        pendingSleepPreparations += 1
        return true
    }

    mutating func didWake() { sleeping = false }

    // 确认只结算通知，不表示内屏或桌面已经恢复。
    mutating func finishSleepPreparation(acknowledged: Bool) {
        if !acknowledged { fail() }
        guard pendingSleepPreparations > 0 else { fail(); return }
        pendingSleepPreparations -= 1
    }

    mutating func beginExitAfterRecovery(verifiedSleepEpoch: UUID, powerAllowsExit: () -> Bool) -> Bool {
        guard permitsRecovery, sleepEpoch == verifiedSleepEpoch, powerAllowsExit() else { return false }
        exiting = true
        resumeAfterWake = false
        normalWakeReadiness = false
        confirmedWriteFreeConfiguration = false
        return true
    }

    @discardableResult
    mutating func requestPause() -> Bool {
        let cancelledReadiness = normalWakeReadiness
        if cancelledReadiness { wakeRecoveryRequired = false }
        normalWakeReadiness = false
        confirmedWriteFreeConfiguration = false
        pauseRequested = !cancelledReadiness
        if cancelledReadiness { paused = true }
        resumeAfterWake = false
        return cancelledReadiness
    }

    mutating func requestStop() {
        stopRequested = true
        requestPause()
    }

    mutating func didRestore(writeFreeConfigurationConfirmed: Bool = false) {
        guard permitsRecovery else { return }
        paused = true
        pauseRequested = false
        wakeRecoveryRequired = false
        normalWakeReadiness = false
        confirmedWriteFreeConfiguration = writeFreeConfigurationConfirmed
    }

    mutating func didConfirmUserConfiguration(writeFreeConfigurationConfirmed: Bool = false) {
        guard !faulted else { return }
        paused = true
        resumeAfterWake = true
        confirmedWriteFreeConfiguration = writeFreeConfigurationConfirmed
    }

    mutating func beginReapplication(isCurrent: Bool = true) throws {
        guard !faulted, !exiting else { throw RecoveryError.invalidTransition }
        if !isCurrent || sleeping || pauseRequested || preparingForSleep || stopRequested || wakeRecoveryRequired {
            throw InternalControlCancellation.pauseRequested
        }
        guard paused else { throw RecoveryError.invalidTransition }
        paused = false
        resumeAfterWake = false
        normalWakeReadiness = false
        confirmedWriteFreeConfiguration = false
    }

    mutating func fail() {
        faulted = true
        resumeAfterWake = false
        normalWakeReadiness = false
        confirmedWriteFreeConfiguration = false
    }

    mutating func pauseAfterFailure(_ error: Error, protectionReady: Bool) -> Bool {
        if (error as? InternalControlCancellation == .pauseRequested || error as? InternalPowerGateError == .suspended),
           protectionReady, (pauseRequested || sleeping || stopRequested || wakeRecoveryRequired), !faulted { return true }
        fail()
        return false
    }
}
