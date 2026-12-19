import Darwin
import Foundation
import ExtilumeCore
import XCTest
@testable import ExtilumeNative

private final class InternalApplicationTestRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var recordedStatuses: [PrimarySessionStatus] = []
    private var recordedArguments: [String]?
    private var recordedCommand: InternalApplicationCommand?
    private var recordedCompletion: Bool?
    private var partialFrameSent = false

    func append(_ status: PrimarySessionStatus) {
        lock.lock()
        recordedStatuses.append(status)
        lock.unlock()
    }

    func setArguments(_ value: [String]) {
        lock.lock()
        recordedArguments = value
        lock.unlock()
    }

    func setCommand(_ value: InternalApplicationCommand) {
        lock.lock()
        recordedCommand = value
        lock.unlock()
    }

    func setCompletion(_ value: Bool) {
        lock.lock()
        recordedCompletion = value
        lock.unlock()
    }

    func markPartialFrameSent() {
        lock.lock()
        partialFrameSent = true
        lock.unlock()
    }

    var statuses: [PrimarySessionStatus] {
        lock.lock()
        defer { lock.unlock() }
        return recordedStatuses
    }

    var arguments: [String]? {
        lock.lock()
        defer { lock.unlock() }
        return recordedArguments
    }

    var command: InternalApplicationCommand? {
        lock.lock()
        defer { lock.unlock() }
        return recordedCommand
    }

    var completion: Bool? {
        lock.lock()
        defer { lock.unlock() }
        return recordedCompletion
    }

    var didSendPartialFrame: Bool {
        lock.lock()
        defer { lock.unlock() }
        return partialFrameSent
    }
}

@MainActor
final class InternalApplicationControllerTests: XCTestCase {
    func testClearedHelperFaultRejectsRecordReappearingWithoutLaunchingWorker() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: directory) }
        let controller = try InternalApplicationController(directory: directory, processFactory: { _, _ in
            fatalError("Checking cleared recovery must not launch a worker")
        })
        try controller.verifyClearedHelperFault()
        let original = Data("record reappeared".utf8)
        let path = directory.appendingPathComponent("recovery-record.json")
        XCTAssertTrue(FileManager.default.createFile(atPath: path.path, contents: original,
                                                     attributes: [.posixPermissions: 0o600]))
        XCTAssertThrowsError(try controller.verifyClearedHelperFault())
        XCTAssertEqual(try Data(contentsOf: path), original)
    }

    func testInternalPrimaryCIsPreservedWhileTargetUsesExternalPrimary() throws {
        let internalID = UUID(uuidString: "00000000-0000-4000-8000-000000000001")!
        let externalID = UUID(uuidString: "00000000-0000-4000-8000-000000000002")!
        let confirmedC = try DisplayLayout(main: internalID, origins: [
            internalID: DisplayOrigin(x: 0, y: 0),
            externalID: DisplayOrigin(x: 1728, y: 120)
        ])
        let originalC = confirmedC

        let target = try internalApplicationTargetLayout(for: confirmedC, externalIdentity: externalID)

        XCTAssertEqual(target.main, externalID)
        XCTAssertEqual(target.origins[externalID], DisplayOrigin(x: 0, y: 0))
        XCTAssertEqual(target.origins[internalID], DisplayOrigin(x: -1728, y: -120))
        XCTAssertEqual(confirmedC, originalC)
        XCTAssertEqual(try layoutByMakingMain(target, target: internalID), confirmedC)
    }

    func testInternalApplicationExpectationKeepsTheFullConfirmedLayout() throws {
        let internalID = UUID(uuidString: "00000000-0000-4000-8000-000000000011")!
        let externalID = UUID(uuidString: "00000000-0000-4000-8000-000000000012")!
        let hardware = InternalDisplayHardwareIdentity(
            bootSession: UUID(uuidString: "00000000-0000-4000-8000-000000000013")!,
            registryEntryID: 99
        )
        let confirmedC = try DisplayLayout(main: internalID, origins: [
            internalID: DisplayOrigin(x: 0, y: 0),
            externalID: DisplayOrigin(x: 1920, y: 0)
        ])
        let target = try internalApplicationTargetLayout(for: confirmedC, externalIdentity: externalID)
        let record = try RecoveryRecord(
            baseline: confirmedC,
            target: target,
            internalDisplay: InternalDisplayResponsibility(
                identity: internalID,
                baseline: true,
                applied: false,
                hardwareIdentity: hardware,
                numericIDHint: 80
            )
        )

        let expectation = try InternalApplicationExpectation(record: record)
        let decoded = try JSONDecoder().decode(
            InternalApplicationExpectation.self,
            from: JSONEncoder().encode(expectation)
        )

        XCTAssertEqual(decoded.baseline, confirmedC)
        XCTAssertEqual(decoded.internalIdentity, internalID)
        XCTAssertEqual(decoded.numericIDHint, 80)
        XCTAssertEqual(decoded.hardware, hardware)
    }

    func testSessionStatusesRoundTripThroughGuardChannelCodableShape() throws {
        let statuses: [PrimarySessionStatus] = [
            .wakeRecovery, .applying, .applied, .manualConfiguration, .manualConfigurationForQuit,
            .applicationFailedRestored, .recoveryIncomplete, .unconfirmed,
            .confirmationFailed, .restoringAndQuitting, .quitFailed, .quitWaitingForDisplays,
            .unsupported("双屏布局不受支持")
        ]

        for status in statuses {
            XCTAssertEqual(
                try JSONDecoder().decode(PrimarySessionStatus.self, from: JSONEncoder().encode(status)),
                status
            )
        }
    }

    func testNativeCallbacksCarryRecoveryAndLateFaultThroughApplicationProtocol() throws {
        let directory = try makeControllerDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let recorder = InternalApplicationTestRecorder()
        let allowFault = DispatchSemaphore(value: 0)
        let retryReported = DispatchSemaphore(value: 0)
        let stopSent = DispatchSemaphore(value: 0)
        defer { allowFault.signal(); retryReported.signal() }
        let internalID = UUID(uuidString: "00000000-0000-4000-8000-000000000031")!
        let externalID = UUID(uuidString: "00000000-0000-4000-8000-000000000032")!
        let c = try DisplayLayout(main: internalID, origins: [
            internalID: DisplayOrigin(x: 0, y: 0), externalID: DisplayOrigin(x: 1728, y: 0)
        ])
        let a = try internalApplicationTargetLayout(for: c, externalIdentity: externalID)
        let b = try DisplayLayout(main: externalID, origins: [externalID: DisplayOrigin(x: 0, y: 0)])
        let initial = try RecoveryRecord(baseline: c, target: a,
            internalDisplay: InternalDisplayResponsibility(identity: internalID, baseline: true, applied: false,
                hardwareIdentity: InternalDisplayHardwareIdentity(bootSession: UUID(), registryEntryID: 99),
                numericIDHint: 80))
        let factory: InternalApplicationProcessFactory = { _, workerChannel in
            DispatchQueue.global().async {
                do {
                    let state = InternalApplicationWorkerState(channel: workerChannel, onFinish: {})
                    let callbacks = state.callbacks(parentPID: getppid())
                    let request = try workerChannel.receive(InternalApplicationHandshakeRequest.self)
                    state.send(.ready(InternalApplicationHandshakeReply(challenge: request.challenge,
                        workerPID: getpid(), workerUID: UInt32(getuid()))))
                    XCTAssertEqual(try workerChannel.receive(InternalApplicationCommand.self), .start(recoveryOnly: false))
                    let store = try RecoveryStore(directory: directory)
                    try store.acquireExclusiveOwnership()
                    var record = initial
                    try record.markApplying()
                    try record.confirmApplied(b, internalEnabled: false)
                    try store.save(record)
                    callbacks.expectation(try InternalApplicationExpectation(record: record))
                    callbacks.helperStarted(getpid())
                    XCTAssertTrue(state.hasStartedHelper)
                    callbacks.status(.applied)
                    callbacks.wakeReadinessWaiting?()
                    XCTAssertEqual(try workerChannel.receive(InternalApplicationCommand.self), .restore)
                    record.beginRestoration()
                    try record.confirmRestored(actual: c, internalEnabled: true)
                    try record.resumeInternalObservation(current: c, internalEnabled: true)
                    try store.save(record)
                    callbacks.status(.manualConfiguration)
                    XCTAssertEqual(try workerChannel.receive(InternalApplicationCommand.self), .confirmUser)
                    callbacks.status(.manualConfiguration)
                    XCTAssertEqual(try workerChannel.receive(InternalApplicationCommand.self), .reapply)
                    callbacks.status(.applying)
                    try record.prepareReapplication(current: c, target: a)
                    try record.markApplying()
                    try record.confirmApplied(b, internalEnabled: false)
                    try store.save(record)
                    callbacks.expectation(try InternalApplicationExpectation(record: record))
                    callbacks.status(.applied)
                    XCTAssertEqual(allowFault.wait(timeout: .now() + 3), .success)
                    callbacks.faulted()
                    callbacks.wakeReadinessWaiting?()
                    callbacks.status(.applying)
                    callbacks.status(.applied)
                    recorder.setCommand(try workerChannel.receive(InternalApplicationCommand.self))
                    callbacks.status(.quitFailed)
                    XCTAssertEqual(try workerChannel.receive(InternalApplicationCommand.self), .stop)
                    callbacks.status(.restoringAndQuitting)
                    callbacks.status(.quitFailed)
                    _ = retryReported.wait(timeout: .now() + 5)
                    XCTAssertTrue(callbacks.stopped(false))
                    stopSent.signal()
                } catch { XCTFail("protocol fixture failed: \(error)") }
            }
            return getpid()
        }
        var controller: InternalApplicationController? = try InternalApplicationController(
            directory: directory, processFactory: factory)
        controller?.startApplication(registerEvents: false) { recorder.append($0) }
        XCTAssertTrue(pumpMainRunLoop { recorder.statuses.contains(.wakeRecovery) })
        XCTAssertFalse(recorder.statuses.contains(.waiting))
        XCTAssertFalse(recorder.statuses.contains(.recoveryIncomplete))
        controller?.recoverApplication()
        XCTAssertTrue(pumpMainRunLoop { recorder.statuses.contains(.manualConfiguration) })
        controller?.confirmCurrentConfiguration()
        XCTAssertTrue(pumpMainRunLoop { recorder.statuses.filter { $0 == .manualConfiguration }.count == 2 })
        controller?.retryApplication()
        XCTAssertTrue(pumpMainRunLoop { recorder.statuses.filter { $0 == .applied }.count == 2 })
        XCTAssertEqual(Array(recorder.statuses.suffix(2)), [.applying, .applied])
        allowFault.signal()
        XCTAssertTrue(pumpMainRunLoop {
            recorder.command == .stop && recorder.statuses.filter { $0 == .recoveryIncomplete }.count == 4
        })
        // A failed stop leaves the original owner alive. Retrying must not request a configuration pause.
        controller?.recoverApplication()
        XCTAssertTrue(pumpMainRunLoop { recorder.statuses.filter { $0 == .recoveryIncomplete }.count == 5 })
        let faultIndex = try XCTUnwrap(recorder.statuses.firstIndex(of: .recoveryIncomplete))
        XCTAssertTrue(recorder.statuses[faultIndex...].allSatisfy { $0 == .recoveryIncomplete })
        let pending = try XCTUnwrap(RecoveryStore(directory: directory).load())
        XCTAssertEqual(pending.baseline, c)
        XCTAssertEqual(pending.session, initial.session)
        XCTAssertEqual(pending.generation, initial.generation + 1)
        XCTAssertTrue(pending.requiresRecovery)
        XCTAssertFalse(pending.canClear)
        retryReported.signal()
        XCTAssertEqual(stopSent.wait(timeout: .now() + 2), .success)
        controller = nil
    }

    func testFinalProofRejectsDifferentSessionGenerationOrUnrestoredRecord() throws {
        let builtIn = UUID(uuidString: "00000000-0000-4000-8000-000000000021")!
        let external = UUID(uuidString: "00000000-0000-4000-8000-000000000022")!
        let hardware = InternalDisplayHardwareIdentity(bootSession: UUID(), registryEntryID: 99)
        let baseline = try DisplayLayout(main: builtIn, origins: [builtIn: DisplayOrigin(x: 0, y: 0),
                                                                external: DisplayOrigin(x: 100, y: 0)])
        let record = try RecoveryRecord(baseline: baseline, target: baseline,
            internalDisplay: InternalDisplayResponsibility(identity: builtIn, baseline: true, applied: false,
                                                          hardwareIdentity: hardware, numericIDHint: 80))
        let expectation = try InternalApplicationExpectation(record: record)
        XCTAssertFalse(expectation.matchesRestoredRecord(record))
        var restored = record
        restored.beginRestoration()
        try restored.confirmRestored(actual: baseline, internalEnabled: true)
        XCTAssertTrue(expectation.matchesRestoredRecord(restored))
        for (key, value) in [("session", UUID().uuidString as Any), ("generation", 2 as Any)] {
            var object = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(restored)) as? [String: Any])
            object[key] = value
            let other = try JSONDecoder().decode(RecoveryRecord.self, from: JSONSerialization.data(withJSONObject: object))
            XCTAssertFalse(expectation.matchesRestoredRecord(other))
        }
    }

    func testPreflightClassificationRequiresNoPriorRecordAndNoHelper() {
        let waitingCases: [Error] = [
            InternalApplicationPreflightError.noExternalDisplay,
            InternalApplicationPreflightError.lidClosed
        ]
        for error in waitingCases {
            XCTAssertEqual(internalApplicationPreflightStatus(
                error: error,
                initialRecordExisted: false,
                recordIsAbsent: true,
                helperStarted: false
            ), .waiting)
        }

        let unsupportedCases: [Error] = [
            InternalApplicationPreflightError.unsupportedTopology,
            DisplayEnableTransactionError.symbolUnavailable
        ]
        for error in unsupportedCases {
            guard let status = internalApplicationPreflightStatus(
                error: error,
                initialRecordExisted: false,
                recordIsAbsent: true,
                helperStarted: false
            ), case .unsupported(_) = status else {
                return XCTFail("expected an unsupported status")
            }
        }

        XCTAssertNil(internalApplicationPreflightStatus(
            error: InternalApplicationPreflightError.noExternalDisplay,
            initialRecordExisted: true,
            recordIsAbsent: true,
            helperStarted: false
        ))
        XCTAssertNil(internalApplicationPreflightStatus(
            error: InternalApplicationPreflightError.noExternalDisplay,
            initialRecordExisted: false,
            recordIsAbsent: false,
            helperStarted: false
        ))
        XCTAssertNil(internalApplicationPreflightStatus(
            error: InternalApplicationPreflightError.noExternalDisplay,
            initialRecordExisted: false,
            recordIsAbsent: true,
            helperStarted: true
        ))
        XCTAssertNil(internalApplicationPreflightStatus(
            error: GuardError.identity,
            initialRecordExisted: false,
            recordIsAbsent: true,
            helperStarted: false
        ))
    }

    func testPreflightStatusRequiresParentExitDrainAndNilResponsibility() {
        let waiting = PrimarySessionStatus.waiting
        XCTAssertEqual(internalApplicationVerifiedPreflightStatus(
            waiting,
            initialRecordExisted: false,
            recordIsAbsent: true,
            expectationIsAbsent: true,
            helperStarted: false,
            workerExited: true,
            channelDrained: true
        ), waiting)
        XCTAssertNil(internalApplicationVerifiedPreflightStatus(
            waiting,
            initialRecordExisted: true,
            recordIsAbsent: true,
            expectationIsAbsent: true,
            helperStarted: false,
            workerExited: true,
            channelDrained: true
        ))
        XCTAssertNil(internalApplicationVerifiedPreflightStatus(
            waiting,
            initialRecordExisted: false,
            recordIsAbsent: false,
            expectationIsAbsent: true,
            helperStarted: false,
            workerExited: true,
            channelDrained: true
        ))
        XCTAssertNil(internalApplicationVerifiedPreflightStatus(
            waiting,
            initialRecordExisted: false,
            recordIsAbsent: true,
            expectationIsAbsent: true,
            helperStarted: true,
            workerExited: true,
            channelDrained: true
        ))
        XCTAssertNil(internalApplicationVerifiedPreflightStatus(
            waiting,
            initialRecordExisted: false,
            recordIsAbsent: true,
            expectationIsAbsent: true,
            helperStarted: false,
            workerExited: false,
            channelDrained: true
        ))
        XCTAssertNil(internalApplicationVerifiedPreflightStatus(
            waiting,
            initialRecordExisted: false,
            recordIsAbsent: true,
            expectationIsAbsent: true,
            helperStarted: false,
            workerExited: true,
            channelDrained: false
        ))
    }

    func testQuitDuringWorkerHandshakeLaunchesRecoveryOnly() throws {
        let directory = try makeControllerDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let recorder = InternalApplicationTestRecorder()
        let allowHandshake = DispatchSemaphore(value: 0)
        let factory: InternalApplicationProcessFactory = { arguments, workerChannel in
            recorder.setArguments(arguments)
            DispatchQueue.global().async {
                do {
                    let request = try workerChannel.receive(InternalApplicationHandshakeRequest.self)
                    allowHandshake.wait()
                    try workerChannel.send(InternalApplicationEvent.ready(InternalApplicationHandshakeReply(
                        challenge: request.challenge,
                        workerPID: getpid(),
                        workerUID: UInt32(getuid())
                    )))
                    let command = try workerChannel.receive(InternalApplicationCommand.self)
                    recorder.setCommand(command)
                    try workerChannel.send(InternalApplicationEvent.failed)
                } catch {}
            }
            return getpid()
        }
        var controller: InternalApplicationController? = try InternalApplicationController(
            directory: directory,
            processFactory: factory
        )

        controller?.startApplication(registerEvents: false) { recorder.append($0) }
        controller?.quitApplication { recorder.setCompletion($0) }
        allowHandshake.signal()

        XCTAssertTrue(pumpMainRunLoop { recorder.command != nil && recorder.completion != nil })
        XCTAssertEqual(recorder.command, .start(recoveryOnly: true))
        XCTAssertEqual(recorder.completion, false)
        controller = nil
    }

    func testInjectedFactoryHandshakeFailureClosesChannelAndReportsRecoveryIncomplete() throws {
        let directory = try makeControllerDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let recorder = InternalApplicationTestRecorder()
        let factory: InternalApplicationProcessFactory = { arguments, workerChannel in
            recorder.setArguments(arguments)
            DispatchQueue.global().async {
                _ = try? workerChannel.receive(InternalApplicationHandshakeRequest.self)
            }
            return getpid()
        }
        var controller: InternalApplicationController? = try InternalApplicationController(
            directory: directory,
            processFactory: factory
        )

        let timing = SwitchTimingRecorder()
        timing.record { controller?.startApplication(registerEvents: false) { recorder.append($0) } }

        XCTAssertTrue(pumpMainRunLoop { recorder.statuses.contains(.recoveryIncomplete) })
        XCTAssertEqual(recorder.arguments?.first, "--internal-app-session")
        XCTAssertEqual(recorder.arguments?.count, 3)
        XCTAssertEqual(timing.stages, ["worker_queue", "worker_queue_started", "worker_spawn_started",
                                      "worker_spawned", "worker_handshake_started", "worker_handshake_failed"])
        XCTAssertEqual(timing.markers.last?.peer, getpid())
        XCTAssertNotNil(timing.markers.last?.failure)
        XCTAssertEqual(timing.markers.first?.request, timing.markers.last?.request)
        controller = nil
    }

    func testInjectedFactoryPartialIPCClosesChannelWithoutBlockingMainRunLoop() throws {
        let directory = try makeControllerDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let recorder = InternalApplicationTestRecorder()
        let allowPeerClose = DispatchSemaphore(value: 0)
        let factory: InternalApplicationProcessFactory = { _, workerChannel in
            DispatchQueue.global().async {
                do {
                    let request = try workerChannel.receive(InternalApplicationHandshakeRequest.self)
                    try workerChannel.send(InternalApplicationEvent.ready(InternalApplicationHandshakeReply(
                        challenge: request.challenge,
                        workerPID: getpid(),
                        workerUID: UInt32(getuid())
                    )))
                    let command = try workerChannel.receive(InternalApplicationCommand.self)
                    recorder.setCommand(command)
                    var length = UInt32(40).bigEndian
                    let header = withUnsafeBytes(of: &length) { Data($0) }
                    var partial = header
                    partial.append(0x7b)
                    _ = partial.withUnsafeBytes { bytes in
                        Darwin.send(workerChannel.descriptor, bytes.baseAddress!, bytes.count, 0)
                    }
                    recorder.markPartialFrameSent()
                    allowPeerClose.wait()
                } catch {}
            }
            return getpid()
        }
        var controller: InternalApplicationController? = try InternalApplicationController(
            directory: directory,
            processFactory: factory
        )

        controller?.startApplication(registerEvents: false) { recorder.append($0) }

        XCTAssertTrue(pumpMainRunLoop { recorder.didSendPartialFrame })
        let heartbeat = DispatchSemaphore(value: 0)
        let startedAt = Date()
        RunLoop.main.perform(inModes: [.modalPanel]) {
            heartbeat.signal()
            allowPeerClose.signal()
        }
        _ = RunLoop.main.run(mode: .modalPanel, before: Date().addingTimeInterval(0.25))
        XCTAssertEqual(heartbeat.wait(timeout: .now()), .success)
        XCTAssertLessThan(Date().timeIntervalSince(startedAt), 1)
        XCTAssertTrue(pumpMainRunLoop(mode: .modalPanel) { recorder.statuses.contains(.recoveryIncomplete) })
        XCTAssertEqual(recorder.command, .start(recoveryOnly: false))
        controller = nil
    }

    private func sessionExpectation() throws -> InternalApplicationExpectation {
        let internalID = UUID()
        let externalID = UUID()
        let baseline = try DisplayLayout(main: internalID, origins: [
            internalID: DisplayOrigin(x: 0, y: 0), externalID: DisplayOrigin(x: 100, y: 0)
        ])
        let record = try RecoveryRecord(baseline: baseline, target: baseline,
            internalDisplay: InternalDisplayResponsibility(identity: internalID, baseline: true, applied: false,
                hardwareIdentity: InternalDisplayHardwareIdentity(bootSession: UUID(), registryEntryID: 1),
                numericIDHint: 1))
        return try InternalApplicationExpectation(record: record)
    }

    func testEitherProcessExitingRevokesSuccessBeforeIPCDrains() throws {
        let expectation = try sessionExpectation()
        for ownerExits in [true, false] {
            let directory = try makeControllerDirectory()
            defer { try? FileManager.default.removeItem(at: directory) }
            // The child exits on stdin EOF. Keep the independent event channel open past that exit.
            let input = Pipe()
            var actions: posix_spawn_file_actions_t?
            guard posix_spawn_file_actions_init(&actions) == 0 else { throw GuardError.spawn }
            defer { posix_spawn_file_actions_destroy(&actions) }
            guard posix_spawn_file_actions_adddup2(&actions, input.fileHandleForReading.fileDescriptor, STDIN_FILENO) == 0,
                  posix_spawn_file_actions_addclose(&actions, input.fileHandleForWriting.fileDescriptor) == 0
            else { throw GuardError.spawn }
            var args = [strdup("/bin/cat"), nil]
            defer { free(args[0]) }
            var child: pid_t = 0
            guard posix_spawn(&child, "/bin/cat", &actions, nil, &args, environ) == 0 else { throw GuardError.spawn }
            let owner = ownerExits ? child : getpid()
            let helper = ownerExits ? getpid() : child
            let late = DispatchSemaphore(value: 0)
            let release = DispatchSemaphore(value: 0)
            defer { late.signal(); release.signal() }
            let recorder = InternalApplicationTestRecorder()
            let controller = try InternalApplicationController(directory: directory, processFactory: { _, channel in
                DispatchQueue.global().async {
                    do {
                        let request = try channel.receive(InternalApplicationHandshakeRequest.self)
                        try channel.send(InternalApplicationEvent.ready(InternalApplicationHandshakeReply(
                            challenge: request.challenge, workerPID: owner, workerUID: UInt32(getuid()))))
                        XCTAssertEqual(try channel.receive(InternalApplicationCommand.self), .start(recoveryOnly: false))
                        try channel.send(InternalApplicationEvent.expectation(expectation))
                        try channel.send(InternalApplicationEvent.helperStarted(helper))
                        try channel.send(InternalApplicationEvent.status(.applied))
                        guard late.wait(timeout: .now() + 12) == .success else { return }
                        try channel.send(InternalApplicationEvent.wakeReadinessWaiting)
                        try channel.send(InternalApplicationEvent.status(.confirmationFailed))
                        try channel.send(InternalApplicationEvent.status(.manualConfiguration))
                        try channel.send(InternalApplicationEvent.status(.applied))
                        _ = release.wait(timeout: .now() + 6)
                    } catch { XCTFail("exit fixture failed: \(error)") }
                }
                return owner
            })
            controller.startApplication(registerEvents: false) { recorder.append($0) }
            defer { withExtendedLifetime(controller) {} }
            XCTAssertTrue(pumpMainRunLoop { recorder.statuses.contains(.applied) })
            try input.fileHandleForWriting.close()
            if !ownerExits { XCTAssertEqual(waitpid(child, nil, 0), child) }
            XCTAssertTrue(pumpMainRunLoop { recorder.statuses.last == .recoveryIncomplete })
            if ownerExits {
                let count = recorder.statuses.count
                controller.recoverApplication()
                XCTAssertEqual(recorder.statuses.count, count + 1)
                XCTAssertEqual(recorder.statuses.last, .recoveryIncomplete)
            }
            late.signal()
            XCTAssertTrue(pumpMainRunLoop { recorder.statuses.filter { $0 == .recoveryIncomplete }.count >= (ownerExits ? 5 : 4) })
            XCTAssertEqual(recorder.statuses.filter { $0 == .applied }.count, 1)
            XCTAssertFalse(recorder.statuses.contains(.confirmationFailed))
            XCTAssertFalse(recorder.statuses.contains(.manualConfiguration))
            XCTAssertFalse(recorder.statuses.contains(.wakeRecovery))
        }
    }

    func testWaitingEventsRequireBoundSessionAndDoNotOverrideQuit() throws {
        let expectation = try sessionExpectation()
        for scenario in ["unbound", "legacy", "raw-status", "quitting"] {
            let directory = try makeControllerDirectory()
            let recorder = InternalApplicationTestRecorder()
            let release = DispatchSemaphore(value: 0)
            let factory: InternalApplicationProcessFactory = { _, channel in
                DispatchQueue.global().async {
                    do {
                        let request = try channel.receive(InternalApplicationHandshakeRequest.self)
                        try channel.send(InternalApplicationEvent.ready(InternalApplicationHandshakeReply(
                            challenge: request.challenge, workerPID: getpid(), workerUID: UInt32(getuid())
                        )))
                        XCTAssertEqual(try channel.receive(InternalApplicationCommand.self), .start(recoveryOnly: false))
                        if scenario != "unbound" {
                            try channel.send(InternalApplicationEvent.expectation(expectation))
                            try channel.send(InternalApplicationEvent.helperStarted(getpid()))
                            try channel.send(InternalApplicationEvent.status(.applied))
                        }
                        if scenario == "quitting" {
                            XCTAssertEqual(try channel.receive(InternalApplicationCommand.self), .stop)
                        }
                        let event: InternalApplicationEvent = switch scenario {
                        case "legacy": .status(.waiting)
                        case "raw-status": .status(.wakeRecovery)
                        default: .wakeReadinessWaiting
                        }
                        try channel.send(event)
                        if scenario == "quitting" {
                            try channel.send(InternalApplicationEvent.status(.restoringAndQuitting))
                        }
                        _ = release.wait(timeout: .now() + 4)
                    } catch { XCTFail("protocol fixture failed: \(error)") }
                }
                return getpid()
            }
            var controller: InternalApplicationController? = try InternalApplicationController(
                directory: directory, processFactory: factory
            )
            controller?.startApplication(registerEvents: false) { recorder.append($0) }
            if scenario == "quitting" {
                XCTAssertTrue(pumpMainRunLoop { recorder.statuses.contains(.applied) })
                controller?.quitApplication { recorder.setCompletion($0) }
                XCTAssertTrue(pumpMainRunLoop { recorder.statuses.filter { $0 == .restoringAndQuitting }.count == 2 })
                XCTAssertFalse(recorder.statuses.contains(.waiting))
                XCTAssertFalse(recorder.statuses.contains(.quitFailed))
                XCTAssertNil(recorder.completion)
            } else {
                XCTAssertTrue(pumpMainRunLoop { recorder.statuses.contains(.recoveryIncomplete) })
                XCTAssertFalse(recorder.statuses.contains(.waiting))
            }
            XCTAssertFalse(recorder.statuses.contains(.wakeRecovery))
            controller = nil
            release.signal()
            try FileManager.default.removeItem(at: directory)
        }
    }

    private func makeControllerDirectory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("internal-controller-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(
            at: directory,
            withIntermediateDirectories: false,
            attributes: [.posixPermissions: 0o700]
        )
        return directory
    }

    private func pumpMainRunLoop(until condition: () -> Bool) -> Bool {
        pumpMainRunLoop(mode: .default, until: condition)
    }

    private func pumpMainRunLoop(mode: RunLoop.Mode, until condition: () -> Bool) -> Bool {
        let deadline = Date().addingTimeInterval(4)
        while Date() < deadline {
            if condition() { return true }
            _ = RunLoop.main.run(mode: mode, before: Date().addingTimeInterval(0.01))
        }
        return condition()
    }
}
