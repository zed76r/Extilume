import AppKit
import CoreGraphics
import Darwin
import ExtilumeCore
import Foundation

private struct GuardReply: Codable { let ready: ProtectionHandshake; var powerReady: Bool? = nil }
private enum GuardCommand: String, Codable { case quiesce }
enum GuardError: Error, Equatable { case spawn, identity, missingRecord, protectionLost, suspended, unstable, externalTopologyPending }

func validateInternalGuardReadiness(
    snapshot: Snapshot, record: RecoveryRecord,
    internalState: InternalDisplayState, lidOpen: Bool
) throws {
    try record.validate()
    guard record.phase == .applying, !record.sourceUnresolved,
          let responsibility = record.internalDisplay, responsibility.baseline else { throw GuardError.missingRecord }
    let builtIn = try snapshot.builtInDisplay(identity: responsibility.identity)
    guard snapshot.assessment.isSupported, snapshot.displays.count == 2, lidOpen,
          let external = snapshot.displays.first(where: { $0.identity == .physical })?.identityUUID,
          builtIn.isActive && builtIn.isOnline,
          internalState.matches(identity: responsibility.identity, hardwareIdentity: responsibility.hardwareIdentity),
          internalState.isEnabled, internalState.id == builtIn.id else {
        throw GuardError.protectionLost
    }
    // 保护先接管当前 C；外屏主屏平移必须等保护就绪后再提交。
    guard try snapshot.layout() == record.baseline,
          record.applied == (try layoutByMakingMain(record.baseline, target: external)) else {
        throw GuardError.protectionLost
    }
}

func internalWakeVerificationRetryDelay(error: Error, attempt: Int, lifecycle: InternalSessionLifecycle) -> TimeInterval? {
    guard error as? GuardError == .unstable || error as? SnapshotWitnessError == .internalStateChanged,
          !lifecycle.normalWakeReadiness, attempt < 2, lifecycle.shouldRecoverAfterWake,
          !lifecycle.faulted, !lifecycle.stopRequested else { return nil }
    return 0.3
}

private let internalWakeRecoveryBudgetNanoseconds: UInt64 = 10_000_000_000

private extension InternalSessionLifecycle {
    var wakeBudget: UInt64 { pausedWakeReadiness ? 60_000_000_000 : internalWakeRecoveryBudgetNanoseconds }
}

func internalWakeWitnessDeadline(now: UInt64, elapsed: UInt64?, normalReadiness: Bool = false,
                                 budget: UInt64 = internalWakeRecoveryBudgetNanoseconds) -> UInt64? {
    if normalReadiness {
        let (deadline, overflow) = now.addingReportingOverflow(5_000_000_000)
        return overflow ? nil : deadline
    }
    guard let elapsed, elapsed < budget else { return nil }
    let (deadline, overflow) = now.addingReportingOverflow(budget - elapsed)
    return overflow ? nil : deadline
}

func internalWakeInformationRetryDelay(
    error: Error, elapsed: UInt64?, lifecycle: InternalSessionLifecycle
) -> TimeInterval? {
    if lifecycle.normalWakeReadiness {
        guard error as? GuardError == .externalTopologyPending,
              lifecycle.shouldRecoverAfterWake, lifecycle.resumeAfterWake,
              !lifecycle.faulted, !lifecycle.stopRequested else { return nil }
        return 0.3
    }
    guard lifecycle.canCheckWakeTopology,
          error as? GuardError == .externalTopologyPending ||
              (lifecycle.resumeAfterWake && error as? SnapshotWitnessError == .internalInformationUnavailable),
          let elapsed, elapsed < lifecycle.wakeBudget else { return nil }
    return min(lifecycle.pausedWakeReadiness ? 1 : 0.3, Double(lifecycle.wakeBudget - elapsed) / 1_000_000_000)
}

enum InternalWakeRecoveryDeadlineDecision: Equatable {
    case stale
    case wait(TimeInterval)
    case expired
}

func internalWakeRecoveryDeadlineDecision(
    epoch: UUID, lifecycle: inout InternalSessionLifecycle, elapsed: UInt64?
) -> InternalWakeRecoveryDeadlineDecision {
    guard lifecycle.sleepEpoch == epoch, lifecycle.wakeRecoveryRequired, !lifecycle.sleeping,
          !lifecycle.faulted, !lifecycle.stopRequested else { return .stale }
    if lifecycle.normalWakeReadiness { return .stale }
    guard let elapsed, elapsed < lifecycle.wakeBudget else {
        lifecycle.fail()
        return .expired
    }
    return .wait(Double(lifecycle.wakeBudget - elapsed) / 1_000_000_000)
}

func spawnProbe(_ arguments: [String], channel: GuardChannel) throws -> pid_t {
    let inheritedDescriptor: Int32 = 198
    var actions: posix_spawn_file_actions_t?
    guard posix_spawn_file_actions_init(&actions) == 0 else { throw GuardError.spawn }
    defer { posix_spawn_file_actions_destroy(&actions) }
    for descriptor in [STDIN_FILENO, STDOUT_FILENO, STDERR_FILENO] {
        guard posix_spawn_file_actions_addinherit_np(&actions, descriptor) == 0 else { throw GuardError.spawn }
    }
    guard posix_spawn_file_actions_adddup2(&actions, channel.descriptor, inheritedDescriptor) == 0 else {
        throw GuardError.spawn
    }
    var attributes: posix_spawnattr_t?
    guard posix_spawnattr_init(&attributes) == 0 else { throw GuardError.spawn }
    defer { posix_spawnattr_destroy(&attributes) }
    // 主进程的控制终端关闭时，保护与独立观测不能随原会话收到挂断信号。
    guard posix_spawnattr_setflags(&attributes, Int16(POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETSID)) == 0 else {
        throw GuardError.spawn
    }
    let executable = URL(fileURLWithPath: CommandLine.arguments[0]).standardizedFileURL.path
    let strings = ([executable] + arguments + [String(inheritedDescriptor)]).map { strdup($0)! }
    defer { strings.forEach { free($0) } }
    var arguments: [UnsafeMutablePointer<CChar>?] = strings.map { $0 } + [nil]
    var child: pid_t = 0
    let result = arguments.withUnsafeMutableBufferPointer {
        posix_spawn(&child, executable, &actions, &attributes, $0.baseAddress!, environ)
    }
    guard result == 0, child > 1 else { throw GuardError.spawn }
    return child
}

enum GuardSessionOperation { case drill, internalDrill, disableInternal }

func internalRecoveryRetryDelay(attemptCount: Int, elapsed: UInt64?) -> TimeInterval? {
    guard let elapsed, elapsed < 10_000_000_000 else { return nil }
    let backoff = min(1.0, 0.1 * pow(2.0, Double(min(attemptCount, 4))))
    return min(backoff, Double(10_000_000_000 - elapsed) / 1_000_000_000)
}

func internalWakeWaitingStopIsCancellation(normalReadiness: Bool, checkingWakeTopology: Bool,
                                           error: Error, epoch: UUID, waitingStopEpoch: UUID?,
                                           lifecycle: InternalSessionLifecycle) -> Bool {
    normalReadiness && checkingWakeTopology
        && (error as? InternalPowerGateError == .suspended || error as? GuardError == .externalTopologyPending)
        && epoch == lifecycle.sleepEpoch && waitingStopEpoch == epoch && lifecycle.stopRequested && !lifecycle.faulted
}

// Display power can cycle without system sleep or a layout change. This is only a retry hint.
final class RecoveryScreenWakeObserver {
    private let center: NotificationCenter
    private let token: NSObjectProtocol

    init(center: NotificationCenter = NSWorkspace.shared.notificationCenter,
         retry: @escaping @Sendable () -> Void) {
        self.center = center
        token = center.addObserver(forName: NSWorkspace.screensDidWakeNotification,
                                   object: nil, queue: nil) { _ in retry() }
    }

    deinit { center.removeObserver(token) }
}

final class GuardSession: @unchecked Sendable {
    private let directory: URL
    private let store: RecoveryStore
    private let operation: GuardSessionOperation
    private let enableTransaction: DisplayEnableTransaction?
    private let disableBatchBudget: InternalDisableBatchBudget?
    private var batchWakeAt: UInt64?
    private let queue = DispatchQueue(label: "Extilume.guard-drill")
    private let queueKey = DispatchSpecificKey<Bool>()
    private var record: RecoveryRecord?
    private var channel: GuardChannel?
    private var child: pid_t = 0
    private var deathSource: DispatchSourceProcess?
    private var protectionInputSource: DispatchSourceRead?
    private var appliedOwnerFaultSource: DispatchSourceFileSystemObject?
    private var signals: [DispatchSourceSignal] = []
    private let authorizationLock = NSLock()
    private var authorization = ProtectionAuthorization()
    private var lifecycle = InternalSessionLifecycle()
    private var connectionObserver: ConnectionObserver?
    private var connectionObserverEpoch: UUID?
    private let reapplication: PrimaryReapplicationScheduler
    private var applicationIsCurrent: (@Sendable () -> Bool)?
    private let applicationCallbacks: InternalApplicationGuardCallbacks?
    private var stopping = false
    private var internalDisplayIDHint: UInt32?
    private var powerObserver: InternalSystemPowerObserver?
    private let powerGate = InternalPowerGate()
    private var recoveryDisplayCallbackRegistered = false
    private var screenWakeObserver: RecoveryScreenWakeObserver?
    private var firstConnectionInvalidation = FirstConnectionInvalidation()
    private var recoveryFailed = false
    private let recoveryClock = InternalRecoveryClock()
    private let pausedWakeClock = InternalRecoveryClock()

    // 持有授权锁时选取时钟，等待外屏不能占用后续真实故障的恢复预算。
    private var wakeClock: InternalRecoveryClock { lifecycle.pausedWakeReadiness ? pausedWakeClock : recoveryClock }
    private var recoveryRetryScheduled = false
    private var recoveryEpoch = UUID()
    private var wakePreflightEpoch: UUID?
    private var activeWakeRecoveryEpoch: UUID?
    private var confirmedWakeTopology: InternalWakeTopologyReadiness?
    private var normalWakeReapplication: InternalNormalWakeReapplication?
    private var batchWakeEpoch: UUID?
    private var topologyWaitingEpoch: UUID?
    private var observedWakeWaitingEpoch: UUID?
    private var stoppedWakeWaitingEpoch: UUID?

    init(
        directory: URL,
        operation: GuardSessionOperation,
        applicationCallbacks: InternalApplicationGuardCallbacks? = nil
    ) throws {
        self.directory = directory
        self.operation = operation
        self.applicationCallbacks = applicationCallbacks
        guard applicationCallbacks == nil || operation == .disableInternal else { throw GuardError.protectionLost }
        disableBatchBudget = operation == .disableInternal ? try InternalDisableBatchBudget.configured() : nil
        enableTransaction = operation == .disableInternal ? try DisplayEnableTransaction() : nil
        store = try RecoveryStore(directory: directory)
        reapplication = PrimaryReapplicationScheduler(ownerQueue: queue)
        try store.acquireExclusiveOwnership()
        queue.setSpecific(key: queueKey, value: true)
        if applicationCallbacks != nil { try disableBatchBudget?.registerProcess(role: "owner", pid: getpid()) }
    }

    deinit {
        appliedOwnerFaultSource?.cancel()
        powerObserver?.stop()
        connectionObserver?.stopObserving()
        if recoveryDisplayCallbackRegistered {
            CGDisplayRemoveReconfigurationCallback(guardSessionDisplayCallback, Unmanaged.passUnretained(self).toOpaque())
        }
    }

    func start() throws {
        if operation == .disableInternal {
            screenWakeObserver = RecoveryScreenWakeObserver { [weak self] in self?.displayChangedForRecovery() }
        }
        try InternalSleepPreparation.startSession(on: queue, cleanupPower: { [self] in
            reapplication.invalidate()
            loseProtection()
            powerObserver?.stop()
        }) {
            guard try store.load() == nil else { throw RecoveryError.unfinishedTransaction }
            if operation == .disableInternal {
                guard CGDisplayRegisterReconfigurationCallback(
                    guardSessionDisplayCallback, Unmanaged.passUnretained(self).toOpaque()
                ) == .success else { throw GuardError.protectionLost }
                recoveryDisplayCallbackRegistered = true
                let observer = InternalSystemPowerObserver(
                    prepareForSleep: { [weak self] in self?.prepareForSleep() ?? false },
                    didPrepareForSleep: { [weak self] accepted, acknowledged in
                        self?.didPrepareForSleep(accepted: accepted, acknowledged: acknowledged)
                    },
                    didWake: { [weak self] in self?.didWake() },
                    onFailure: { [weak self] in
                        self?.connectionInvalidated(ConnectionInvalidation(source: .powerObserver),
                                                    message: "电源通知确认失败；禁止新停用，保留恢复责任。")
                    }
                )
                try observer.start()
                powerObserver = observer
                powerGate.didRegister()
            }
            if operation == .disableInternal { try powerGate.check() }
            let snapshot = try freshSnapshot()
            let baseline = try snapshot.layout()
            let internalResponsibility: InternalDisplayResponsibility?
            var applicationExternalIdentity: UUID?
            if operation != .drill {
                let builtIns = snapshot.displays.filter { $0.identity == .builtIn }
                let physicalDisplays = snapshot.displays.filter { $0.identity == .physical }
                if applicationCallbacks != nil {
                    guard clamshellState() == "开盖" else { throw InternalApplicationPreflightError.lidClosed }
                    guard snapshot.displays.contains(where: { $0.identity != .builtIn }) else {
                        throw InternalApplicationPreflightError.noExternalDisplay
                    }
                    guard snapshot.assessment.isSupported else {
                        throw InternalApplicationPreflightError.unsupportedTopology
                    }
                    guard snapshot.displays.count == 2, builtIns.count == 1, physicalDisplays.count == 1,
                          snapshot.displays.filter(\.isMain).count == 1,
                          snapshot.displays.allSatisfy({ $0.isOnline && $0.isActive && !$0.isMirrored && $0.id != 0 && $0.identityUUID != nil }),
                          let builtIn = builtIns.first,
                          let identity = builtIn.identityUUID, builtIn.isActive && builtIn.isOnline,
                          let externalIdentity = physicalDisplays.first?.identityUUID,
                          externalIdentity != identity else { throw InternalApplicationPreflightError.unsupportedTopology }
                    applicationExternalIdentity = externalIdentity
                    let independent = try freshInternalDisplay(identity: identity, numericIDHint: builtIn.id)
                    guard independent.id == builtIn.id, independent.isEnabled,
                          let hardware = independent.hardwareIdentity else { throw GuardError.identity }
                    internalDisplayIDHint = builtIn.id
                    recoveryClock.setBootSession(hardware.bootSession)
                    internalResponsibility = InternalDisplayResponsibility(
                        identity: identity, baseline: true, applied: operation != .disableInternal,
                        hardwareIdentity: hardware, numericIDHint: builtIn.id
                    )
                } else {
                    guard clamshellState() == "开盖", snapshot.assessment.isSupported,
                          let builtIn = builtIns.first,
                          let identity = builtIn.identityUUID, builtIn.isActive && builtIn.isOnline,
                          snapshot.displays.contains(where: { $0.identity == .physical && $0.isMain }) else {
                        throw GuardError.protectionLost
                    }
                    let independent = try freshInternalDisplay(identity: identity, numericIDHint: builtIn.id)
                    guard independent.id == builtIn.id, independent.isEnabled,
                          let hardware = independent.hardwareIdentity else { throw GuardError.identity }
                    internalDisplayIDHint = builtIn.id
                    recoveryClock.setBootSession(hardware.bootSession)
                    internalResponsibility = InternalDisplayResponsibility(
                        identity: identity, baseline: true, applied: operation != .disableInternal,
                        hardwareIdentity: hardware, numericIDHint: builtIn.id
                    )
                }
            } else {
                internalResponsibility = nil
            }
            if snapshot.assessment.isSupported {
                try startConnectionObserver(responsibility: internalResponsibility)
            }
            let target: DisplayLayout
            if let applicationExternalIdentity {
                target = try internalApplicationTargetLayout(for: baseline, externalIdentity: applicationExternalIdentity)
            } else {
                target = baseline
            }
            let prepared = try RecoveryRecord(baseline: baseline, target: target, internalDisplay: internalResponsibility)
            if let applicationCallbacks {
                applicationCallbacks.expectation(try InternalApplicationExpectation(record: prepared))
            }
            try applyPrepared(prepared)
            for number in [SIGINT, SIGTERM] {
                signal(number, SIG_IGN)
                let source = DispatchSource.makeSignalSource(signal: number, queue: queue)
                source.setEventHandler { [weak self] in self?.stop() }
                signals.append(source)
                source.resume()
            }
            if !recoveryFailed && !authorizationLock.withLock({ authorization.ready }) {
                guard operation == .disableInternal else { throw GuardError.protectionLost }
                stop()
            }
            if !recoveryFailed {
                if operation == .disableInternal {
                    if authorizationLock.withLock({ lifecycle.paused }) {
                        print("会话已恢复并暂停；输入 confirm-user / reapply / stop。")
                    } else {
                        print("受保护停用已读回；尚需现场确认桌面、键盘及触控板。输入 status / restore / confirm-user / reapply / stop 恢复退出。")
                    }
                } else {
                    print("不改显示设置的保护演练已就绪；连接观察=\(connectionObserver != nil)；输入 status / stop / crash / lose-guard / invalidate-connection。")
                }
                if let applicationCallbacks,
                   let status = authorizationLock.withLock({ lifecycle.verifiedApplicationStatus }) {
                    applicationCallbacks.status(status)
                    if status == .applied, disableBatchBudget?.appliedOwnerFaultDirectoryDescriptor != nil {
                        try watchAppliedOwnerFault()
                    }
                }
            }
        }
        if applicationCallbacks == nil {
            DispatchQueue.global().async { [weak self] in
                while let command = readLine() {
                    self?.command(command.trimmingCharacters(in: .whitespaces))
                }
                self?.command("stop")
            }
        }
    }

    func receiveApplicationCommand(_ command: InternalApplicationCommand) {
        switch command {
        case .start, .verifyRestored: break
        case .stop: self.command("stop")
        case .restore: self.command("restore")
        case .confirmUser: self.command("confirm-user")
        case .reapply: self.command("reapply")
        }
    }

    func applicationChannelLost() {
        loseProtection()
        command("stop")
    }

    private func applyPrepared(_ prepared: RecoveryRecord, wakeReadiness: InternalNormalWakeReapplication? = nil) throws {
        do {
            if operation == .disableInternal {
                if let applied = try applyProtectedInternalRecord(
                    store: store, prepared: prepared, operation: { try self.applyDurable($0, wakeReadiness: wakeReadiness) },
                    recoverOnFailure: { [self] durable, error in
                        traceSwitch("protected_application_failed", error: error)
                        record = durable
                        if authorizationLock.withLock({ lifecycle.pauseAfterFailure(error, protectionReady: authorization.ready) }) {
                            pauseForConfiguration(forSleep: true)
                        } else {
                            loseProtection()
                            print("停用事务未完成；主进程接管恢复，不依赖辅助进程仍存活。")
                            stop()
                        }
                    }
                ) { record = applied }
            } else {
                record = try store.apply(prepared) {
                    guard let durable = try self.store.load() else { throw GuardError.missingRecord }
                    return try self.applyDurable(durable)
                }
            }
        } catch {
            record = try store.load()
            // 已启动的辅助进程须随主进程退出继续核验。
            throw error
        }
    }

    private func applyDurable(_ durable: RecoveryRecord, wakeReadiness: InternalNormalWakeReapplication? = nil) throws -> (layout: DisplayLayout, internalEnabled: Bool?) {
        if operation == .disableInternal { try powerGate.check() }
        if child == 0 {
            let contract = try ProtectionHandshake(
                session: durable.session, generation: durable.generation, parentPID: getpid(),
                internalDisplayIdentity: durable.internalDisplay?.identity,
                internalDisplayHardwareIdentity: durable.internalDisplay?.hardwareIdentity
            )
            let parentChannel: GuardChannel = try {
                let pair = try GuardChannel.pair()
                traceSwitch("helper_spawn_started")
                child = try spawnProbe(["--display-guard", directory.path], channel: pair.1)
                traceSwitch("helper_spawned", peer: child)
                try disableBatchBudget?.registerProcess(role: "helper", pid: child)
                applicationCallbacks?.helperStarted(child)
                return pair.0
            }()
            channel = parentChannel
            let source = DispatchSource.makeProcessSource(identifier: child, eventMask: .exit, queue: .global())
            source.setEventHandler { [weak self] in
                guard let self else { return }
                self.loseProtection()
                self.queue.async {
                    var status: Int32 = 0
                    if self.disableBatchBudget?.helperFaultDirectoryDescriptor == nil {
                        _ = waitpid(self.child, &status, WNOHANG)
                    }
                    if !self.stopping {
                        self.stop()
                    }
                }
                print("辅助进程失效；禁止新控制，主进程负责核验恢复。")
            }
            deathSource = source
            source.resume()
            traceSwitch("helper_handshake_started", peer: child)
            try parentChannel.send(contract)
            let reply = try parentChannel.receive(GuardReply.self)
            if operation == .disableInternal {
                try powerGate.check()
                guard reply.powerReady == true else { throw GuardError.protectionLost }
            }
            try authorizationLock.withLock { try authorization.acknowledge(receipt: reply.ready, expected: contract) }
            let input = DispatchSource.makeReadSource(fileDescriptor: parentChannel.descriptor, queue: .global())
            input.setEventHandler { [weak self] in
                self?.protectionInputSource?.cancel()
                self?.connectionInvalidated(ConnectionInvalidation(source: .protectionCommunication),
                                            message: "保护通信失效；禁止新控制，主进程负责核验恢复。")
            }
            protectionInputSource = input
            input.resume()
        }
        guard let channel, try !channel.peerClosed(), kill(child, 0) == 0 else {
            loseProtection()
            throw GuardError.protectionLost
        }
        try checkProtection(durable)
        traceSwitch("protection_ready", peer: child)
        if let enableTransaction {
            guard let observer = connectionObserver else { throw GuardError.protectionLost }
            let sleepEpoch = authorizationLock.withLock { lifecycle.sleepEpoch }
            let budgetTimes = try authorizationLock.withLock { () throws -> (UInt64?, UInt64?) in
                if disableBatchBudget != nil, batchWakeEpoch != nil {
                    guard batchWakeEpoch == lifecycle.sleepEpoch else { throw GuardError.suspended }
                }
                try wakeReadiness?.verifyPrepared(durable, epoch: lifecycle.sleepEpoch)
                return (batchWakeAt, wakeReadiness?.verifiedAt)
            }
            if applicationCallbacks != nil, let disableBatchBudget,
               try disableBatchBudget.consumeInitialOwnerFault(
                   durable, appPID: getppid(), ownerPID: getpid(), helperPID: child,
                   verifyProtection: {
                       guard try self.store.load() == durable else { throw RecoveryError.unfinishedTransaction }
                       try self.checkProtection(durable)
                   }
               ) {
                _exit(InternalDisableBatchBudget.initialOwnerFaultExitStatus)
            }
            if applicationCallbacks != nil, let disableBatchBudget {
                try disableBatchBudget.prepareWakeOwnerComplete(
                    durable, appPID: getppid(), ownerPID: getpid(), helperPID: child,
                    wakeAt: budgetTimes.0, configurationReadyAt: budgetTimes.1,
                    verifyProtection: {
                        guard try self.store.load() == durable else { throw RecoveryError.unfinishedTransaction }
                        try self.checkProtection(durable)
                        try self.authorizationLock.withLock {
                            guard self.lifecycle.sleepEpoch == sleepEpoch else { throw GuardError.suspended }
                            try wakeReadiness?.verifyPrepared(durable, epoch: self.lifecycle.sleepEpoch)
                        }
                    }
                )
            }
            try disableBatchBudget?.consume(wakeAt: budgetTimes.0, configurationReadyAt: budgetTimes.1)
            traceSwitch("protected_primary_started")
            try translateProtectedInternalLayout(
                record: durable, loadRecord: { try self.store.load() },
                snapshotReader: { try self.readGuardSnapshot(durable) },
                originWriter: { origins, validate in
                    try configureOrigins(origins, option: .forAppOnly, nativeCall: { try self.powerGate.perform($0) },
                                         validateBeforeCommit: validate)
                },
                checkProtection: { try self.checkProtection($0) }
            )
            traceSwitch("protected_primary_verified")
            do { return try performProtectedInternalDisable(
                record: durable, loadRecord: { try self.store.load() },
                disable: { pending in
                    traceInternalLifecycle(.disableStarted, operation: .disable)
                    do {
                        try enableTransaction.disableInternal(
                            record: pending, loadRecord: { try self.store.load() },
                            snapshotReader: { try self.readGuardSnapshot(pending) }, lidIsOpen: { clamshellState() == "开盖" },
                            checkProtection: { try self.checkProtection($0) },
                            trace: { traceInternalLifecycle($0, cgError: $1, operation: .disable) },
                            nativeCall: { try self.powerGate.perform($0) },
                            completionCall: { invoke in
                                try self.powerGate.perform {
                                    try observer.performInternalDisableCommit(validateBeforeCommit: {
                                        try self.checkProtection(pending)
                                        guard self.connectionObserver === observer,
                                              self.authorizationLock.withLock({ self.lifecycle.sleepEpoch == sleepEpoch }) else {
                                            throw GuardError.protectionLost
                                        }
                                    }, invoke)
                                }
                            },
                            internalReader: { identity in
                                guard let id = self.internalDisplayIDHint else { throw GuardError.identity }
                                return try freshInternalDisplay(identity: identity, numericIDHint: id,
                                                                hardwareIdentity: pending.internalDisplay?.hardwareIdentity)
                            }
                        )
                        traceInternalLifecycle(.disableFinished, succeeded: true, operation: .disable)
                    } catch {
                        traceInternalLifecycle(.disableFailed, succeeded: false, error: error, operation: .disable)
                        throw error
                    }
                },
                activeSnapshotReader: {
                    try self.powerGate.check()
                    let snapshot = try freshActiveSnapshot()
                    try self.powerGate.check()
                    return snapshot
                },
                internalReader: { identity in
                    guard let internalDisplayIDHint else { throw GuardError.identity }
                    return try freshInternalDisplay(identity: identity, numericIDHint: internalDisplayIDHint,
                                                    hardwareIdentity: durable.internalDisplay?.hardwareIdentity)
                },
                checkProtection: { try self.checkProtection($0) },
                beginLinkReadback: { try observer.beginInternalReconfigurationReadback() },
                verifyLinkReconfiguration: { readback in
                    guard let readback, self.connectionObserver === observer,
                          self.authorizationLock.withLock({ self.lifecycle.sleepEpoch == sleepEpoch }) else {
                        throw GuardError.protectionLost
                    }
                    return try observer.verifyInternalReconfiguration(readback: readback)
                }
            ) } catch {
                observer.abortInternalReconfiguration()
                throw error
            }
        }
        let actual = try freshSnapshot()
        try checkProtection(durable)
        let enabled = try durable.internalDisplay.map {
            guard let internalDisplayIDHint else { throw GuardError.identity }
            return try freshInternalDisplay(identity: $0.identity, numericIDHint: internalDisplayIDHint,
                                            hardwareIdentity: $0.hardwareIdentity).isEnabled
        }
        try checkProtection(durable)
        return (try actual.layout(), enabled)
    }

    private func command(_ command: String) {
        var cancelledNormalReadiness = false
        if ["restore", "stop"].contains(command) {
            reapplication.invalidate()
        }
        if command == "stop" {
            let observations = authorizationLock.withLock { () -> ((UInt64, InternalSleepContext)?, (UInt64, InternalSleepContext)?) in
                let timestamp = disableBatchBudget != nil ? try? ContinuousClock.nanoseconds() : nil
                let isWaiting = lifecycle.stoppedWhileWaiting(observedEpoch: observedWakeWaitingEpoch)
                if isWaiting { stoppedWakeWaitingEpoch = lifecycle.sleepEpoch }
                let waiting = isWaiting ? timestamp.map { ($0, InternalSleepContext(lifecycle)) } : nil
                recoveryClock.start()
                lifecycle.requestStop()
                observedWakeWaitingEpoch = nil
                let acceptedAt = disableBatchBudget != nil ? try? ContinuousClock.nanoseconds() : nil
                return (waiting, acceptedAt.map { ($0, InternalSleepContext(lifecycle)) })
            }
            emitCandidateLifecycle(.stopWhileWakeWaiting, observation: observations.0)
            emitCandidateLifecycle(.stopRequested, observation: observations.1)
        }
        if command == "restore", operation == .disableInternal {
            let result = authorizationLock.withLock { () -> (Bool, (UInt64, InternalSleepContext)?) in
                normalWakeReapplication = nil
                let cancelled = lifecycle.requestPause()
                observedWakeWaitingEpoch = nil
                guard disableBatchBudget != nil, let at = try? ContinuousClock.nanoseconds() else { return (cancelled, nil) }
                return (cancelled, (at, InternalSleepContext(lifecycle)))
            }
            cancelledNormalReadiness = result.0
            emitCandidateLifecycle(.manualPauseRequested, observation: result.1)
        }
        let alreadyRestored = cancelledNormalReadiness
        if command == "invalidate-connection" {
            print("模拟连接安全条件失效；不代表实际拔线。")
            connectionInvalidated(ConnectionInvalidation(source: .debugCommand))
            return
        }
        queue.async { [weak self] in
            guard let self, !self.stopping || self.recoveryFailed else { return }
            switch command {
            case "status":
                let state = self.authorizationLock.withLock { (self.authorization.ready, self.lifecycle.paused, self.lifecycle.sleeping) }
                print("主进程仍在运行；保护就绪=\(state.0)；已暂停=\(state.1)；睡眠中=\(state.2)；连接观察=\(self.connectionObserver != nil)；责任尚未独立清除。")
            case "stop":
                self.applicationCallbacks?.status(.restoringAndQuitting)
                self.stop()
            case "restore" where self.operation == .disableInternal:
                if alreadyRestored { self.applicationCallbacks?.status(.manualConfiguration) }
                else { self.pauseForConfiguration(forSleep: false) }
            case "confirm-user" where self.operation == .disableInternal:
                self.reapplication.cancel()
                traceInternalLifecycle(.configurationConfirmationStarted)
                do {
                    try self.confirmUserConfiguration()
                    if let record = self.record {
                        self.applicationCallbacks?.expectation(try InternalApplicationExpectation(record: record))
                    }
                    traceInternalLifecycle(.configurationConfirmationFinished, succeeded: true)
                    self.applicationCallbacks?.status(.manualConfiguration)
                } catch {
                    traceInternalLifecycle(.configurationConfirmationFailed, succeeded: false, error: error)
                    self.applicationCallbacks?.status(.confirmationFailed)
                    print("用户配置未获确认；原基准及恢复责任保留。")
                }
            case "reapply" where self.operation == .disableInternal:
                self.reapplication.cancel()
                traceSwitch("worker_reapply_started")
                do { try self.reapply() }
                catch {
                    traceSwitch("worker_reapply_failed", error: error)
                    print("重新应用未完成；保留当前基准及恢复责任。")
                }
            case "crash": _exit(99)
            case "lose-guard": _ = kill(self.child, SIGKILL)
            default: print("有效命令：status / restore / confirm-user / reapply / stop / crash / lose-guard / invalidate-connection；前三项配置命令仅用于受保护停用验证。")
            }
        }
    }

    private func emitCandidateLifecycle(_ stage: InternalLifecycleStage, observation: (UInt64, InternalSleepContext)?,
                                        succeeded: Bool? = nil, topology: InternalRecoveryTopologyContext? = nil) {
        guard let (timestamp, context) = observation else { return }
        traceInternalLifecycle(stage, succeeded: succeeded, observedAt: timestamp,
                               recoveryTopology: topology, sleepContext: context)
    }

    private func traceEpochLifecycle(_ stage: InternalLifecycleStage, epoch: UUID,
                                     succeeded: Bool? = nil, topology: InternalRecoveryTopologyContext? = nil) {
        let observation = authorizationLock.withLock { () -> (UInt64, InternalSleepContext)? in
            guard lifecycle.sleepEpoch == epoch, lifecycle.permitsRecovery,
                  !lifecycle.faulted, !lifecycle.stopRequested else { return nil }
            if stage == .wakeTopologyReady { observedWakeWaitingEpoch = nil }
            if stage == .wakeTopologyWaiting { observedWakeWaitingEpoch = epoch }
            guard disableBatchBudget != nil, let at = try? ContinuousClock.nanoseconds() else { return nil }
            return (at, InternalSleepContext(lifecycle))
        }
        guard disableBatchBudget != nil else {
            traceInternalLifecycle(stage, succeeded: succeeded, recoveryTopology: topology)
            return
        }
        emitCandidateLifecycle(stage, observation: observation, succeeded: succeeded, topology: topology)
    }

    private func checkProtection(_ record: RecoveryRecord) throws {
        do { try applicationCallbacks?.checkAccess() }
        catch let error as InternalControlCancellation { throw error }
        catch { loseProtection(); throw error }
        if operation == .disableInternal { try powerGate.check() }
        try checkProtectedPeer()
        try authorizationLock.withLock {
            guard authorization.ready && !lifecycle.faulted else { throw GuardError.protectionLost }
            guard !lifecycle.pauseRequested else { throw InternalControlCancellation.pauseRequested }
            guard lifecycle.permitsControls else { throw InternalControlCancellation.pauseRequested }
            try authorization.authorize(record: record)
        }
        guard applicationIsCurrent?() != false else { throw InternalControlCancellation.pauseRequested }
    }

    private func checkAppliedOwnerProtection(_ expected: RecoveryRecord) throws {
        try applicationCallbacks?.checkAccess()
        try powerGate.check()
        try checkProtectedPeer()
        guard try store.load() == expected, record == expected else { throw RecoveryError.unfinishedTransaction }
        try authorizationLock.withLock {
            guard lifecycle.permitsControls, !lifecycle.paused, authorization.ready else { throw GuardError.protectionLost }
            try authorization.verifyAcknowledgement(record: expected)
        }
        guard applicationIsCurrent?() != false else { throw InternalControlCancellation.pauseRequested }
    }

    private func watchAppliedOwnerFault() throws {
        guard let budget = disableBatchBudget, let descriptor = budget.appliedOwnerFaultDirectoryDescriptor,
              let owned = record, child > 1, applicationCallbacks != nil else { throw GuardError.identity }
        try budget.prepareAppliedOwner(owned, appPID: getppid(), ownerPID: getpid(), helperPID: child) {
            try self.checkAppliedOwnerProtection(owned)
        }
        let watched = fcntl(descriptor, F_DUPFD_CLOEXEC, 0)
        guard watched >= 0 else { throw GuardError.spawn }
        let source = DispatchSource.makeFileSystemObjectSource(fileDescriptor: watched, eventMask: .write, queue: queue)
        source.setCancelHandler { _ = close(watched) }
        let handle: @Sendable () -> Void = { [weak self] in
            guard let self, let budget = self.disableBatchBudget,
                  (try? budget.consumeAppliedOwnerFault(record: owned, verifyProtection: {
                try self.checkAppliedOwnerProtection(owned)
            })) == true else { return }
            guard (try? self.powerGate.check()) != nil, (try? self.store.load()) == owned else { return }
            self.authorizationLock.withLock {
                guard self.lifecycle.permitsControls, !self.lifecycle.paused, self.authorization.ready,
                      (try? self.authorization.verifyAcknowledgement(record: owned)) != nil else { return }
                _exit(InternalDisableBatchBudget.appliedOwnerFaultExitStatus)
            }
        }
        source.setEventHandler(handler: handle)
        source.setRegistrationHandler(handler: handle)
        appliedOwnerFaultSource = source
        source.resume()
    }

    private func checkProtectedPeer() throws {
        guard let channel, try !channel.peerClosed(), kill(child, 0) == 0 else {
            loseProtection()
            throw GuardError.protectionLost
        }
        guard authorizationLock.withLock({ authorization.ready && !lifecycle.faulted }) else {
            throw GuardError.protectionLost
        }
    }

    private func loseProtection(observedAt: UInt64? = try? ContinuousClock.nanoseconds()) {
        reapplication.invalidate()
        let first = authorizationLock.withLock {
            let first = !lifecycle.faulted
            recoveryClock.start(at: observedAt)
            authorization.markLost()
            lifecycle.fail()
            return first
        }
        if first { applicationCallbacks?.faulted() }
    }

    private func connectionInvalidated(
        _ cause: ConnectionInvalidation,
        message: String = "连接安全条件失效；禁止新控制，主进程负责核验恢复。"
    ) {
        // 危险事件立即撤权，不等待控制队列上的快照或握手。
        var invalidation = cause
        let first = authorizationLock.withLock {
            recoveryClock.start(at: cause.recoveryStartedAtNanoseconds)
            authorization.markLost()
            lifecycle.fail()
            invalidation.recoveryStartedAtNanoseconds = recoveryClock.startedAtNanoseconds
            return firstConnectionInvalidation.record(invalidation)
        }
        reapplication.invalidate()
        // 先入异步输出队列，避免停止线程先完成排空并退出。
        if first { traceConnectionObservation(invalidation) }
        queue.async { [weak self] in
            guard let self, !self.stopping else { return }
            self.stop()
        }
        if first {
            applicationCallbacks?.faulted()
            if let observedAt = cause.recoveryStartedAtNanoseconds {
                traceInternalLifecycle(.firstConnectionInvalidation, observedAt: observedAt,
                                       invalidationSource: cause.source)
            }
            else { print("首个连接失效计时不可用；不能据此判定恢复时限通过。") }
        }
        print(message)
    }

    private func startConnectionObserver(responsibility: InternalDisplayResponsibility?) throws {
        guard connectionObserver == nil else { throw GuardError.protectionLost }
        let epoch = UUID()
        authorizationLock.withLock { connectionObserverEpoch = epoch }
        let observer = try ConnectionObserver(
            service: matchedHDMIService(), reportsEvents: false,
            expectedDisabledInternal: operation == .disableInternal ? internalDisplayIDHint : nil,
            expectedInternalRegistryID: operation == .disableInternal ? responsibility?.hardwareIdentity?.registryEntryID : nil,
            diagnosticRole: .controller,
            onReconfiguration: { [weak self] in
                self?.queue.async { [weak self] in
                    guard let self, self.recoveryFailed,
                          self.authorizationLock.withLock({ self.connectionObserverEpoch == epoch }) else { return }
                    self.scheduleRecoveryRetry(after: 0)
                }
            }
        ) { [weak self] invalidation in
            self?.connectionInvalidated(
                invalidation,
                message: "连接安全条件失效 [\(invalidation.source.rawValue)]；禁止新控制，主进程负责核验恢复。"
            )
        }
        connectionObserver = observer
        try observer.start()
    }

    private func stopConnectionObserver() {
        // 先排空旧观察器；已收到的负面事件仍会锁存到当前会话。
        connectionObserver?.stopObserving()
        connectionObserver = nil
        authorizationLock.withLock { connectionObserverEpoch = nil }
    }

    fileprivate func displayChangedForRecovery() {
        // 接管观察退出后仍保留恢复事件，避免错过重试窗口后的显示重连。
        queue.async { [weak self] in
            guard let self, self.recoveryFailed else { return }
            self.scheduleRecoveryRetry(after: 0)
        }
    }

    private func checkRecoveryAccess() throws {
        guard operation == .disableInternal else { return }
        try powerGate.check()
        try authorizationLock.withLock {
            guard lifecycle.permitsRecovery else { throw InternalPowerGateError.suspended }
            let wakeEpoch = activeWakeRecoveryEpoch ?? wakePreflightEpoch
            if let wakeEpoch, !stopping {
                guard lifecycle.sleepEpoch == wakeEpoch else { throw InternalPowerGateError.suspended }
                guard !lifecycle.faulted, !lifecycle.stopRequested,
                      let elapsed = recoveryClock.elapsedNanoseconds(),
                      elapsed < internalWakeRecoveryBudgetNanoseconds else { throw GuardError.suspended }
            }
        }
    }

    private func checkWakePreflightAccess(_ expected: RecoveryRecord, epoch: UUID, consume: Bool = false) throws {
        try powerGate.check()
        try checkProtectedPeer()
        guard try store.load() == expected else { throw RecoveryError.unfinishedTransaction }
        try authorizationLock.withLock {
            guard lifecycle.sleepEpoch == epoch, lifecycle.canCheckWakeTopology else {
                throw InternalPowerGateError.suspended
            }
            guard authorization.ready else { throw GuardError.protectionLost }
            // 醒后只读核验既有责任，尚未进入新控制事务。
            try authorization.verifyAcknowledgement(record: expected)
            guard !expected.sourceUnresolved else { throw RecoveryError.unresolvedSource }
            if lifecycle.normalWakeReadiness || lifecycle.pausedWakeReadiness {
                guard !expected.requiresRecovery, confirmedWakeTopology?.record == expected else {
                    throw GuardError.protectionLost
                }
            }
            if !lifecycle.normalWakeReadiness {
                guard let elapsed = wakeClock.elapsedNanoseconds(),
                      elapsed < lifecycle.wakeBudget else { throw GuardError.suspended }
            }
            if consume { wakePreflightEpoch = epoch }
        }
        try powerGate.check()
        try checkProtectedPeer()
        guard try store.load() == expected else { throw RecoveryError.unfinishedTransaction }
    }

    private func readGuardSnapshot(_ record: RecoveryRecord) throws -> Snapshot {
        if operation == .disableInternal { try powerGate.check() }
        let snapshot = try freshGuardSnapshot(responsibility: record.internalDisplay, numericIDHint: internalDisplayIDHint)
        if operation == .disableInternal { try powerGate.check() }
        return snapshot
    }

    private func pausedSnapshot(_ record: RecoveryRecord) throws -> Snapshot {
        try checkProtectedPeer()
        let before = try readGuardSnapshot(record)
        let after = try readGuardSnapshot(record)
        guard clamshellState() == "开盖",
              after.assessment.issues.allSatisfy({ [.noExternalDisplay, .externalNotOnline, .externalNotActive].contains($0) }),
              try store.load() == record else { throw GuardError.suspended }
        guard before == after, after.assessment.isSupported,
              after.displays.count == 2,
              after.displays.allSatisfy({ $0.isActive && $0.isOnline && !$0.isMirrored }) else { throw GuardError.unstable }
        try checkProtectedPeer()
        return after
    }

    @discardableResult
    private func pauseForConfiguration(
        forSleep: Bool,
        attempt: Int = 0
    ) -> Bool {
        guard operation == .disableInternal, !stopping else { return false }
        reapplication.cancel()
        if !forSleep { authorizationLock.withLock { _ = lifecycle.requestPause() } }
        let (epoch, normalReadiness, pausedReadiness, budget) = authorizationLock.withLock {
            (lifecycle.sleepEpoch, forSleep && lifecycle.normalWakeReadiness, forSleep && lifecycle.pausedWakeReadiness, lifecycle.wakeBudget)
        }
        let readOnlyWake = normalReadiness || pausedReadiness
        let previousWakeRecoveryEpoch = activeWakeRecoveryEpoch
        activeWakeRecoveryEpoch = forSleep && authorizationLock.withLock {
            lifecycle.sleepEpoch == epoch && lifecycle.wakeRecoveryRequired && !lifecycle.sleeping
        } ? epoch : nil
        defer { activeWakeRecoveryEpoch = previousWakeRecoveryEpoch }
        var wakePreflightRecord: RecoveryRecord?
        let shouldPreflightWake = forSleep && authorizationLock.withLock {
            lifecycle.sleepEpoch == epoch && lifecycle.shouldRecoverAfterWake && lifecycle.resumeAfterWake &&
                !lifecycle.faulted && !lifecycle.stopRequested && wakePreflightEpoch != epoch
        }
        var attemptedWakePreflight = false
        var completedWakePreflight = false
        var checkingWakeTopology = false
        var observedTopology: InternalRecoveryTopologyContext?
        do {
            if shouldPreflightWake {
                attemptedWakePreflight = true
                guard let expected = record else { throw GuardError.missingRecord }
                wakePreflightRecord = expected
                try expected.validate()
                guard let responsibility = expected.internalDisplay, responsibility.baseline,
                      let hardware = responsibility.hardwareIdentity,
                      let id = internalDisplayIDHint ?? responsibility.numericIDHint else { throw GuardError.identity }
                try hardware.validate()
                try checkWakePreflightAccess(expected, epoch: epoch)
                // 先取当前时刻，再读耗时，避免两次采样间隔延长原预算。
                let now = try ContinuousClock.nanoseconds()
                guard let deadline = internalWakeWitnessDeadline(now: now, elapsed: recoveryClock.elapsedNanoseconds(), normalReadiness: normalReadiness) else {
                    throw GuardError.suspended
                }
                let state = try freshInternalDisplay(
                    identity: responsibility.identity, numericIDHint: id, hardwareIdentity: hardware,
                    deadlineNanoseconds: deadline,
                    checkAccess: { try self.checkWakePreflightAccess(expected, epoch: epoch) }
                )
                guard state.matches(identity: responsibility.identity, hardwareIdentity: hardware) else {
                    throw GuardError.identity
                }
                try checkWakePreflightAccess(expected, epoch: epoch, consume: true)
                internalDisplayIDHint = state.id
                completedWakePreflight = true
            }
            if forSleep, authorizationLock.withLock({ lifecycle.sleepEpoch == epoch && lifecycle.canCheckWakeTopology }),
               let expected = record,
               topologyWaitingEpoch == epoch || confirmedWakeTopology?.record == expected {
                checkingWakeTopology = true
                traceInternalLifecycle(.wakeTopologyCheckStarted)
                guard let anchor = confirmedWakeTopology, anchor.record == expected else {
                    throw RecoveryError.identityConflict
                }
                try checkWakePreflightAccess(expected, epoch: epoch)
                let snapshot = try readGuardSnapshot(expected)
                observedTopology = InternalRecoveryTopologyContext(snapshot: snapshot)
                guard clamshellState() == "开盖", let responsibility = expected.internalDisplay,
                      let id = internalDisplayIDHint,
                      let deadline = internalWakeWitnessDeadline(
                        now: try ContinuousClock.nanoseconds(),
                        elapsed: (pausedReadiness ? pausedWakeClock : recoveryClock).elapsedNanoseconds(),
                        normalReadiness: normalReadiness, budget: budget
                      ) else { throw GuardError.suspended }
                let state = try freshInternalDisplay(
                    identity: responsibility.identity, numericIDHint: id,
                    hardwareIdentity: responsibility.hardwareIdentity, deadlineNanoseconds: deadline,
                    checkAccess: { try self.checkWakePreflightAccess(expected, epoch: epoch) }
                )
                let waiting = try anchor.isWaiting(current: snapshot, internalState: state, record: expected,
                                                   pausedReadiness: pausedReadiness)
                try checkWakePreflightAccess(expected, epoch: epoch)
                if waiting {
                    traceEpochLifecycle(.wakeTopologyWaiting, epoch: epoch, topology: observedTopology)
                    topologyWaitingEpoch = epoch
                    throw GuardError.externalTopologyPending
                }
                traceEpochLifecycle(.wakeTopologyReady, epoch: epoch, succeeded: true, topology: observedTopology)
                checkingWakeTopology = false
                topologyWaitingEpoch = nil
            }
            var restored: RecoveryRecord
            if readOnlyWake {
                guard let current = record, let anchor = confirmedWakeTopology,
                      current == anchor.record, !current.requiresRecovery, !current.sourceUnresolved,
                      try store.load() == current else { throw RecoveryError.identityConflict }
                // 正常就绪只读核验 C，不进入可能重新挂责并写显示设置的恢复路径。
                restored = current
            } else {
                restored = try InternalSleepPreparation.restore(checkAccess: { try self.checkRecoveryAccess() }, stopObserving: {
                    traceInternalLifecycle(.observerDrainStarted)
                    stopConnectionObserver()
                    traceInternalLifecycle(.observerDrainFinished)
                }, operation: { try restoreRecord() })
                record = restored
            }
            traceInternalLifecycle(.pauseVerificationStarted)
            let snapshot = try pausedSnapshot(restored)
            if readOnlyWake {
                guard let anchor = confirmedWakeTopology else { throw RecoveryError.identityConflict }
                try anchor.verifyComplete(current: snapshot, record: restored)
            } else {
                guard let responsibility = restored.internalDisplay else { throw GuardError.identity }
                try restored.resumeInternalObservation(
                    current: snapshot.layout(),
                    internalEnabled: snapshot.builtInDisplay(identity: responsibility.identity).isActive
                )
                guard try store.load() == record else { throw RecoveryError.unfinishedTransaction }
                try store.save(restored)
                record = restored
                confirmedWakeTopology = try? InternalWakeTopologyReadiness(record: restored, snapshot: snapshot)
            }
            let pauseObservation = try authorizationLock.withLock { () throws -> (UInt64, InternalSleepContext)? in
                guard lifecycle.permitsRecovery, lifecycle.sleepEpoch == epoch,
                      !lifecycle.faulted, !lifecycle.stopRequested else { throw InternalPowerGateError.suspended }
                if normalReadiness {
                    guard lifecycle.normalWakeReadiness, let anchor = confirmedWakeTopology,
                          try store.load() == restored else { throw GuardError.protectionLost }
                    normalWakeReapplication = InternalNormalWakeReapplication(
                        epoch: epoch, topology: anchor, verifiedAt: try ContinuousClock.nanoseconds()
                    )
                } else if activeWakeRecoveryEpoch == epoch || wakePreflightEpoch == epoch {
                    guard !pausedReadiness || lifecycle.pausedWakeReadiness,
                          let elapsed = wakeClock.elapsedNanoseconds(),
                          elapsed < lifecycle.wakeBudget else { throw GuardError.suspended }
                }
                lifecycle.didRestore(writeFreeConfigurationConfirmed:
                    confirmedWakeTopology?.record == restored && disableBatchBudget?.allowsNormalWakeReadiness != false)
                guard disableBatchBudget != nil, let at = try? ContinuousClock.nanoseconds() else { return nil }
                return (at, InternalSleepContext(lifecycle))
            }
            if disableBatchBudget == nil { traceInternalLifecycle(.pauseVerificationFinished) }
            else { emitCandidateLifecycle(.pauseVerificationFinished, observation: pauseObservation) }
            resetRecoveryCycle(expectedSleepEpoch: epoch)
            guard authorizationLock.withLock({ lifecycle.sleepEpoch == epoch && lifecycle.permitsRecovery }) else { return false }
            if let applicationCallbacks {
                if let expectation = try? InternalApplicationExpectation(record: restored) {
                    applicationCallbacks.expectation(expectation)
                }
                applicationCallbacks.status(.manualConfiguration)
            }
            print("已恢复并暂停；可手动设置 C 后输入 confirm-user，再输入 reapply；输入 stop 恢复退出。保护进程继续等待真实退出。")
            scheduleWakeReapplication(epoch: epoch)
            return true
        } catch {
            // A stop can race the last pending read. Decide cancellation and retry from one snapshot.
            let pending = error as? GuardError == .externalTopologyPending
            let (cancelled, readinessDelay) = authorizationLock.withLock { () -> (Bool, TimeInterval?) in
                let stopped = internalWakeWaitingStopIsCancellation(normalReadiness: normalReadiness,
                    checkingWakeTopology: checkingWakeTopology, error: error, epoch: epoch,
                    waitingStopEpoch: stoppedWakeWaitingEpoch, lifecycle: lifecycle)
                if checkingWakeTopology, !pending, observedWakeWaitingEpoch == epoch { observedWakeWaitingEpoch = nil }
                if stopped || (normalReadiness && !lifecycle.faulted && !lifecycle.stopRequested &&
                    (lifecycle.sleepEpoch != epoch || !lifecycle.resumeAfterWake)) {
                    return (true, nil)
                }
                guard (attemptedWakePreflight && !completedWakePreflight) || pending else { return (false, nil) }
                return (false, internalWakeInformationRetryDelay(
                    error: error, elapsed: wakeClock.elapsedNanoseconds(), lifecycle: lifecycle))
            }
            if cancelled { return false }
            if normalReadiness, !pending,
               error as? InternalPowerGateError != .suspended { loseProtection() }
            if checkingWakeTopology, !pending {
                traceInternalLifecycle(.wakeTopologyRejected, succeeded: false, error: error, recoveryTopology: observedTopology)
            }
            if error as? InternalPowerGateError == .suspended {
                print("恢复等待系统完成唤醒；保护、模式意图及责任继续保留。")
                return false
            }
            if let delay = readinessDelay {
                guard let expected = wakePreflightRecord ?? (topologyWaitingEpoch == epoch ? confirmedWakeTopology?.record : nil) else {
                    loseProtection()
                    stop()
                    return false
                }
                do {
                    try checkWakePreflightAccess(expected, epoch: epoch)
                } catch let error as InternalPowerGateError where error == .suspended {
                    return false
                } catch {
                    loseProtection()
                    stop()
                    return false
                }
                queue.asyncAfter(deadline: .now() + delay) { [weak self] in
                    guard let self, !self.stopping,
                          self.powerGate.isReady,
                          self.authorizationLock.withLock({
                              self.lifecycle.sleepEpoch == epoch && self.lifecycle.canCheckWakeTopology
                          }) else { return }
                    _ = self.pauseForConfiguration(forSleep: true, attempt: attempt)
                }
                return false
            }
            if !normalReadiness, !attemptedWakePreflight || completedWakePreflight, forSleep,
               let delay = authorizationLock.withLock({
                   internalWakeVerificationRetryDelay(error: error, attempt: attempt, lifecycle: lifecycle)
               }) {
                queue.asyncAfter(deadline: .now() + delay) { [weak self] in
                    guard let self, !self.stopping,
                          self.authorizationLock.withLock({ self.lifecycle.sleepEpoch == epoch && self.lifecycle.shouldRecoverAfterWake }) else { return }
                    _ = self.pauseForConfiguration(forSleep: true, attempt: attempt + 1)
                }
                return false
            }
            traceInternalLifecycle(.restorationFailed, succeeded: false, error: error)
            loseProtection()
            print("暂停前恢复未能核验；保留责任，转入恢复退出。")
            stop()
            return false
        }
    }

    private func confirmUserConfiguration() throws {
        guard operation == .disableInternal, !stopping,
              authorizationLock.withLock({ lifecycle.permitsControls }),
              let current = try store.load(), current == record else { throw GuardError.suspended }
        let snapshot = try pausedSnapshot(current)
        let observed = try confirmProtectedInternalConfiguration(record: current, snapshot: snapshot)
        guard authorizationLock.withLock({ lifecycle.permitsControls }) else { throw GuardError.suspended }
        try store.save(observed)
        record = observed
        confirmedWakeTopology = try? InternalWakeTopologyReadiness(record: observed, snapshot: snapshot)
        stopConnectionObserver()
        authorizationLock.withLock {
            normalWakeReapplication = nil
            lifecycle.didConfirmUserConfiguration(writeFreeConfigurationConfirmed:
                confirmedWakeTopology?.record == observed && disableBatchBudget?.allowsNormalWakeReadiness != false)
        }
        print("已确认用户 C；不修改显示设置，后续恢复以 C 为准。")
    }

    private func reapply(stillCurrent: @escaping @Sendable () -> Bool = { true }, expectedSleepEpoch: UUID? = nil) throws {
        let (verifiedEpoch, readiness) = try authorizationLock.withLock { () throws -> (UUID, InternalNormalWakeReapplication?) in
            guard expectedSleepEpoch == nil || lifecycle.sleepEpoch == expectedSleepEpoch else {
                throw InternalPowerGateError.suspended
            }
            return (lifecycle.sleepEpoch, normalWakeReapplication)
        }
        do {
            guard operation == .disableInternal, !stopping, stillCurrent(),
                  authorizationLock.withLock({ lifecycle.paused && lifecycle.permitsControls }),
                  let current = try store.load(), current == record else { throw GuardError.suspended }
            let snapshot = try pausedSnapshot(current)
            try readiness?.verify(current: snapshot, record: current, epoch: authorizationLock.withLock { lifecycle.sleepEpoch })
            let prepared = try prepareProtectedInternalReapplication(record: current, snapshot: snapshot)
            guard stillCurrent(), let responsibility = current.internalDisplay else { throw GuardError.suspended }
            internalDisplayIDHint = try snapshot.builtInDisplay(identity: responsibility.identity).id
            do {
                try startConnectionObserver(responsibility: responsibility)
                try checkProtectedPeer()
                let reapplicationObservation = try authorizationLock.withLock { () throws -> (UInt64, InternalSleepContext)? in
                    guard lifecycle.sleepEpoch == verifiedEpoch else {
                        throw InternalPowerGateError.suspended
                    }
                    if let readiness { try readiness.verifyPrepared(prepared, epoch: lifecycle.sleepEpoch) }
                    try lifecycle.beginReapplication(isCurrent: stillCurrent())
                    normalWakeReapplication = nil
                    guard disableBatchBudget != nil, expectedSleepEpoch != nil,
                          let at = try? ContinuousClock.nanoseconds() else { return nil }
                    return (at, InternalSleepContext(lifecycle))
                }
                emitCandidateLifecycle(.wakeReapplicationStarted, observation: reapplicationObservation)
                if expectedSleepEpoch != nil { applicationCallbacks?.status(.applying) }
                resetRecoveryCycle(expectedSleepEpoch: verifiedEpoch)
                applicationIsCurrent = stillCurrent
                defer { applicationIsCurrent = nil }
                applicationCallbacks?.expectation(try InternalApplicationExpectation(record: prepared))
                try applyPrepared(prepared, wakeReadiness: readiness)
                if !stopping && authorizationLock.withLock({
                    lifecycle.sleepEpoch == verifiedEpoch && lifecycle.verifiedApplicationStatus == .applied
                }) {
                    print("重新应用已独立读回；沿用同一保护进程及最新用户 C，输入 restore 或 stop 恢复。")
                    applicationCallbacks?.status(.applied)
                }
            } catch {
                if authorizationLock.withLock({ lifecycle.pauseAfterFailure(error, protectionReady: authorization.ready) }) {
                    if authorizationLock.withLock({ lifecycle.permitsRecovery }) {
                        pauseForConfiguration(forSleep: true)
                    }
                } else {
                    loseProtection()
                    stop()
                }
                throw error
            }
        } catch {
            if let readiness, error as? InternalPowerGateError != .suspended,
               authorizationLock.withLock({ lifecycle.sleepEpoch == readiness.epoch && lifecycle.shouldResumeAfterWake }) {
                loseProtection()
                stop()
            }
            throw error
        }
    }

    private func prepareForSleep() -> Bool {
        let result = authorizationLock.withLock { () -> (Bool, (UInt64, InternalSleepContext)?) in
            guard powerGate.willSleep() else { return (false, nil) }
            let previousEpoch = lifecycle.sleepEpoch
            guard lifecycle.willSleep() else { return (false, nil) }
            if lifecycle.sleepEpoch != previousEpoch {
                pausedWakeClock.reset()
                wakePreflightEpoch = nil
                normalWakeReapplication = nil
                observedWakeWaitingEpoch = nil
                stoppedWakeWaitingEpoch = nil
            }
            guard disableBatchBudget != nil, let at = try? ContinuousClock.nanoseconds() else { return (true, nil) }
            return (true, (at, InternalSleepContext(lifecycle)))
        }
        guard result.0 else { return false }
        recoveryClock.willSleep()
        reapplication.invalidate()
        let timestamp = try? ContinuousClock.nanoseconds()
        let candidate = disableBatchBudget != nil
        // 观察排空可能等待在途控制，不能占用电源确认回调。
        queue.async { [weak self] in
            if candidate { self?.emitCandidateLifecycle(.sleepRequested, observation: result.1) }
            else { traceInternalLifecycle(.sleepRequested, observedAt: timestamp) }
            if let self, self.child > 1, self.authorizationLock.withLock({
                self.authorization.ready && self.lifecycle.wakeRecoveryRequired
                    && !self.lifecycle.stopRequested && !self.lifecycle.faulted
            }) {
                self.applicationCallbacks?.wakeReadinessWaiting?()
            }
            self?.stopConnectionObserver()
        }
        return true
    }

    private func didPrepareForSleep(accepted: Bool, acknowledged: Bool) {
        guard accepted else { return }
        powerGate.didAcknowledgeSleep(acknowledged)
        let observation = authorizationLock.withLock { () -> (UInt64, InternalSleepContext)? in
            lifecycle.finishSleepPreparation(acknowledged: acknowledged)
            guard disableBatchBudget != nil, let at = try? ContinuousClock.nanoseconds() else { return nil }
            return (at, InternalSleepContext(lifecycle))
        }
        if !acknowledged { loseProtection() }
        let timestamp = try? ContinuousClock.nanoseconds()
        let candidate = disableBatchBudget != nil
        queue.async { [weak self] in
            if candidate { self?.emitCandidateLifecycle(.powerAcknowledged, observation: observation, succeeded: acknowledged) }
            else { traceInternalLifecycle(.powerAcknowledged, succeeded: acknowledged, observedAt: timestamp) }
            self?.recoverAfterWake()
        }
    }

    private func didWake() {
        let timestamp = try? ContinuousClock.nanoseconds()
        guard powerGate.didWake() else { return }
        recoveryClock.didWake()
        let wake = authorizationLock.withLock { () -> (UUID, Bool, (UInt64, InternalSleepContext)?) in
            lifecycle.didWake()
            if !lifecycle.normalWakeReadiness { wakeClock.start(at: timestamp) }
            if batchWakeEpoch == nil {
                batchWakeAt = timestamp ?? 0
                batchWakeEpoch = lifecycle.sleepEpoch
            }
            let observation = disableBatchBudget != nil ? timestamp.map { ($0, InternalSleepContext(lifecycle)) } : nil
            return (lifecycle.sleepEpoch, lifecycle.wakeRecoveryRequired && !lifecycle.sleeping &&
                    !lifecycle.faulted && !lifecycle.stopRequested, observation)
        }
        if wake.1 { enforceWakeRecoveryDeadline(epoch: wake.0) }
        let candidate = disableBatchBudget != nil
        queue.async { [weak self] in
            if candidate { self?.emitCandidateLifecycle(.systemHasPoweredOn, observation: wake.2) }
            else { traceInternalLifecycle(.systemHasPoweredOn, observedAt: timestamp) }
            self?.recoverAfterWake()
        }
    }

    private func enforceWakeRecoveryDeadline(epoch: UUID) {
        let decision = authorizationLock.withLock {
            let elapsed = wakeClock.elapsedNanoseconds()
            let decision = internalWakeRecoveryDeadlineDecision(
                epoch: epoch, lifecycle: &lifecycle, elapsed: elapsed
            )
            if decision == .expired { authorization.markLost() }
            return decision
        }
        switch decision {
        case .stale:
            return
        case .wait(let delay):
            DispatchQueue.global().asyncAfter(deadline: .now() + delay) { [weak self] in
                self?.enforceWakeRecoveryDeadline(epoch: epoch)
            }
        case .expired:
            applicationCallbacks?.faulted()
            reapplication.invalidate()
            queue.async { [weak self] in self?.stop() }
        }
    }

    private func recoverAfterWake() {
        guard authorizationLock.withLock({ lifecycle.permitsRecovery }) else { return }
        if stopping || authorizationLock.withLock({ lifecycle.stopRequested || lifecycle.faulted }) {
            stop()
        } else if authorizationLock.withLock({ lifecycle.shouldRecoverAfterWake }) {
            // 只在独立核验 C 并恢复观察后，才允许调度新的停用。
            _ = pauseForConfiguration(forSleep: true)
        }
    }

    private func scheduleWakeReapplication(attempt: Int = 0, epoch: UUID? = nil) {
        let epoch = epoch ?? authorizationLock.withLock { lifecycle.sleepEpoch }
        guard !stopping, authorizationLock.withLock({ lifecycle.sleepEpoch == epoch && lifecycle.shouldResumeAfterWake && authorization.ready }) else { return }
        reapplication.schedule { [weak self] isCurrent in
            guard let self, isCurrent(),
                  self.authorizationLock.withLock({ self.lifecycle.sleepEpoch == epoch && self.lifecycle.shouldResumeAfterWake && self.authorization.ready }) else { return }
            withoutActuallyEscaping(isCurrent) { isCurrent in
                do { try self.reapply(stillCurrent: isCurrent, expectedSleepEpoch: epoch) }
                catch {
                    if error as? GuardError == .unstable, attempt < 2 {
                        self.scheduleWakeReapplication(attempt: attempt + 1, epoch: epoch)
                    } else {
                        print("醒后重新应用未完成；保持恢复责任，不自动采纳新的用户配置。")
                    }
                }
            }
        }
    }

    private func resetRecoveryCycle(expectedSleepEpoch: UUID? = nil) {
        authorizationLock.withLock {
            guard !lifecycle.faulted, !lifecycle.stopRequested,
                  expectedSleepEpoch == nil || lifecycle.sleepEpoch == expectedSleepEpoch else { return }
            recoveryEpoch = UUID()
            recoveryRetryScheduled = false
            wakePreflightEpoch = nil
            topologyWaitingEpoch = nil
            recoveryClock.reset()
            recoveryFailed = false
        }
    }

    private func restoreRecord() throws -> RecoveryRecord {
        try checkRecoveryAccess()
        guard let record else { throw GuardError.missingRecord }
        let contract = try ProtectionHandshake(
            session: record.session, generation: record.generation, parentPID: getpid(),
            internalDisplayIdentity: record.internalDisplay?.identity,
            internalDisplayHardwareIdentity: record.internalDisplay?.hardwareIdentity
        )
        return try recoverGuardRecord(
            store: store, contract: contract,
            snapshotReader: { try self.readGuardSnapshot(record) },
            internalReader: { identity in
                guard let id = self.internalDisplayIDHint else { throw GuardError.identity }
                return try freshInternalDisplay(identity: identity, numericIDHint: id,
                                                hardwareIdentity: record.internalDisplay?.hardwareIdentity)
            },
            enableInternal: { restoring in
                guard let enableTransaction = self.enableTransaction else { throw GuardError.protectionLost }
                try enableTransaction.enableInternalForRecovery(
                    record: restoring, loadRecord: { try self.store.load() },
                    trace: { traceInternalLifecycle($0, cgError: $1) },
                    nativeCall: { invoke in
                        try self.checkRecoveryAccess()
                        // CGBegin 返回后，setEnabled 才安装 Cancel defer。
                        return try self.powerGate.perform(invoke)
                    },
                    completionCall: { invoke in
                        try observeInternalRecoveryCommit(invoke, nativeCall: { operation in
                            try self.checkRecoveryAccess()
                            return try self.powerGate.perform(operation)
                        })
                    },
                    internalReader: { identity in
                        try self.checkRecoveryAccess()
                        try self.powerGate.check()
                        guard let id = self.internalDisplayIDHint else { throw GuardError.identity }
                        let state = try freshInternalDisplay(identity: identity, numericIDHint: id,
                                                             hardwareIdentity: restoring.internalDisplay?.hardwareIdentity)
                        try self.checkRecoveryAccess()
                        return state
                    }
                )
            },
            originWriter: { _, origins in
                guard self.operation == .disableInternal else { throw GuardError.protectionLost }
                // Complete 消费配置句柄；超时由外层下一次访问检查处理，避免 defer 取消已消费句柄。
                try configureOrigins(
                    origins, option: .forSession,
                    nativeCall: { invoke in
                        try self.checkRecoveryAccess()
                        return try self.powerGate.perform(invoke)
                    },
                    validateBeforeCommit: { try self.checkRecoveryAccess() }
                )
            },
            layoutRejected: { traceInternalLifecycle(.layoutRestoreRejected, succeeded: false, recoveryLayout: $0) },
            topologyObserved: { traceInternalLifecycle(.recoveryTopologyObserved, recoveryTopology: $0) },
            trace: { traceInternalLifecycle($0) },
            checkAccess: { try self.checkRecoveryAccess() }
        )
    }

    private func finishStop() -> Never {
        let notified = applicationCallbacks?.stopped(authorizationLock.withLock { lifecycle.faulted })
        exit(notified == false ? EXIT_FAILURE : EXIT_SUCCESS)
    }

    private func stop() {
        reapplication.cancel()
        authorizationLock.withLock { lifecycle.requestStop() }
        stopping = true
        recoveryFailed = false
        if applicationCallbacks != nil, record == nil, child == 0 {
            do {
                if try store.load() == nil {
                    finishStop()
                }
            } catch {
                applicationCallbacks?.status(.quitFailed)
                return
            }
        }
        recoveryClock.start()
        guard operation != .disableInternal || authorizationLock.withLock({ lifecycle.permitsRecovery }) else {
            recoveryFailed = true
            applicationCallbacks?.status(.quitFailed)
            print("退出请求已保留；等待唤醒后恢复，保护与责任继续保留。")
            return
        }
        do {
            let verifiedSleepEpoch = authorizationLock.withLock { lifecycle.sleepEpoch }
            // 恢复 Complete 会重建链路；沿用切回双屏时先停止控制观察的边界。
            record = try InternalSleepPreparation.restore(checkAccess: { try self.checkRecoveryAccess() }, stopObserving: {
                traceInternalLifecycle(.observerDrainStarted)
                stopConnectionObserver()
                traceInternalLifecycle(.observerDrainFinished)
            }, operation: { try restoreRecord() })
            // 恢复不等待诊断；退出前才收束回调，保留触发本轮撤权的记录。
            drainConnectionObservations(afterStoppingProducer: stopConnectionObserver)
            if authorizationLock.withLock({ authorization.ready }) {
                do { try channel?.send(GuardCommand.quiesce) }
                catch {
                    loseProtection()
                    print("辅助进程失效；禁止新控制，已核验的恢复结果仍保留。")
                }
            } else {
                print("保护失效；禁止新控制，恢复结果已核验。")
            }
            print("主进程核验完成；辅助进程将等待主进程退出后独立读回，记录暂不清除。")
            let canExit = authorizationLock.withLock {
                lifecycle.beginExitAfterRecovery(verifiedSleepEpoch: verifiedSleepEpoch) {
                    operation != .disableInternal || powerGate.beginExitAfterRecovery()
                }
            }
            guard canExit else {
                print("退出条件已变化；等待重新核验及电源就绪，保护与记录继续保留。")
                return
            }
            if child > 0, let budget = disableBatchBudget, budget.helperFaultDirectoryDescriptor != nil {
                // EOF can precede the waitable exit. Only collect its status after restoration.
                do {
                    if let status = try budget.helperFaultExitStatusIfObserved(child: child) {
                        guard let record, try store.load() == record else { throw RecoveryError.unfinishedTransaction }
                        try budget.recordHelperFaultOwnerRestoration(record, exitedHelper: child, status: status)
                        traceInternalLifecycle(.helperFaultExitObserved)
                    }
                } catch {
                    print("未能保存辅助进程失效后的恢复凭证；保留已恢复记录供核验。")
                }
            }
            finishStop()
        } catch {
            if operation == .disableInternal {
                if error as? InternalPowerGateError == .suspended {
                    recoveryFailed = true
                    applicationCallbacks?.status(.quitFailed)
                    return
                }
                traceInternalLifecycle(.restorationFailed, succeeded: false, error: error)
                loseProtection()
                recoveryFailed = true
                applicationCallbacks?.status(.quitFailed)
                print("恢复未完成；禁止新停用，主进程保留责任。可输入 stop 重试。")
                let elapsed = recoveryClock.elapsedNanoseconds()
                if let delay = internalRecoveryRetryDelay(attemptCount: 1, elapsed: elapsed) {
                    scheduleRecoveryRetry(after: delay)
                } else {
                    print("恢复未能在计时窗口内核验；保留责任与保护，等待显示事件或 stop，不作为时限通过。")
                }
                return
            }
            print("演练核验未完成；保留责任，辅助进程继续等待退出。")
            exit(EXIT_FAILURE)
        }
    }
    private func scheduleRecoveryRetry(after delay: Double) {
        guard !recoveryRetryScheduled, operation != .disableInternal || authorizationLock.withLock({ lifecycle.permitsRecovery }) else { return }
        recoveryRetryScheduled = true
        let epoch = recoveryEpoch
        queue.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self, self.recoveryEpoch == epoch else { return }
            self.recoveryRetryScheduled = false
            guard self.recoveryFailed, self.operation != .disableInternal || self.authorizationLock.withLock({ self.lifecycle.permitsRecovery }) else { return }
            self.stop()
        }
    }
}

final class DisplayGuard: @unchecked Sendable {
    private let channel: GuardChannel
    private let store: RecoveryStore
    private let contract: ProtectionHandshake
    private let readinessRecord: RecoveryRecord
    private let enableTransaction: DisplayEnableTransaction?
    private var internalDisplayIDHint: UInt32?
    private let queue = DispatchQueue(label: "Extilume.display-guard")
    private var parentSource: DispatchSourceProcess?
    private var inputSource: DispatchSourceRead?
    private var helperFaultSource: DispatchSourceFileSystemObject?
    private var helperFaultBudget: InternalDisableBatchBudget?
    private var parentExited = false
    private var attemptCount = 0
    private var lastFailureStage: String?
    private var notificationAt: UInt64?
    private var displayCallbackRegistered = false
    private var screenWakeObserver: RecoveryScreenWakeObserver?
    private var retryScheduled = false
    private let powerGate = InternalPowerGate()
    private var powerObserver: InternalSystemPowerObserver?
    private let recoveryClock = InternalRecoveryClock()

    init(directory: URL, descriptor: Int32) throws {
        channel = try GuardChannel(descriptor: descriptor)
        contract = try channel.receive(ProtectionHandshake.self)
        guard getppid() == contract.parentPID, kill(contract.parentPID, 0) == 0 else { throw GuardError.identity }
        store = try RecoveryStore(directory: directory)
        guard let record = try store.load(), contract.accepts(record: record),
              record.phase == .applying, !record.sourceUnresolved else { throw GuardError.missingRecord }
        readinessRecord = record
        internalDisplayIDHint = record.internalDisplay?.numericIDHint
        enableTransaction = record.internalDisplay == nil ? nil : try DisplayEnableTransaction()
        if let responsibility = record.internalDisplay {
            if let boot = responsibility.hardwareIdentity?.bootSession { recoveryClock.setBootSession(boot) }
            guard responsibility.baseline else { throw GuardError.missingRecord }
            let observer = InternalSystemPowerObserver(
                role: .helper,
                prepareForSleep: { [weak self] in
                    guard let self, self.powerGate.willSleep() else { return false }
                    self.recoveryClock.willSleep()
                    if let timestamp = try? ContinuousClock.nanoseconds() {
                        self.queue.async { traceInternalLifecycle(.sleepRequested, role: .helper, observedAt: timestamp) }
                    }
                    return true
                },
                didPrepareForSleep: { [weak self] accepted, acknowledged in
                    guard let self, accepted else { return }
                    self.powerGate.didAcknowledgeSleep(acknowledged)
                    let timestamp = try? ContinuousClock.nanoseconds()
                    self.queue.async { [weak self] in
                        if let timestamp { traceInternalLifecycle(.powerAcknowledged, role: .helper, succeeded: acknowledged, observedAt: timestamp) }
                        guard let self, self.parentExited else { return }
                        self.attemptRecovery()
                    }
                },
                didWake: { [weak self] in
                    guard let self, self.powerGate.didWake() else { return }
                    self.recoveryClock.didWake()
                    let timestamp = try? ContinuousClock.nanoseconds()
                    self.queue.async { [weak self] in
                        if let timestamp { traceInternalLifecycle(.systemHasPoweredOn, role: .helper, observedAt: timestamp) }
                        guard let self, self.parentExited else { return }
                        self.attemptRecovery()
                    }
                },
                onFailure: { [weak self] in self?.powerGate.invalidate() }
            )
            try observer.start()
            powerObserver = observer
            powerGate.didRegister()
            try powerGate.check()
            let snapshot = try freshGuardSnapshot(responsibility: record.internalDisplay, numericIDHint: internalDisplayIDHint, diagnosticRole: .helper)
            let builtIn = try snapshot.builtInDisplay(identity: responsibility.identity)
            internalDisplayIDHint = builtIn.id
            let independent = try freshInternalDisplay(identity: responsibility.identity, numericIDHint: builtIn.id,
                                                      hardwareIdentity: responsibility.hardwareIdentity, diagnosticRole: .helper)
            try powerGate.check()
            try validateInternalGuardReadiness(
                snapshot: snapshot, record: record, internalState: independent,
                lidOpen: clamshellState() == "开盖"
            )
        } else {
            guard record.baseline == record.applied else { throw GuardError.missingRecord }
        }
    }

    func start() throws {
        if contract.internalDisplayIdentity != nil {
            screenWakeObserver = RecoveryScreenWakeObserver { [weak self] in self?.displayChanged() }
        }
        try queue.sync {
        if contract.internalDisplayIdentity != nil {
            guard CGDisplayRegisterReconfigurationCallback(
                guardDisplayCallback, Unmanaged.passUnretained(self).toOpaque()
            ) == .success else { throw GuardError.protectionLost }
            displayCallbackRegistered = true
        }
        let source = DispatchSource.makeProcessSource(identifier: contract.parentPID, eventMask: .exit, queue: queue)
        source.setEventHandler { [weak self] in
            guard let self, !self.parentExited else { return }
            self.parentExited = true
            self.notificationAt = try? ContinuousClock.nanoseconds()
            self.recoveryClock.start()
            self.inputSource?.cancel()
            self.helperFaultSource?.cancel()
            self.attemptRecovery()
        }
        parentSource = source
        source.resume()
        let input = DispatchSource.makeReadSource(fileDescriptor: channel.descriptor, queue: queue)
        input.setEventHandler { [weak self] in
            guard let self, !self.parentExited else { return }
            do {
                if try self.channel.peerClosed() {
                    self.inputSource?.cancel()
                    self.helperFaultSource?.cancel()
                    return // EOF 不代替父进程退出；父进程仍可能持锁并正在恢复。
                }
                let command = try self.channel.receive(GuardCommand.self)
                if command == .quiesce {
                    print("辅助进程收到停止接管通知；继续保护到主进程实际退出。")
                    self.inputSource?.cancel()
                    self.helperFaultSource?.cancel()
                }
            } catch {
                self.inputSource?.cancel()
                self.helperFaultSource?.cancel()
            }
        }
        inputSource = input
        input.resume()
        guard getppid() == contract.parentPID, kill(contract.parentPID, 0) == 0, try !channel.peerClosed() else {
            throw GuardError.identity
        }
        guard try store.load() == readinessRecord else { throw GuardError.missingRecord }
        if contract.internalDisplayIdentity != nil { try powerGate.check() }
        if ProcessInfo.processInfo.environment["EXTILUME_STABLE_HELPER_LOSS"] == "1" {
            try watchHelperFault()
        }
        try channel.send(GuardReply(ready: contract, powerReady: contract.internalDisplayIdentity == nil ? nil : true))
        }
    }

    deinit {
        helperFaultSource?.cancel()
        powerObserver?.stop()
        if displayCallbackRegistered {
            CGDisplayRemoveReconfigurationCallback(guardDisplayCallback, Unmanaged.passUnretained(self).toOpaque())
        }
    }

    private func watchHelperFault() throws {
        guard contract.internalDisplayIdentity != nil,
              let budget = try InternalDisableBatchBudget.configured(),
              let descriptor = budget.helperFaultDirectoryDescriptor else { throw GuardError.identity }
        let helper = try ApplicationAutomationTarget.read(pid: getpid())
        let owner = try ApplicationAutomationTarget.read(pid: contract.parentPID)
        let watched = fcntl(descriptor, F_DUPFD_CLOEXEC, 0)
        guard watched >= 0 else { throw GuardError.spawn }
        let source = DispatchSource.makeFileSystemObjectSource(fileDescriptor: watched, eventMask: .write, queue: queue)
        source.setCancelHandler { _ = close(watched) }
        helperFaultBudget = budget
        // 注册时也核对一次已发布的请求，避免遗漏目录事件。
        let handle: @Sendable () -> Void = { [weak self] in
            guard let self, let budget = self.helperFaultBudget, !self.parentExited, getppid() == self.contract.parentPID,
                  (try? self.channel.peerClosed()) == false, self.powerGate.isReady,
                  let record = try? self.store.load(), self.contract.accepts(record: record),
                  (try? budget.consumeHelperFault(record: record, helper: helper, owner: owner)) == true else { return }
            var input = pollfd(fd: self.channel.descriptor, events: Int16(POLLIN), revents: 0)
            guard getppid() == owner.pid,
                  (try? ApplicationAutomationTarget.read(pid: owner.pid)) == owner,
                  (try? self.store.load()) == record, poll(&input, 1, 0) == 0,
                  self.powerGate.beginExitAfterRecovery() else { return }
            _exit(InternalDisableBatchBudget.helperFaultExitStatus)
        }
        source.setEventHandler(handler: handle)
        source.setRegistrationHandler(handler: handle)
        helperFaultSource = source
        source.resume()
    }

    fileprivate func displayChanged() {
        queue.async { [weak self] in
            guard let self, self.parentExited, self.attemptCount > 0 else { return }
            self.scheduleRecovery(after: 0)
        }
    }

    private func scheduleRecovery(after delay: Double) {
        guard !retryScheduled, contract.internalDisplayIdentity == nil || powerGate.isReady else { return }
        retryScheduled = true
        queue.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self else { return }
            self.retryScheduled = false
            self.attemptRecovery()
        }
    }

    private func attemptRecovery() {
        guard contract.internalDisplayIdentity == nil || powerGate.isReady else { return }
        var stage = "取得独占锁"
        do {
            try store.acquireExclusiveOwnership()
            stage = "读取责任记录"
            guard let record = try store.load() else { throw GuardError.missingRecord }
            stage = "检查归属与责任范围"
            // 不同会话不属于旧握手；保留新责任并释放锁，而非替它恢复。
            guard record.session == contract.session else {
                print("责任记录属于其他会话；旧辅助进程未执行恢复，保留记录并退出。")
                exit(EXIT_SUCCESS)
            }
            stage = "独立恢复与终验"
            var independentlyVerified = try recoverGuardRecord(
                store: store, contract: contract,
                snapshotReader: { try freshGuardSnapshot(responsibility: record.internalDisplay, numericIDHint: self.internalDisplayIDHint, diagnosticRole: .helper) },
                internalReader: { [self] identity in
                    guard let internalDisplayIDHint else { throw GuardError.identity }
                    return try freshInternalDisplay(identity: identity, numericIDHint: internalDisplayIDHint,
                                                    hardwareIdentity: record.internalDisplay?.hardwareIdentity, diagnosticRole: .helper)
                },
                enableInternal: { [self] record in
                    guard let enableTransaction else { throw GuardError.protectionLost }
                    try enableTransaction.enableInternalForRecovery(
                        record: record, loadRecord: { try self.store.load() },
                        trace: { traceInternalLifecycle($0, role: .helper, cgError: $1) },
                        nativeCall: { try self.powerGate.perform($0) },
                        internalReader: { [self] identity in
                            try powerGate.check()
                            guard let internalDisplayIDHint else { throw GuardError.identity }
                            return try freshInternalDisplay(identity: identity, numericIDHint: internalDisplayIDHint,
                                                            hardwareIdentity: record.internalDisplay?.hardwareIdentity, diagnosticRole: .helper)
                        }
                    )
                },
                originWriter: { restoring, origins in
                    guard let responsibility = restoring.internalDisplay,
                          responsibility.pending, !responsibility.applied else { throw GuardError.protectionLost }
                    try configureOrigins(origins, option: .forSession, nativeCall: { try self.powerGate.perform($0) })
                },
                layoutRejected: { traceInternalLifecycle(.layoutRestoreRejected, role: .helper, succeeded: false, recoveryLayout: $0) },
                topologyObserved: { traceInternalLifecycle(.recoveryTopologyObserved, role: .helper, recoveryTopology: $0) },
                trace: { traceInternalLifecycle($0, role: .helper) },
                checkAccess: {
                    if self.contract.internalDisplayIdentity != nil { try self.powerGate.check() }
                }
            )
            stage = "读取完成计时"
            let elapsed = try ContinuousClock.nanoseconds() - (notificationAt ?? 0)
            if contract.internalDisplayIdentity != nil {
                guard parentExited, try store.load() == independentlyVerified else { throw GuardError.protectionLost }
                try independentlyVerified.confirmIndependentGuardVerification()
                try store.save(independentlyVerified)
            }
            if contract.internalDisplayIdentity != nil, !powerGate.beginExitAfterRecovery() { return }
            print("辅助进程在主进程退出后独立读取并核验完成；通知至核验=\(elapsed / 1_000_000) ms。该值不代表实际故障至恢复时限。")
            exit(EXIT_SUCCESS)
        } catch {
            if error as? InternalPowerGateError == .suspended { return }
            attemptCount += 1
            traceInternalLifecycle(.restorationFailed, role: .helper, succeeded: false, error: error)
            if lastFailureStage != stage {
                print("辅助进程尚未核验恢复；失败阶段=\(stage)，保留责任，不提前退出。")
                lastFailureStage = stage
            }
            let elapsed = recoveryClock.elapsedNanoseconds()
            if contract.internalDisplayIdentity != nil {
                if let delay = internalRecoveryRetryDelay(attemptCount: attemptCount, elapsed: elapsed) {
                    scheduleRecovery(after: delay)
                } else {
                    print("恢复未能在计时窗口内核验；责任与保护继续保留，等待显示事件，不作为时限通过。")
                }
            } else {
                scheduleRecovery(after: min(30.0, 0.1 * pow(2.0, Double(min(attemptCount, 9)))))
            }
        }
    }
}

private func guardSessionDisplayCallback(
    _ display: CGDirectDisplayID, _ flags: CGDisplayChangeSummaryFlags,
    _ context: UnsafeMutableRawPointer?
) {
    guard let context else { return }
    Unmanaged<GuardSession>.fromOpaque(context).takeUnretainedValue().displayChangedForRecovery()
}

private func guardDisplayCallback(
    _ display: CGDirectDisplayID, _ flags: CGDisplayChangeSummaryFlags,
    _ context: UnsafeMutableRawPointer?
) {
    guard let context else { return }
    Unmanaged<DisplayGuard>.fromOpaque(context).takeUnretainedValue().displayChanged()
}
