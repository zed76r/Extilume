import Darwin
import ExtilumeCore
import Foundation
import XCTest
@testable import ExtilumeNative

final class InternalDisableBatchBudgetTests: XCTestCase {
    private var root: URL!
    private var boot: UUID!
    private var time: UInt64 = 100

    override func setUpWithError() throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        boot = UUID()
        try LayoutCloseoutDirectory(root.path).write("policy.json", value:
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 180_000_000_100))
        try LayoutCloseoutDirectory(root.path).write("initial-authorized.json", value: UInt64(100))
        try LayoutCloseoutDirectory(root.path).write("wake-authorized.json", value: UInt64(150))
    }
    override func tearDownWithError() throws { try FileManager.default.removeItem(at: root) }
    private func budget() throws -> InternalDisableBatchBudget {
        try InternalDisableBatchBudget(path: root.path, now: { self.time }, boot: { self.boot })
    }
    private func exists(_ name: String) -> Bool {
        FileManager.default.fileExists(atPath: root.appendingPathComponent(name).path)
    }
    private func enableNormalWakeReadiness() throws {
        let policy = InternalDisableBatchBudget.Policy(
            bootSession: boot, started: 100, deadline: 180_000_000_100, normalWakeReadiness: true
        )
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
    }

    func testPhysicalUnplugQuitKeepsTheOriginalDeadlineAfterDurableConsumption() throws {
        let directory = try LayoutCloseoutDirectory(root.path)
        let policy = InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 120,
                                                       exitOnly: true, physicalUnplug: true)
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        try directory.write("app-process.json", value: app)
        try directory.write("initial-consumed.json", value: UInt64(100))
        try directory.write("stopped", data: Data())
        let mode = DisplayModeState(width: 1000, height: 800, pixelWidth: 2000, pixelHeight: 1600,
                                    refreshRate: 60, ioDisplayModeID: 1)
        let displays = [DisplayIdentity.builtIn, .physical].enumerated().map { index, identity in
            DisplayState(id: UInt32(index + 1), identity: identity, identityUUID: UUID(), isOnline: true,
                         isActive: true, isMain: index == 0, isMirrored: false, originX: CGFloat(1000 * index),
                         originY: 0, width: 1000, height: 800, rotation: 0, mode: mode)
        }
        let request = InternalDisableBatchBudget.PhysicalUnplugQuit(app: app, requestedAtNanoseconds: 110,
            deadlineNanoseconds: 120, recordSHA256: String(repeating: "a", count: 64),
            reconnectedSnapshot: Snapshot(displays: displays))
        try directory.write("f5-quit-request.json", value: request)
        let gate = try InternalDisableBatchBudget(path: root.path, now: {
            self.exists("f5-quit-consumed.json") ? 120 : 110
        }, boot: { self.boot })
        XCTAssertThrowsError(try gate.consumePhysicalUnplugQuit())
        XCTAssertTrue(exists("f5-quit-consumed.json"))
        XCTAssertThrowsError(try gate.consumePhysicalUnplugQuit())
    }

    private func initialOwnerFixture(completeObservation: Bool = false) throws -> (RecoveryRecord, [Int32: ApplicationAutomationTarget]) {
        let directory = try LayoutCloseoutDirectory(root.path)
        let policy = InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250,
                                                       exitOnly: true, initialOwnerLoss: completeObservation ? nil : true,
                                                       initialOwnerCompleteObservation: completeObservation ? true : nil)
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        try FileManager.default.removeItem(at: root.appendingPathComponent("wake-authorized.json"))
        let inner = UUID(), outer = UUID()
        let baseline = try DisplayLayout(main: inner, origins: [inner: DisplayOrigin(x: 0, y: 0),
                                                                outer: DisplayOrigin(x: 1728, y: 0)])
        let target = try internalApplicationTargetLayout(for: baseline, externalIdentity: outer)
        var record = try RecoveryRecord(baseline: baseline, target: target,
            internalDisplay: InternalDisplayResponsibility(identity: inner, baseline: true, applied: false,
                hardwareIdentity: InternalDisplayHardwareIdentity(bootSession: boot, registryEntryID: 1), numericIDHint: 1))
        try record.markApplying()
        var processes: [Int32: ApplicationAutomationTarget] = [:]
        let rolePIDs: [(String, Int32)] = [("app", 41), ("owner", 42), ("helper", 43)]
        for (role, pid) in rolePIDs {
            let process = ApplicationAutomationTarget(pid: pid, startSeconds: UInt64(pid), startMicroseconds: 0)
            processes[pid] = process
            try directory.write(role + "-process.json", value: process)
        }
        time = 200
        return (record, processes)
    }

    private func authorizeInitialOwnerFault(hash: String? = nil, prefix: String = "initial-owner-fault",
                                            confirmedAt: UInt64? = nil) throws {
        guard exists(prefix + "-ready.json"), !exists(prefix + "-authorized.json") else { return }
        let directory = try LayoutCloseoutDirectory(root.path)
        let bytes = try directory.read(prefix + "-ready.json")
        let request = InternalDisableBatchBudget.InitialOwnerFaultAuthorization(
            preparationSHA256: hash ?? layoutCloseoutSHA256(bytes), requestedAtNanoseconds: time,
            stableConfirmedAtNanoseconds: confirmedAt
        )
        try directory.write(prefix + "-authorized.json", value: request)
    }

    func testInitialOwnerCompleteObservationReleasesThenConsumesOnePermit() throws {
        let (record, processes) = try initialOwnerFixture(completeObservation: true)
        let gate = try budget()
        XCTAssertFalse(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                        readProcess: { try XCTUnwrap(processes[$0]) }) {
            try self.authorizeInitialOwnerFault(prefix: "initial-owner-complete")
        })
        let directory = try LayoutCloseoutDirectory(root.path)
        let ready = try directory.read("initial-owner-complete-ready.json")
        let preparation = try JSONDecoder().decode(InternalDisableBatchBudget.InitialOwnerFaultPreparation.self, from: ready)
        let release = try JSONDecoder().decode(InternalDisableBatchBudget.InitialOwnerFaultReceipt.self,
                                               from: directory.read("initial-owner-complete-released.json"))
        XCTAssertEqual(preparation.app, processes[41])
        XCTAssertEqual(preparation.owner, processes[42])
        XCTAssertEqual(preparation.helper, processes[43])
        XCTAssertEqual(preparation.applying, record)
        XCTAssertEqual(release.authorization.preparationSHA256, layoutCloseoutSHA256(ready))
        XCTAssertFalse(exists("stopped"))
        XCTAssertFalse(exists("initial-consumed.json"))
        try gate.consume(wakeAt: nil, configurationReadyAt: nil)
        XCTAssertTrue(exists("initial-consumed.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: nil, configurationReadyAt: nil))
    }

    func testInitialOwnerCompleteObservationCannotBypassHandshake() throws {
        _ = try initialOwnerFixture(completeObservation: true)
        let gate = try budget()
        XCTAssertThrowsError(try gate.consume(wakeAt: nil, configurationReadyAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerCompleteObservationTimesOutWithoutAuthorization() throws {
        let (record, processes) = try initialOwnerFixture(completeObservation: true)
        let gate = try budget()
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                               readProcess: { try XCTUnwrap(processes[$0]) }) {
            if self.exists("initial-owner-complete-ready.json") { self.time = 250 }
        })
        XCTAssertFalse(exists("initial-owner-complete-released.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerCompleteObservationCannotSpendExpiredRelease() throws {
        let (record, processes) = try initialOwnerFixture(completeObservation: true)
        let gate = try budget()
        XCTAssertFalse(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                        readProcess: { try XCTUnwrap(processes[$0]) }) {
            try self.authorizeInitialOwnerFault(prefix: "initial-owner-complete")
        })
        time = 250
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerCompleteObservationRejectsReusedOwnerAtRelease() throws {
        let (record, processes) = try initialOwnerFixture(completeObservation: true)
        let gate = try budget()
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                               readProcess: { pid in
            let process = try XCTUnwrap(processes[pid])
            if pid == 42, self.exists("initial-owner-complete-authorized.json") {
                return ApplicationAutomationTarget(pid: pid, startSeconds: process.startSeconds + 1,
                                                   startMicroseconds: process.startMicroseconds)
            }
            return process
        }) {
            try self.authorizeInitialOwnerFault(prefix: "initial-owner-complete")
        })
        XCTAssertFalse(exists("initial-owner-complete-released.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerCompleteObservationRejectsWrongAuthorization() throws {
        let (record, processes) = try initialOwnerFixture(completeObservation: true)
        let gate = try budget()
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                               readProcess: { try XCTUnwrap(processes[$0]) }) {
            try self.authorizeInitialOwnerFault(hash: String(repeating: "a", count: 64), prefix: "initial-owner-complete")
        })
        XCTAssertFalse(exists("initial-owner-complete-released.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: nil, configurationReadyAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerCompleteObservationRejectsLostProtection() throws {
        let (record, processes) = try initialOwnerFixture(completeObservation: true)
        let gate = try budget()
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                               readProcess: { try XCTUnwrap(processes[$0]) }) {
            if self.exists("initial-owner-complete-ready.json") { throw RecoveryError.unfinishedTransaction }
        })
        XCTAssertFalse(exists("initial-owner-complete-released.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: nil, configurationReadyAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerCompleteObservationRejectsStoppedMarker() throws {
        let (record, processes) = try initialOwnerFixture(completeObservation: true)
        let gate = try budget()
        try LayoutCloseoutDirectory(root.path).write("stopped", data: Data())
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                               readProcess: { try XCTUnwrap(processes[$0]) }) {})
        XCTAssertThrowsError(try gate.consume(wakeAt: nil, configurationReadyAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerCompleteObservationPolicyRequiresExclusiveExitOnlyScope() throws {
        let invalid = [
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250,
                                             initialOwnerCompleteObservation: true),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250,
                                             exitOnly: true, initialOwnerLoss: true, initialOwnerCompleteObservation: true),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250,
                                             exitOnly: true, stableHelperLoss: true, initialOwnerCompleteObservation: true),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250,
                                             exitOnly: true, physicalUnplug: true, initialOwnerCompleteObservation: true)
        ]
        for policy in invalid {
            try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
            XCTAssertThrowsError(try budget())
        }
    }

    private func initialOwnerCompleteExitFixture() throws -> (InternalDisableBatchBudget, InternalDisableBatchBudget.InitialOwnerCompleteTermination) {
        let (record, original) = try initialOwnerFixture(completeObservation: true)
        var processes = original
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        processes[app.pid] = app
        try JSONEncoder().encode(app).write(to: root.appendingPathComponent("app-process.json"))
        let gate = try budget()
        XCTAssertFalse(try gate.consumeInitialOwnerFault(record, appPID: app.pid, ownerPID: 42, helperPID: 43,
                                                        readProcess: { try XCTUnwrap(processes[$0]) }) {
            try self.authorizeInitialOwnerFault(prefix: "initial-owner-complete")
        })
        try gate.consume(wakeAt: nil)
        let directory = try LayoutCloseoutDirectory(root.path)
        let stopEvidence = Data("synthetic-stop".utf8)
        try directory.write("f4-stop-evidence.json", data: stopEvidence)
        let request = InternalDisableBatchBudget.InitialOwnerCompleteTermination(
            owner: try XCTUnwrap(processes[42]),
            preparationSHA256: layoutCloseoutSHA256(try directory.read("initial-owner-complete-ready.json")),
            stopSHA256: layoutCloseoutSHA256(stopEvidence), requestedAtNanoseconds: 210, deadlineNanoseconds: 240)
        try directory.write("stopped", data: Data())
        try directory.write("f4-owner-termination.json", value: request)
        time = 212
        return (gate, request)
    }

    func testInitialOwnerCompleteExitReceiptAndBoundQuit() throws {
        let (gate, request) = try initialOwnerCompleteExitFixture()
        XCTAssertEqual(gate.verifiedQuitAction, quitRestoredInitialOwnerAction)
        XCTAssertThrowsError(try gate.consumeInitialOwnerFaultQuit())
        XCTAssertTrue(try gate.recordInitialOwnerCompleteExit(ownerPID: request.owner.pid, status: SIGKILL, observedAt: 211))
        let directory = try LayoutCloseoutDirectory(root.path)
        let exit = try JSONDecoder().decode(InternalDisableBatchBudget.InitialOwnerCompleteExit.self,
                                            from: directory.read("f4-owner-exit.json"))
        XCTAssertEqual(exit.authorization, request)
        XCTAssertEqual(exit.exitObservedAtNanoseconds, 211)
        XCTAssertThrowsError(try gate.recordInitialOwnerCompleteExit(ownerPID: request.owner.pid, status: SIGKILL, observedAt: 211))
        let mode = DisplayModeState(width: 1000, height: 800, pixelWidth: 2000, pixelHeight: 1600,
                                    refreshRate: 60, ioDisplayModeID: 1)
        let displays = [DisplayIdentity.builtIn, .physical].enumerated().map { index, identity in
            DisplayState(id: UInt32(index + 1), identity: identity, identityUUID: UUID(), isOnline: true,
                         isActive: true, isMain: index == 0, isMirrored: false, originX: CGFloat(1000 * index),
                         originY: 0, width: 1000, height: 800, rotation: 0, mode: mode)
        }
        let quit = InternalDisableBatchBudget.PhysicalUnplugQuit(app: try ApplicationAutomationTarget.read(pid: getpid()),
            requestedAtNanoseconds: 213, deadlineNanoseconds: 240, recordSHA256: String(repeating: "a", count: 64),
            reconnectedSnapshot: Snapshot(displays: displays))
        try directory.write("f4-quit-request.json", value: quit)
        time = 214
        _ = try gate.consumeInitialOwnerFaultQuit()
        XCTAssertTrue(exists("f4-quit-consumed.json"))
        XCTAssertFalse(exists("f3-quit-consumed.json"))
        XCTAssertThrowsError(try gate.consumeInitialOwnerFaultQuit())
    }

    func testInitialOwnerCompleteExitRejectsUnboundStatusOwnerAndTime() throws {
        let (gate, request) = try initialOwnerCompleteExitFixture()
        XCTAssertThrowsError(try gate.recordInitialOwnerCompleteExit(ownerPID: request.owner.pid, status: 0, observedAt: 211))
        XCTAssertThrowsError(try gate.recordInitialOwnerCompleteExit(ownerPID: request.owner.pid + 1, status: SIGKILL, observedAt: 211))
        XCTAssertThrowsError(try gate.recordInitialOwnerCompleteExit(ownerPID: request.owner.pid, status: SIGKILL, observedAt: 209))
        XCTAssertThrowsError(try gate.recordInitialOwnerCompleteExit(ownerPID: request.owner.pid, status: SIGKILL, observedAt: 240))
        XCTAssertFalse(exists("f4-owner-exit.json"))
    }

    func testInitialOwnerCompleteExitRejectsMutatedAuthorization() throws {
        let (gate, request) = try initialOwnerCompleteExitFixture()
        let wrong = InternalDisableBatchBudget.InitialOwnerCompleteTermination(
            owner: request.owner, preparationSHA256: request.preparationSHA256, stopSHA256: "invalid",
            requestedAtNanoseconds: 210, deadlineNanoseconds: 240)
        try JSONEncoder().encode(wrong).write(to: root.appendingPathComponent("f4-owner-termination.json"))
        XCTAssertThrowsError(try gate.recordInitialOwnerCompleteExit(ownerPID: request.owner.pid, status: SIGKILL, observedAt: 211))
        XCTAssertFalse(exists("f4-owner-exit.json"))
    }

    func testInitialOwnerCompleteExitRejectsChangedStopEvidence() throws {
        let (gate, request) = try initialOwnerCompleteExitFixture()
        try Data("changed".utf8).write(to: root.appendingPathComponent("f4-stop-evidence.json"))
        XCTAssertThrowsError(try gate.recordInitialOwnerCompleteExit(ownerPID: request.owner.pid, status: SIGKILL, observedAt: 211))
        XCTAssertFalse(exists("f4-owner-exit.json"))
    }

    func testInitialOwnerFaultRecordsExactlyOnePreSubmitExitWithoutADisplayPermit() throws {
        let (record, processes) = try initialOwnerFixture()
        let gate = try budget()
        let read = { try XCTUnwrap(processes[$0]) }
        var protectionChecks = 0
        XCTAssertTrue(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                        readProcess: read) {
            protectionChecks += 1
            try self.authorizeInitialOwnerFault()
        })
        let directory = try LayoutCloseoutDirectory(root.path)
        let ready = try directory.read("initial-owner-fault-ready.json")
        let preparation = try JSONDecoder().decode(InternalDisableBatchBudget.InitialOwnerFaultPreparation.self, from: ready)
        let bytes = try directory.read("initial-owner-fault.json")
        let proof = try JSONDecoder().decode(InternalDisableBatchBudget.InitialOwnerFaultReceipt.self, from: bytes)
        XCTAssertEqual(preparation.app, processes[41])
        XCTAssertEqual(preparation.owner, processes[42])
        XCTAssertEqual(preparation.helper, processes[43])
        XCTAssertEqual(preparation.applying, record)
        XCTAssertEqual(proof.authorization.preparationSHA256, layoutCloseoutSHA256(ready))
        XCTAssertEqual(proof.consumedAtNanoseconds, 200)
        XCTAssertEqual(proof.deadlineNanoseconds, 250)
        XCTAssertEqual(protectionChecks, 3)
        XCTAssertTrue(exists("stopped"))
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                               readProcess: read) {})
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerFaultRequiresOriginalProcessAndTimeAfterPersistence() throws {
        let (record, processes) = try initialOwnerFixture()
        let read = { try XCTUnwrap(processes[$0]) }
        let gate = try budget()
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 44,
                                                               readProcess: read) {})
        XCTAssertFalse(exists("initial-owner-fault.json"))
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                               readProcess: read) {
            try self.authorizeInitialOwnerFault()
            if self.exists("initial-owner-fault.json") { self.time = 250 }
        })
        XCTAssertTrue(exists("stopped"))
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerFaultRejectsAuthorizationForAnotherPreparation() throws {
        let (record, processes) = try initialOwnerFixture()
        let gate = try budget()
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                               readProcess: { try XCTUnwrap(processes[$0]) }) {
            try self.authorizeInitialOwnerFault(hash: String(repeating: "a", count: 64))
        })
        XCTAssertTrue(exists("initial-owner-fault-ready.json"))
        XCTAssertFalse(exists("initial-owner-fault.json"))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerFaultCannotExitWithoutAuthorization() throws {
        let (record, processes) = try initialOwnerFixture()
        let gate = try budget()
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43,
                                                               readProcess: { try XCTUnwrap(processes[$0]) }) {
            if self.exists("initial-owner-fault-ready.json") { self.time = 250 }
        })
        XCTAssertTrue(exists("initial-owner-fault-ready.json"))
        XCTAssertFalse(exists("initial-owner-fault.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testInitialOwnerFaultPolicyNeverPermitsNormalDisplayWrites() throws {
        let (record, _) = try initialOwnerFixture()
        let gate = try budget()
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-owner-fault.json"))
        XCTAssertFalse(exists("initial-consumed.json"))
        XCTAssertThrowsError(try gate.consumeInitialOwnerFault(record, appPID: 41, ownerPID: 42, helperPID: 43) {})
    }

    func testInitialOwnerFaultQuitRequiresItsOwnReceiptAndDoesNotConsumeTwice() throws {
        let (record, processes) = try initialOwnerFixture()
        let directory = try LayoutCloseoutDirectory(root.path)
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        try FileManager.default.removeItem(at: root.appendingPathComponent("app-process.json"))
        try directory.write("app-process.json", value: app)
        let gate = try budget()
        XCTAssertEqual(gate.verifiedQuitAction, quitRestoredInitialOwnerAction)
        XCTAssertThrowsError(try gate.consumeInitialOwnerFaultQuit())
        XCTAssertTrue(try gate.consumeInitialOwnerFault(record, appPID: app.pid, ownerPID: 42, helperPID: 43,
            readProcess: { $0 == app.pid ? app : try XCTUnwrap(processes[$0]) }) {
            try self.authorizeInitialOwnerFault()
        })
        time = 220
        let mode = DisplayModeState(width: 1000, height: 800, pixelWidth: 2000, pixelHeight: 1600,
                                    refreshRate: 60, ioDisplayModeID: 1)
        let displays = [DisplayIdentity.builtIn, .physical].enumerated().map { index, identity in
            DisplayState(id: UInt32(index + 1), identity: identity, identityUUID: UUID(), isOnline: true,
                         isActive: true, isMain: index == 0, isMirrored: false, originX: CGFloat(1000 * index),
                         originY: 0, width: 1000, height: 800, rotation: 0, mode: mode)
        }
        let request = InternalDisableBatchBudget.PhysicalUnplugQuit(app: app, requestedAtNanoseconds: 210,
            deadlineNanoseconds: 240, recordSHA256: String(repeating: "a", count: 64),
            reconnectedSnapshot: Snapshot(displays: displays))
        try directory.write("f3-quit-request.json", value: request)
        XCTAssertThrowsError(try gate.consumePhysicalUnplugQuit())
        let quit = try gate.consumeInitialOwnerFaultQuit()
        XCTAssertEqual(quit.app, app)
        XCTAssertThrowsError(try gate.consumeInitialOwnerFaultQuit())
        XCTAssertTrue(exists("f3-quit-consumed.json"))
        XCTAssertFalse(exists("f5-quit-consumed.json"))
    }

    private struct WakeStopFixture: Encodable {
        let branch: String
        let recordAfterWake: RecoveryRecord
        let recordAtStop: RecoveryRecord
        let processes: [String: ApplicationAutomationTarget]
    }

    private func primaryReturnFixture() throws -> (InternalDisableBatchBudget, Snapshot, InternalDisplayState, [UInt32: DisplayOrigin]) {
        let (initial, _) = try initialOwnerFixture()
        let policy = InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250,
                                                       exitOnly: true, returnToPrimary: true)
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        let directory = try LayoutCloseoutDirectory(root.path)
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        try FileManager.default.removeItem(at: root.appendingPathComponent("app-process.json"))
        try directory.write("app-process.json", value: app)
        try directory.write("initial-consumed.json", value: UInt64(110))
        var restored = initial
        let external = restored.applied.main
        try restored.confirmApplied(DisplayLayout(main: external, origins: [external: DisplayOrigin(x: 0, y: 0)]), internalEnabled: false)
        restored.beginRestoration()
        try restored.confirmRestored(actual: restored.baseline, internalEnabled: true)
        try restored.confirmIndependentGuardVerification()
        let expectation = try InternalApplicationExpectation(record: restored)
        try directory.write("primary-authorized.json", value: InternalDisableBatchBudget.PrimaryAuthorization(
            app: app, session: expectation.session, generation: 1, requestedAtNanoseconds: 210))
        time = 220
        let gate = try budget()
        try gate.recordRestoration(restored, expectation: expectation)
        let mode = DisplayModeState(width: 1000, height: 800, pixelWidth: 2000, pixelHeight: 1600,
                                    refreshRate: 60, ioDisplayModeID: 1)
        let displays = [DisplayState(id: 1, identity: .builtIn, identityUUID: expectation.internalIdentity,
            isOnline: true, isActive: true, isMain: true, isMirrored: false, originX: 0, originY: 0,
            width: 1000, height: 800, rotation: 0, mode: mode),
            DisplayState(id: 2, identity: .physical, identityUUID: external,
            isOnline: true, isActive: true, isMain: false, isMirrored: false, originX: 1728, originY: 0,
            width: 1000, height: 800, rotation: 0, mode: mode)]
        let hardware = try XCTUnwrap(expectation.hardware)
        let inner = InternalDisplayState(id: 1, identityUUID: expectation.internalIdentity, isBuiltIn: true,
            isOnline: true, isActive: true, hardwareIdentity: hardware, reportedIdentityUUID: expectation.internalIdentity)
        return (gate, Snapshot(displays: displays), inner, [1: DisplayOrigin(x: -1728, y: 0), 2: DisplayOrigin(x: 0, y: 0)])
    }

    func testPrimaryReturnConsumesOneExactWriteAndChecksReceipt() throws {
        let (gate, snapshot, inner, origins) = try primaryReturnFixture()
        XCTAssertTrue(gate.allowsReturnToPrimary)
        XCTAssertThrowsError(try gate.validatePrimaryWrite(origins, consumed: false, verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner }))
        try gate.preparePrimaryController(verifyInternalClear: {})
        XCTAssertThrowsError(try gate.preparePrimaryController(verifyInternalClear: {}))
        try gate.consumePrimaryWrite(origins, verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner })
        try gate.validatePrimaryWrite(origins, consumed: true, verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner })
        XCTAssertThrowsError(try gate.consumePrimaryWrite(origins, verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner }))
        XCTAssertTrue(exists("primary-consumed.json"))
    }

    func testPrimaryReturnRejectsChangedLayoutIdentityAndStop() throws {
        let (gate, snapshot, inner, origins) = try primaryReturnFixture()
        XCTAssertThrowsError(try gate.preparePrimaryController(verifyInternalClear: { throw RecoveryError.unfinishedTransaction }))
        XCTAssertFalse(exists("primary-controller-created.json"))
        try gate.preparePrimaryController(verifyInternalClear: {})
        XCTAssertThrowsError(try gate.consumePrimaryWrite([1: DisplayOrigin(x: 0, y: 0)], verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner }))
        let wrong = InternalDisplayState(id: 3, identityUUID: inner.identityUUID, isBuiltIn: true,
            isOnline: true, isActive: true, hardwareIdentity: inner.hardwareIdentity, reportedIdentityUUID: inner.identityUUID)
        XCTAssertThrowsError(try gate.consumePrimaryWrite(origins, verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in wrong }))
        try LayoutCloseoutDirectory(root.path).write("stopped", data: Data())
        XCTAssertThrowsError(try gate.consumePrimaryWrite(origins, verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner }))
        XCTAssertFalse(exists("primary-consumed.json"))
    }

    func testPrimaryReturnRejectsExpiredAuthorizationAndChangedReceipt() throws {
        let (gate, snapshot, inner, origins) = try primaryReturnFixture()
        try gate.preparePrimaryController(verifyInternalClear: {})
        time = 250
        XCTAssertThrowsError(try gate.consumePrimaryWrite(origins, verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner }))
        time = 220
        try Data("{}".utf8).write(to: root.appendingPathComponent("restoration.json"))
        XCTAssertThrowsError(try gate.consumePrimaryWrite(origins, verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner }))
        XCTAssertFalse(exists("primary-consumed.json"))
    }

    func testPrimaryReturnConsumesPermitBeforeFinalClearance() throws {
        let (gate, snapshot, inner, origins) = try primaryReturnFixture()
        try gate.preparePrimaryController(verifyInternalClear: {})
        var calls = 0
        XCTAssertThrowsError(try gate.consumePrimaryWrite(origins, verifyInternalClear: {
            calls += 1
            if calls == 3 { throw RecoveryError.unfinishedTransaction }
        }, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner }))
        XCTAssertTrue(exists("primary-consumed.json"))
        XCTAssertThrowsError(try gate.consumePrimaryWrite(origins, verifyInternalClear: {}, snapshotReader: { snapshot }, internalReader: { _, _, _ in inner }))
    }

    func testPrimaryReturnRejectsConflictingPolicy() throws {
        for policy in [
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, returnToPrimary: true),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, exitOnly: true,
                                               noWakeDisable: true, returnToPrimary: true),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, exitOnly: true,
                                               stableHelperLoss: true, returnToPrimary: true)
        ] {
            try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
            XCTAssertThrowsError(try budget())
        }
    }

    private func appliedOwnerFixture(_ phase: String = "first-success") throws -> (InternalDisableBatchBudget, RecoveryRecord, [Int32: ApplicationAutomationTarget]) {
        let (initial, previous) = try initialOwnerFixture()
        let directory = try LayoutCloseoutDirectory(root.path)
        let policy = InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 180_000_000_100,
                                                       exitOnly: true, appliedOwnerLoss: phase)
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        try FileManager.default.removeItem(at: root.appendingPathComponent("app-process.json"))
        try directory.write("app-process.json", value: app)
        var processes = previous
        processes[app.pid] = app
        var record = initial
        let outer = record.applied.main
        let disabled = try DisplayLayout(main: outer, origins: [outer: DisplayOrigin(x: 0, y: 0)])
        try record.confirmApplied(disabled, internalEnabled: false)
        time = 110
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 200
        try gate.prepareAppliedOwner(record, appPID: app.pid, ownerPID: 42, helperPID: 43,
                                     readProcess: { try XCTUnwrap(processes[$0]) }) {}
        return (gate, record, processes)
    }

    func testAppliedOwnerFaultRequiresAuthorizationAndBindsExit() throws {
        let (gate, record, processes) = try appliedOwnerFixture()
        XCTAssertFalse(try gate.consumeAppliedOwnerFault(record: record, readProcess: { try XCTUnwrap(processes[$0]) }) {})
        try LayoutCloseoutDirectory(root.path).write("stopped", data: Data())
        try authorizeInitialOwnerFault(prefix: "applied-owner")
        XCTAssertTrue(try gate.consumeAppliedOwnerFault(record: record, readProcess: { try XCTUnwrap(processes[$0]) }) {})
        XCTAssertThrowsError(try gate.consumeAppliedOwnerFault(record: record, readProcess: { try XCTUnwrap(processes[$0]) }) {})
        XCTAssertThrowsError(try gate.consumeInitialOwnerFaultQuit())
        time = 201
        XCTAssertThrowsError(try gate.recordAppliedOwnerExit(ownerPID: 43, status: 85 << 8, observedAt: 201))
        XCTAssertThrowsError(try gate.recordAppliedOwnerExit(ownerPID: 42, status: 0, observedAt: 201))
        XCTAssertTrue(try gate.recordAppliedOwnerExit(ownerPID: 42, status: 85 << 8, observedAt: 201))
        XCTAssertEqual(gate.verifiedQuitAction, quitRestoredInitialOwnerAction)
        XCTAssertThrowsError(try gate.consumeInitialOwnerFaultQuit())
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        let mode = DisplayModeState(width: 1000, height: 800, pixelWidth: 2000, pixelHeight: 1600,
                                    refreshRate: 60, ioDisplayModeID: 1)
        let displays = [DisplayIdentity.builtIn, .physical].enumerated().map { index, identity in
            DisplayState(id: UInt32(index + 1), identity: identity, identityUUID: UUID(), isOnline: true,
                         isActive: true, isMain: index == 0, isMirrored: false, originX: CGFloat(1000 * index),
                         originY: 0, width: 1000, height: 800, rotation: 0, mode: mode)
        }
        let quit = InternalDisableBatchBudget.PhysicalUnplugQuit(app: app, requestedAtNanoseconds: 202,
            deadlineNanoseconds: 240, recordSHA256: String(repeating: "a", count: 64), reconnectedSnapshot: Snapshot(displays: displays))
        try LayoutCloseoutDirectory(root.path).write("applied-owner-quit-request.json", value: quit)
        time = 203
        _ = try gate.consumeInitialOwnerFaultQuit()
        XCTAssertTrue(exists("applied-owner-quit-consumed.json"))
        XCTAssertThrowsError(try gate.consumeInitialOwnerFaultQuit())
    }

    func testAppliedOwnerFaultRequiresActiveConfirmationAndHonorsCancellation() throws {
        let (gate, record, processes) = try appliedOwnerFixture("stable")
        let directory = try LayoutCloseoutDirectory(root.path)
        try directory.write("stopped", data: Data())
        try authorizeInitialOwnerFault(prefix: "applied-owner")
        XCTAssertThrowsError(try gate.consumeAppliedOwnerFault(record: record, readProcess: { try XCTUnwrap(processes[$0]) }) {})
        XCTAssertFalse(exists("applied-owner-decision.json"))
        time = 202
        try JSONEncoder().encode(InternalDisableBatchBudget.InitialOwnerFaultAuthorization(
            preparationSHA256: layoutCloseoutSHA256(try directory.read("applied-owner-ready.json")),
            requestedAtNanoseconds: time, stableConfirmedAtNanoseconds: 201)).write(to: root.appendingPathComponent("applied-owner-authorized.json"))
        try directory.write("applied-owner-decision.json", data: Data())
        XCTAssertThrowsError(try gate.consumeAppliedOwnerFault(record: record, readProcess: { try XCTUnwrap(processes[$0]) }) {})
        XCTAssertTrue(try directory.read("applied-owner-decision.json").isEmpty)
    }

    func testAppliedOwnerStableFaultAfterConfirmationAndLostProtection() throws {
        let (gate, record, processes) = try appliedOwnerFixture("stable")
        let directory = try LayoutCloseoutDirectory(root.path)
        try directory.write("stopped", data: Data())
        time = 202
        try authorizeInitialOwnerFault(prefix: "applied-owner", confirmedAt: 201)
        XCTAssertThrowsError(try gate.consumeAppliedOwnerFault(record: record, readProcess: { try XCTUnwrap(processes[$0]) }) {
            throw RecoveryError.unfinishedTransaction
        })
        XCTAssertFalse(exists("applied-owner-decision.json"))
        XCTAssertTrue(try gate.consumeAppliedOwnerFault(record: record, readProcess: { try XCTUnwrap(processes[$0]) }) {})
    }

    func testAppliedOwnerPolicyRejectsInvalidAndConflictingScopes() throws {
        for policy in [
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, exitOnly: true, appliedOwnerLoss: "unknown"),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, appliedOwnerLoss: "stable"),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, exitOnly: true,
                                               initialOwnerLoss: true, appliedOwnerLoss: "first-success")
        ] {
            try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
            XCTAssertThrowsError(try budget())
        }
    }

    private struct WakeCompleteStopFixture: Encodable {
        let branch: String
        let recordAtStop: RecoveryRecord
        let processes: [String: ApplicationAutomationTarget]
    }

    private func wakeCompleteFixture() throws -> (InternalDisableBatchBudget, RecoveryRecord, [Int32: ApplicationAutomationTarget]) {
        let (initial, oldProcesses) = try initialOwnerFixture(completeObservation: true)
        let directory = try LayoutCloseoutDirectory(root.path)
        let policy = InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250,
                                                       normalWakeReadiness: true, wakeOwnerCompleteObservation: true)
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        try directory.write("wake-authorized.json", value: UInt64(150))
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        try FileManager.default.removeItem(at: root.appendingPathComponent("app-process.json"))
        try directory.write("app-process.json", value: app)
        var processes = oldProcesses
        processes[app.pid] = app
        var json = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(initial)) as? [String: Any])
        json["generation"] = 2
        let applying = try JSONDecoder().decode(RecoveryRecord.self, from: JSONSerialization.data(withJSONObject: json))
        time = 110
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 200
        return (gate, applying, processes)
    }

    func testWakeOwnerCompleteRequiresBoundRelease() throws {
        let (gate, _, _) = try wakeCompleteFixture()
        XCTAssertThrowsError(try gate.consume(wakeAt: 160, configurationReadyAt: 180))
        XCTAssertFalse(exists("wake-consumed.json"))
    }

    func testWakeOwnerCompleteRejectsUnboundAuthorization() throws {
        let (gate, record, processes) = try wakeCompleteFixture()
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        XCTAssertThrowsError(try gate.prepareWakeOwnerComplete(record, appPID: app.pid, ownerPID: 42, helperPID: 43,
            wakeAt: 160, configurationReadyAt: 180, readProcess: { try XCTUnwrap(processes[$0]) }) {
            try self.authorizeInitialOwnerFault(hash: String(repeating: "a", count: 64), prefix: "wake-owner-complete")
        })
        XCTAssertFalse(exists("wake-owner-complete-released.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: 160, configurationReadyAt: 180))
    }

    func testWakeOwnerCompleteRejectsLostProtectionBeforeRelease() throws {
        let (gate, record, processes) = try wakeCompleteFixture()
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        XCTAssertThrowsError(try gate.prepareWakeOwnerComplete(record, appPID: app.pid, ownerPID: 42, helperPID: 43,
            wakeAt: 160, configurationReadyAt: 180, readProcess: { try XCTUnwrap(processes[$0]) }) {
            if self.exists("wake-owner-complete-ready.json") { throw RecoveryError.unfinishedTransaction }
        })
        XCTAssertFalse(exists("wake-owner-complete-released.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: 160, configurationReadyAt: 180))
    }

    func testWakeOwnerCompleteBindsExitAndRestrictedQuit() throws {
        let (gate, record, processes) = try wakeCompleteFixture()
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        try gate.prepareWakeOwnerComplete(record, appPID: app.pid, ownerPID: 42, helperPID: 43,
                                          wakeAt: 160, configurationReadyAt: 180,
                                          readProcess: { try XCTUnwrap(processes[$0]) }) {
            try self.authorizeInitialOwnerFault(prefix: "wake-owner-complete")
        }
        try gate.consume(wakeAt: 160, configurationReadyAt: 180)
        let directory = try LayoutCloseoutDirectory(root.path)
        let ready = try directory.read("wake-owner-complete-ready.json")
        let stop = WakeCompleteStopFixture(branch: "F2", recordAtStop: record,
            processes: ["app": app, "owner": try XCTUnwrap(processes[42]), "helper": try XCTUnwrap(processes[43])])
        let bytes = try JSONEncoder().encode(stop)
        try directory.write("f2-stop-evidence.json", data: bytes)
        let request = InternalDisableBatchBudget.InitialOwnerCompleteTermination(
            owner: try XCTUnwrap(processes[42]), preparationSHA256: layoutCloseoutSHA256(ready),
            stopSHA256: layoutCloseoutSHA256(bytes), requestedAtNanoseconds: 210, deadlineNanoseconds: 240)
        try directory.write("f2-owner-termination.json", value: request)
        try directory.write("stopped", data: Data())
        time = 212
        XCTAssertThrowsError(try gate.recordWakeOwnerCompleteExit(ownerPID: 42, status: 0, observedAt: 211))
        XCTAssertThrowsError(try gate.recordWakeOwnerCompleteExit(ownerPID: 43, status: SIGKILL, observedAt: 211))
        XCTAssertTrue(try gate.recordWakeOwnerCompleteExit(ownerPID: 42, status: SIGKILL, observedAt: 211))
        XCTAssertThrowsError(try gate.recordWakeOwnerCompleteExit(ownerPID: 42, status: SIGKILL, observedAt: 211))
        XCTAssertEqual(gate.verifiedQuitAction, quitRestoredWakeOwnerAction)
        XCTAssertThrowsError(try gate.consumeWakeRestorationOwnerFaultQuit())
        XCTAssertFalse(exists("f2-quit-consumed.json"))
        let mode = DisplayModeState(width: 1000, height: 800, pixelWidth: 2000, pixelHeight: 1600,
                                    refreshRate: 60, ioDisplayModeID: 1)
        let displays = [DisplayIdentity.builtIn, .physical].enumerated().map { index, identity in
            DisplayState(id: UInt32(index + 1), identity: identity, identityUUID: UUID(), isOnline: true,
                         isActive: true, isMain: index == 0, isMirrored: false, originX: CGFloat(1000 * index),
                         originY: 0, width: 1000, height: 800, rotation: 0, mode: mode)
        }
        let quit = InternalDisableBatchBudget.PhysicalUnplugQuit(app: app, requestedAtNanoseconds: 213,
            deadlineNanoseconds: 240, recordSHA256: String(repeating: "a", count: 64), reconnectedSnapshot: Snapshot(displays: displays))
        try directory.write("f2-quit-request.json", value: quit)
        time = 214
        _ = try gate.consumeWakeRestorationOwnerFaultQuit()
        XCTAssertTrue(exists("f2-quit-consumed.json"))
        XCTAssertThrowsError(try gate.consumeWakeRestorationOwnerFaultQuit())
    }

    private func wakeRestorationFixture() throws -> (InternalDisableBatchBudget, InternalDisableBatchBudget.WakeRestorationTermination, WakeStopFixture) {
        let (_, firstRecord, helper, owner) = try helperFaultFixture()
        let policy = InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250,
                                                       normalWakeReadiness: true, wakeRestorationOwnerObservation: true)
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        let directory = try LayoutCloseoutDirectory(root.path)
        try directory.write("wake-consumed.json", value: UInt64(200))
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        try directory.write("app-process.json", value: app)
        var json = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(firstRecord)) as? [String: Any])
        json["generation"] = 2
        let awake = try JSONDecoder().decode(RecoveryRecord.self, from: JSONSerialization.data(withJSONObject: json))
        var restoring = awake
        restoring.beginRestoration()
        let evidence = WakeStopFixture(branch: "F1", recordAfterWake: awake, recordAtStop: restoring,
                                       processes: ["app": app, "owner": owner, "helper": helper])
        let bytes = try JSONEncoder().encode(evidence)
        try directory.write("f1-stop-evidence.json", data: bytes)
        let request = InternalDisableBatchBudget.WakeRestorationTermination(
            app: app, owner: owner, helper: helper, stopSHA256: layoutCloseoutSHA256(bytes),
            stopRequestedAtNanoseconds: 205, requestedAtNanoseconds: 210, deadlineNanoseconds: 240)
        try directory.write("f1-owner-termination.json", value: request)
        time = 212
        return (try budget(), request, evidence)
    }

    func testWakeRestorationOwnerExitBindsFaultAndQuit() throws {
        let (gate, request, _) = try wakeRestorationFixture()
        XCTAssertEqual(gate.verifiedQuitAction, quitRestoredWakeOwnerAction)
        XCTAssertTrue(try gate.recordWakeRestorationOwnerExit(ownerPID: request.owner.pid, status: SIGKILL,
                     observedAt: 211, quitStartedAt: 207, quitDeadline: 245))
        let directory = try LayoutCloseoutDirectory(root.path)
        let receipt = try JSONDecoder().decode(InternalDisableBatchBudget.WakeRestorationExit.self,
                                               from: directory.read("f1-owner-exit.json"))
        XCTAssertEqual(receipt.authorization, request)
        XCTAssertThrowsError(try gate.recordWakeRestorationOwnerExit(ownerPID: request.owner.pid, status: SIGKILL,
                             observedAt: 211, quitStartedAt: 207, quitDeadline: 245))
        let mode = DisplayModeState(width: 1000, height: 800, pixelWidth: 2000, pixelHeight: 1600,
                                    refreshRate: 60, ioDisplayModeID: 1)
        let displays = [DisplayIdentity.builtIn, .physical].enumerated().map { index, identity in
            DisplayState(id: UInt32(index + 1), identity: identity, identityUUID: UUID(), isOnline: true,
                         isActive: true, isMain: index == 0, isMirrored: false, originX: CGFloat(1000 * index),
                         originY: 0, width: 1000, height: 800, rotation: 0, mode: mode)
        }
        let quit = InternalDisableBatchBudget.PhysicalUnplugQuit(app: request.app, requestedAtNanoseconds: 213,
            deadlineNanoseconds: 240, recordSHA256: String(repeating: "a", count: 64), reconnectedSnapshot: Snapshot(displays: displays))
        try directory.write("f1-quit-request.json", value: quit)
        time = 214
        _ = try gate.consumeWakeRestorationOwnerFaultQuit()
        XCTAssertTrue(exists("f1-quit-consumed.json"))
        XCTAssertThrowsError(try gate.consumeWakeRestorationOwnerFaultQuit())
    }

    func testWakeRestorationOwnerRejectsWrongSignalTimeAndStop() throws {
        let (gate, request, _) = try wakeRestorationFixture()
        XCTAssertThrowsError(try gate.recordWakeRestorationOwnerExit(ownerPID: request.owner.pid, status: 0,
                             observedAt: 211, quitStartedAt: 207, quitDeadline: 245))
        XCTAssertThrowsError(try gate.recordWakeRestorationOwnerExit(ownerPID: request.owner.pid + 1, status: SIGKILL,
                             observedAt: 211, quitStartedAt: 207, quitDeadline: 245))
        XCTAssertThrowsError(try gate.recordWakeRestorationOwnerExit(ownerPID: request.owner.pid, status: SIGKILL,
                             observedAt: 209, quitStartedAt: 207, quitDeadline: 245))
        XCTAssertThrowsError(try gate.recordWakeRestorationOwnerExit(ownerPID: request.owner.pid, status: SIGKILL,
                             observedAt: 211, quitStartedAt: 207, quitDeadline: 220))
        XCTAssertFalse(exists("f1-owner-exit.json"))
    }

    func testWakeRestorationOwnerRejectsDifferentGenerationOrSession() throws {
        let (gate, request, evidence) = try wakeRestorationFixture()
        for (key, value) in [("generation", 3 as Any), ("session", UUID().uuidString as Any)] {
            var json = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(evidence.recordAtStop)) as? [String: Any])
            json[key] = value
            let other = try JSONDecoder().decode(RecoveryRecord.self, from: JSONSerialization.data(withJSONObject: json))
            let changed = WakeStopFixture(branch: "F1", recordAfterWake: evidence.recordAfterWake, recordAtStop: other, processes: evidence.processes)
            let bytes = try JSONEncoder().encode(changed)
            try bytes.write(to: root.appendingPathComponent("f1-stop-evidence.json"))
            let rebound = InternalDisableBatchBudget.WakeRestorationTermination(app: request.app, owner: request.owner, helper: request.helper,
                stopSHA256: layoutCloseoutSHA256(bytes), stopRequestedAtNanoseconds: 205, requestedAtNanoseconds: 210, deadlineNanoseconds: 240)
            try JSONEncoder().encode(rebound).write(to: root.appendingPathComponent("f1-owner-termination.json"))
            XCTAssertThrowsError(try gate.recordWakeRestorationOwnerExit(ownerPID: request.owner.pid, status: SIGKILL,
                                 observedAt: 211, quitStartedAt: 207, quitDeadline: 245))
        }
    }

    func testWakeRestorationOwnerRejectsUnrelatedPolicy() throws {
        let (gate, _, helper, owner) = try helperFaultFixture()
        XCTAssertFalse(try gate.recordWakeRestorationOwnerExit(ownerPID: owner.pid, status: SIGKILL,
                           observedAt: 211, quitStartedAt: 207, quitDeadline: 245))
        XCTAssertNil(gate.verifiedQuitAction)
        XCTAssertNotEqual(helper.pid, owner.pid)
    }

    func testWakeRestorationOwnerPolicyRequiresNormalWakeAndExclusiveScope() throws {
        let invalid = [
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, wakeRestorationOwnerObservation: true),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, normalWakeReadiness: true,
                                             exitOnly: true, wakeRestorationOwnerObservation: true),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, normalWakeReadiness: true,
                                             initialOwnerLoss: true, wakeRestorationOwnerObservation: true),
            InternalDisableBatchBudget.Policy(bootSession: boot, started: 100, deadline: 250, normalWakeReadiness: true,
                                             physicalUnplug: true, wakeRestorationOwnerObservation: true)
        ]
        for policy in invalid {
            try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
            XCTAssertThrowsError(try budget())
        }
    }

    private func helperFaultFixture() throws -> (InternalDisableBatchBudget, RecoveryRecord,
                                                   ApplicationAutomationTarget, ApplicationAutomationTarget) {
        let policy = InternalDisableBatchBudget.Policy(bootSession: boot, started: 100,
            deadline: 180_000_000_100, exitOnly: true, stableHelperLoss: true)
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        let gate = try budget()
        let inner = UUID(), outer = UUID()
        let baseline = try DisplayLayout(main: inner, origins: [inner: DisplayOrigin(x: 0, y: 0),
                                                                outer: DisplayOrigin(x: 1920, y: 0)])
        let target = try internalApplicationTargetLayout(for: baseline, externalIdentity: outer)
        var record = try RecoveryRecord(baseline: baseline, target: target,
            internalDisplay: InternalDisplayResponsibility(identity: inner, baseline: true, applied: false,
                hardwareIdentity: InternalDisplayHardwareIdentity(bootSession: boot, registryEntryID: 1), numericIDHint: 1))
        try record.markApplying()
        let disabled = try DisplayLayout(main: outer, origins: [outer: DisplayOrigin(x: 0, y: 0)])
        try record.confirmApplied(disabled, internalEnabled: false)
        let owner = ApplicationAutomationTarget(pid: 42, startSeconds: 100, startMicroseconds: 1)
        let helper = ApplicationAutomationTarget(pid: 43, startSeconds: 101, startMicroseconds: 2)
        let directory = try LayoutCloseoutDirectory(root.path)
        try directory.write("owner-process.json", value: owner)
        try directory.write("helper-process.json", value: helper)
        try directory.write("initial-consumed.json", value: UInt64(100))
        try directory.write("stopped", data: Data())
        time = 200
        return (gate, record, helper, owner)
    }

    private func writeHelperFaultRequest(_ request: InternalDisableBatchBudget.HelperFaultRequest) throws {
        try JSONEncoder().encode(request).write(to: root.appendingPathComponent("helper-fault-request.json"))
        try FileManager.default.setAttributes([.posixPermissions: 0o600],
                                              ofItemAtPath: root.appendingPathComponent("helper-fault-request.json").path)
    }

    func testStableHelperFaultConsumesBoundRequestOnce() throws {
        let (gate, record, helper, owner) = try helperFaultFixture()
        XCTAssertNotNil(gate.helperFaultDirectoryDescriptor)
        XCTAssertFalse(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        let request = InternalDisableBatchBudget.HelperFaultRequest(target: helper, session: record.session,
                                                                    generation: record.generation, requestedAtNanoseconds: 150)
        try writeHelperFaultRequest(request)
        XCTAssertTrue(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        let bytes = try LayoutCloseoutDirectory(root.path).read("helper-fault-decision.json")
        let receipt = try JSONDecoder().decode(InternalDisableBatchBudget.HelperFaultReceipt.self, from: bytes)
        XCTAssertEqual(receipt.request, request)
        XCTAssertEqual(receipt.consumedAtNanoseconds, 200)
        XCTAssertThrowsError(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        XCTAssertEqual(try LayoutCloseoutDirectory(root.path).read("helper-fault-decision.json"), bytes)
    }

    func testStableHelperFaultCannotConsumeCancelledDecision() throws {
        let (gate, record, helper, owner) = try helperFaultFixture()
        try writeHelperFaultRequest(.init(target: helper, session: record.session,
                                         generation: record.generation, requestedAtNanoseconds: 150))
        let directory = try LayoutCloseoutDirectory(root.path)
        try directory.write("helper-fault-decision.json", data: Data())
        XCTAssertThrowsError(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        XCTAssertEqual(try directory.read("helper-fault-decision.json"), Data())
        XCTAssertFalse(exists(".helper-fault-consumed.pending"))
    }

    func testHelperFaultExitSamplingRequiresDecisionAndRetriesWithinDeadline() throws {
        let (gate, record, helper, owner) = try helperFaultFixture()
        var calls = 0
        let unexpectedWait: (pid_t) -> (pid_t, Int32, Int32) = { _ in
            calls += 1
            return (0, 0, 0)
        }
        XCTAssertNil(try gate.helperFaultExitStatusIfObserved(child: helper.pid, wait: unexpectedWait))
        XCTAssertEqual(calls, 0)
        try writeHelperFaultRequest(.init(target: helper, session: record.session,
                                         generation: record.generation, requestedAtNanoseconds: 150))
        XCTAssertTrue(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        let status = InternalDisableBatchBudget.helperFaultExitStatus << 8
        let result = try gate.helperFaultExitStatusIfObserved(child: helper.pid, wait: { pid in
            calls += 1
            if calls == 1 { return (0, 0, 0) }
            if calls == 2 { return (-1, 0, EINTR) }
            return (pid, status, 0)
        }, pause: { self.time += $0 })
        XCTAssertEqual(result, status)
        XCTAssertEqual(calls, 3)
        XCTAssertThrowsError(try gate.helperFaultExitStatusIfObserved(child: owner.pid, wait: unexpectedWait))
        XCTAssertNil(try gate.helperFaultExitStatusIfObserved(child: helper.pid, wait: { ($0, 0, 0) }))
        XCTAssertNil(try gate.helperFaultExitStatusIfObserved(child: helper.pid, wait: { ($0 + 1, status, 0) }))
        XCTAssertNil(try gate.helperFaultExitStatusIfObserved(child: helper.pid, wait: { _ in (-1, 0, ECHILD) }))
        time = 10_000_000_150
        let before = calls
        XCTAssertNil(try gate.helperFaultExitStatusIfObserved(child: helper.pid, wait: unexpectedWait))
        XCTAssertEqual(calls, before)
    }

    func testHelperFaultExitSamplingStopsAtLimitAndClockRollback() throws {
        let (gate, record, helper, owner) = try helperFaultFixture()
        try writeHelperFaultRequest(.init(target: helper, session: record.session,
                                         generation: record.generation, requestedAtNanoseconds: 150))
        XCTAssertTrue(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        let start = time
        XCTAssertNil(try gate.helperFaultExitStatusIfObserved(child: helper.pid, wait: { _ in (0, 0, 0) },
                                                             pause: { self.time += $0 }))
        XCTAssertEqual(time - start, 100_000_000)
        time = 200
        XCTAssertNil(try gate.helperFaultExitStatusIfObserved(child: helper.pid, wait: { _ in
            self.time -= 1
            return (helper.pid, InternalDisableBatchBudget.helperFaultExitStatus << 8, 0)
        }))
    }

    func testStableHelperFaultOwnerRestorationPreservesOriginalRecordAndDecision() throws {
        let (gate, record, helper, owner) = try helperFaultFixture()
        let request = InternalDisableBatchBudget.HelperFaultRequest(target: helper, session: record.session,
            generation: record.generation, requestedAtNanoseconds: 150)
        try writeHelperFaultRequest(request)
        XCTAssertTrue(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        var restored = record
        restored.beginRestoration()
        try restored.confirmRestored(actual: restored.baseline, internalEnabled: true)
        time = 220
        let status = InternalDisableBatchBudget.helperFaultExitStatus << 8
        try gate.recordHelperFaultOwnerRestoration(restored, exitedHelper: helper.pid, status: status, readOwner: { owner })
        let directory = try LayoutCloseoutDirectory(root.path)
        let proof = try directory.read("helper-fault-owner-restoration.json")
        let decoded = try JSONDecoder().decode(InternalDisableBatchBudget.HelperFaultOwnerRestoration.self, from: proof)
        XCTAssertEqual(decoded.version, 1)
        XCTAssertEqual(decoded.owner, owner)
        XCTAssertEqual(decoded.decision.request, request)
        XCTAssertEqual(decoded.decision.consumedAtNanoseconds, 200)
        XCTAssertEqual(decoded.record, restored)
        XCTAssertNil(decoded.record.independentGuardVerified)
        XCTAssertEqual(decoded.verifiedAtNanoseconds, 220)
        XCTAssertThrowsError(try gate.recordHelperFaultOwnerRestoration(
            restored, exitedHelper: helper.pid, status: status, readOwner: { owner }))
        XCTAssertEqual(try directory.read("helper-fault-owner-restoration.json"), proof)
    }

    func testStableHelperFaultOwnerRestorationRejectsMissingDecisionAndBadEndpoint() throws {
        let (gate, record, helper, owner) = try helperFaultFixture()
        let status = InternalDisableBatchBudget.helperFaultExitStatus << 8
        var restored = record
        restored.beginRestoration()
        try restored.confirmRestored(actual: restored.baseline, internalEnabled: true)
        XCTAssertThrowsError(try gate.recordHelperFaultOwnerRestoration(
            restored, exitedHelper: helper.pid, status: status, readOwner: { owner }))
        try writeHelperFaultRequest(.init(target: helper, session: record.session,
            generation: record.generation, requestedAtNanoseconds: 150))
        XCTAssertTrue(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        XCTAssertThrowsError(try gate.recordHelperFaultOwnerRestoration(
            record, exitedHelper: helper.pid, status: status, readOwner: { owner }))
        XCTAssertThrowsError(try gate.recordHelperFaultOwnerRestoration(
            restored, exitedHelper: helper.pid, status: 0, readOwner: { owner }))
        XCTAssertThrowsError(try gate.recordHelperFaultOwnerRestoration(
            restored, exitedHelper: owner.pid, status: status, readOwner: { owner }))
        XCTAssertThrowsError(try gate.recordHelperFaultOwnerRestoration(
            restored, exitedHelper: helper.pid, status: status, readOwner: { helper }))
        time = 10_000_000_150
        XCTAssertThrowsError(try gate.recordHelperFaultOwnerRestoration(
            restored, exitedHelper: helper.pid, status: status, readOwner: { owner }))
        XCTAssertFalse(exists("helper-fault-owner-restoration.json"))
    }

    func testStableHelperFaultRejectsWrongTargetGenerationTimeAndOwner() throws {
        let (gate, record, helper, owner) = try helperFaultFixture()
        let other = ApplicationAutomationTarget(pid: helper.pid, startSeconds: helper.startSeconds + 1,
                                                startMicroseconds: helper.startMicroseconds)
        for request in [
            InternalDisableBatchBudget.HelperFaultRequest(target: other, session: record.session,
                generation: record.generation, requestedAtNanoseconds: 150),
            InternalDisableBatchBudget.HelperFaultRequest(target: helper, session: record.session,
                generation: record.generation + 1, requestedAtNanoseconds: 150),
            InternalDisableBatchBudget.HelperFaultRequest(target: helper, session: record.session,
                generation: record.generation, requestedAtNanoseconds: 99),
            InternalDisableBatchBudget.HelperFaultRequest(target: helper, session: record.session,
                generation: record.generation, requestedAtNanoseconds: 201),
        ] {
            try writeHelperFaultRequest(request)
            XCTAssertThrowsError(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        }
        try writeHelperFaultRequest(.init(target: helper, session: record.session,
                                         generation: record.generation, requestedAtNanoseconds: 150))
        XCTAssertThrowsError(try gate.consumeHelperFault(record: record, helper: helper, owner: other))
        XCTAssertFalse(exists("helper-fault-decision.json"))
    }

    func testStableHelperFaultRequiresStoppedAndUnchangedPolicy() throws {
        let (gate, record, helper, owner) = try helperFaultFixture()
        try writeHelperFaultRequest(.init(target: helper, session: record.session,
                                         generation: record.generation, requestedAtNanoseconds: 150))
        try FileManager.default.removeItem(at: root.appendingPathComponent("stopped"))
        XCTAssertThrowsError(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        try LayoutCloseoutDirectory(root.path).write("stopped", data: Data())
        try Data("{}".utf8).write(to: root.appendingPathComponent("policy.json"))
        XCTAssertThrowsError(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        XCTAssertFalse(exists("helper-fault-decision.json"))
    }

    func testStableHelperFaultRejectsExpiredRequestAndWrongRecord() throws {
        let (gate, record, helper, owner) = try helperFaultFixture()
        try writeHelperFaultRequest(.init(target: helper, session: record.session,
                                         generation: record.generation, requestedAtNanoseconds: 150))
        var restored = record
        restored.beginRestoration()
        try restored.confirmRestored(actual: restored.baseline, internalEnabled: true)
        XCTAssertThrowsError(try gate.consumeHelperFault(record: restored, helper: helper, owner: owner))
        time = 10_000_000_150
        XCTAssertThrowsError(try gate.consumeHelperFault(record: record, helper: helper, owner: owner))
        XCTAssertFalse(exists("helper-fault-decision.json"))
    }

    func testStableHelperFaultPolicyRequiresExitOnly() throws {
        let gate = try budget()
        XCTAssertNil(gate.helperFaultDirectoryDescriptor)
        let policy = InternalDisableBatchBudget.Policy(bootSession: boot, started: 100,
            deadline: 180_000_000_100, stableHelperLoss: true)
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        XCTAssertThrowsError(try budget())
    }

    func testReadyTimeAllowsLateWakeAndStillRejectsThirdAttempt() throws {
        try enableNormalWakeReadiness()
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 11_000_000_200
        try gate.consume(wakeAt: 150, configurationReadyAt: time - 1)
        let original = try LayoutCloseoutDirectory(root.path).read("wake-consumed.json")
        XCTAssertThrowsError(try gate.consume(wakeAt: 150, configurationReadyAt: time))
        XCTAssertEqual(try LayoutCloseoutDirectory(root.path).read("wake-consumed.json"), original)
        XCTAssertTrue(exists("stopped"))
    }

    func testReadyTimeRequiresPolicyOptIn() throws {
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 200
        XCTAssertThrowsError(try gate.consume(wakeAt: 150, configurationReadyAt: 200))
        XCTAssertFalse(exists("wake-consumed.json"))
    }

    func testOptInWithoutReadyTimeRetainsRawWakeDeadline() throws {
        try enableNormalWakeReadiness()
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 10_000_000_150
        XCTAssertThrowsError(try gate.consume(wakeAt: 150))
        XCTAssertFalse(exists("wake-consumed.json"))
    }

    func testInitialAttemptRejectsReadyTime() throws {
        try enableNormalWakeReadiness()
        XCTAssertThrowsError(try budget().consume(wakeAt: nil, configurationReadyAt: 100))
        XCTAssertFalse(exists("initial-consumed.json"))
    }

    func testReadyTimeBeforeWakeIsRejected() throws {
        try enableNormalWakeReadiness()
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 200
        XCTAssertThrowsError(try gate.consume(wakeAt: 160, configurationReadyAt: 159))
        XCTAssertFalse(exists("wake-consumed.json"))
    }

    func testReadyTimeBeforePermitIsRejected() throws {
        try enableNormalWakeReadiness()
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 200
        XCTAssertThrowsError(try gate.consume(wakeAt: 120, configurationReadyAt: 149))
        XCTAssertFalse(exists("wake-consumed.json"))
    }

    func testFutureReadyTimeIsRejected() throws {
        try enableNormalWakeReadiness()
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 200
        XCTAssertThrowsError(try gate.consume(wakeAt: 150, configurationReadyAt: 201))
        XCTAssertFalse(exists("wake-consumed.json"))
    }

    func testSlowWakeConsumptionCannotCrossReadyWindow() throws {
        try enableNormalWakeReadiness()
        var reads = 0
        let gate = try InternalDisableBatchBudget(path: root.path, now: {
            reads += 1
            return reads <= 2 ? 100 : (reads == 3 ? 200 : 10_000_000_200)
        }, boot: { self.boot })
        try gate.consume(wakeAt: nil)
        XCTAssertThrowsError(try gate.consume(wakeAt: 150, configurationReadyAt: 200))
        XCTAssertTrue(exists("wake-consumed.json"))
        XCTAssertTrue(exists("stopped"))
    }

    func testReadyTimeCannotExtendPolicyDeadline() throws {
        try enableNormalWakeReadiness()
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 180_000_000_100
        XCTAssertThrowsError(try gate.consume(wakeAt: 150, configurationReadyAt: time - 1))
        XCTAssertFalse(exists("wake-consumed.json"))
    }
    func testProcessRegistrationUsesCurrentKernelIdentityAndIsExclusive() throws {
        let gate = try budget()
        try gate.registerProcess(role: "app", pid: getpid())
        let bytes = try LayoutCloseoutDirectory(root.path).read("app-process.json")
        XCTAssertEqual(try JSONDecoder().decode(ApplicationAutomationTarget.self, from: bytes),
                       try ApplicationAutomationTarget.read(pid: getpid()))
        XCTAssertThrowsError(try gate.registerProcess(role: "app", pid: getpid()))
        XCTAssertThrowsError(try gate.registerProcess(role: "../other", pid: getpid()))
        XCTAssertEqual(try LayoutCloseoutDirectory(root.path).read("app-process.json"), bytes)
    }

    func testProcessReceiptIsInvisibleUntilCompleteAndIdentityRechecked() throws {
        let gate = try budget()
        var reads = 0
        try gate.registerProcess(role: "app", pid: getpid()) { pid in
            reads += 1
            if reads == 2 {
                XCTAssertFalse(self.exists("app-process.json"))
                let staged = try LayoutCloseoutDirectory(self.root.path).read(".app-process.pending")
                XCTAssertEqual(try JSONDecoder().decode(ApplicationAutomationTarget.self, from: staged),
                               try ApplicationAutomationTarget.read(pid: pid))
            }
            return try ApplicationAutomationTarget.read(pid: pid)
        }
        XCTAssertEqual(reads, 2)
        XCTAssertTrue(exists("app-process.json"))
    }

    func testInitialAndOneWakeAttemptAreDurableAndThirdIsRejected() throws {
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        XCTAssertTrue(exists("initial-consumed.json"))
        time = 200
        try gate.consume(wakeAt: 150)
        XCTAssertTrue(exists("wake-consumed.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: 150))
        XCTAssertTrue(exists("stopped"))
    }
    func testExitOnlyRejectsWakePermitAndRestartCannotReclaimInitialSlot() throws {
        let policy = InternalDisableBatchBudget.Policy(
            bootSession: boot, started: 100, deadline: 180_000_000_100, exitOnly: true
        )
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 200
        XCTAssertThrowsError(try gate.consume(wakeAt: 150))
        XCTAssertFalse(exists("wake-consumed.json"))
        XCTAssertTrue(exists("stopped"))
        XCTAssertThrowsError(try budget().consume(wakeAt: nil))
        XCTAssertThrowsError(try budget().consume(wakeAt: 150))
    }

    func testSleepWithoutReapplicationRejectsWakeEvenWithAStalePermit() throws {
        for observation in [true, false] {
            let policy = InternalDisableBatchBudget.Policy(
                bootSession: boot, started: 100, deadline: 1000, normalWakeReadiness: true,
                wakeOwnerCompleteObservation: observation, noWakeDisable: true
            )
            try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
            if observation { XCTAssertThrowsError(try budget()) }
        }
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 200
        XCTAssertThrowsError(try gate.consume(wakeAt: 150, configurationReadyAt: 160))
        XCTAssertFalse(exists("wake-consumed.json"))
        XCTAssertTrue(exists("stopped"))
        XCTAssertThrowsError(try budget().consume(wakeAt: nil))
    }

    func testExitOnlyRestartCannotReclaimInitialBeforeWakeAttempt() throws {
        let policy = InternalDisableBatchBudget.Policy(
            bootSession: boot, started: 100, deadline: 180_000_000_100, exitOnly: true
        )
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        try budget().consume(wakeAt: nil)
        time = 200
        XCTAssertThrowsError(try budget().consume(wakeAt: 150))
        XCTAssertFalse(exists("wake-consumed.json"))
        XCTAssertThrowsError(try budget().consume(wakeAt: nil))
    }

    func testExitOnlyAndNormalWakeReadinessCannotBothBeEnabled() throws {
        let policy = InternalDisableBatchBudget.Policy(
            bootSession: boot, started: 100, deadline: 180_000_000_100, normalWakeReadiness: true, exitOnly: true
        )
        try JSONEncoder().encode(policy).write(to: root.appendingPathComponent("policy.json"))
        XCTAssertThrowsError(try budget())
        XCTAssertFalse(exists("initial-consumed.json"))
    }
    func testRestartCannotReclaimInitialSlot() throws {
        try budget().consume(wakeAt: nil)
        XCTAssertThrowsError(try budget().consume(wakeAt: nil))
    }
    func testManualReapplyConsumesNoWakeSlotAndLatchesStop() throws {
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        time = 200
        XCTAssertThrowsError(try gate.consume(wakeAt: 150))
        XCTAssertFalse(exists("wake-consumed.json"))
    }
    func testWakeBeforeInitialAttemptIsRejected() throws {
        XCTAssertThrowsError(try budget().consume(wakeAt: 100))
        XCTAssertFalse(exists("initial-consumed.json"))
    }
    func testOriginalDeadlineAndClockRegressionRejectBeforeConsumption() throws {
        let gate = try budget()
        time = 180_000_000_100
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        time = 99
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }
    func testWakeDeadlineDoesNotRenewTotalWindow() throws {
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 10_000_000_200
        XCTAssertThrowsError(try gate.consume(wakeAt: 200))
        XCTAssertFalse(exists("wake-consumed.json"))
    }
    func testWrongBootAndMalformedConfigurationFailClosed() throws {
        XCTAssertThrowsError(try InternalDisableBatchBudget(path: root.path, boot: { UUID() }))
        XCTAssertThrowsError(try InternalDisableBatchBudget.configured(environment:
            [InternalDisableBatchBudget.environmentKey: ""]))
        XCTAssertNil(try InternalDisableBatchBudget.configured(environment: [:]))
    }
    func testSymlinkCannotStandInForConsumptionFile() throws {
        let target = root.appendingPathComponent("untouched")
        try Data("original".utf8).write(to: target)
        try FileManager.default.createSymbolicLink(at: root.appendingPathComponent("initial-consumed.json"),
                                                   withDestinationURL: target)
        XCTAssertThrowsError(try budget().consume(wakeAt: nil))
        XCTAssertEqual(try String(contentsOf: target, encoding: .utf8), "original")
    }
    func testExternalStopPreventsNewAttempt() throws {
        let gate = try budget()
        try LayoutCloseoutDirectory(root.path).write("stopped", data: Data())
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }
    func testMissingRequestPermitPreventsAutomaticStartup() throws {
        try FileManager.default.removeItem(at: root.appendingPathComponent("initial-authorized.json"))
        XCTAssertThrowsError(try budget().consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }
    func testPolicyMutationIsRejected() throws {
        let gate = try budget()
        try Data("{}".utf8).write(to: root.appendingPathComponent("policy.json"))
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertFalse(exists("initial-consumed.json"))
    }
    func testWakeBeforeSleepPermitIsRejected() throws {
        let gate = try budget()
        try gate.consume(wakeAt: nil)
        time = 200
        XCTAssertThrowsError(try gate.consume(wakeAt: 140))
        XCTAssertFalse(exists("wake-consumed.json"))
    }
    func testSlowDurableConsumptionCannotStartDisplayWorkAfterDeadline() throws {
        var reads = 0
        let gate = try InternalDisableBatchBudget(path: root.path, now: {
            reads += 1
            return reads == 1 ? 100 : 180_000_000_100
        }, boot: { self.boot })
        XCTAssertThrowsError(try gate.consume(wakeAt: nil))
        XCTAssertTrue(exists("initial-consumed.json"))
        XCTAssertTrue(exists("stopped"))
    }
}
