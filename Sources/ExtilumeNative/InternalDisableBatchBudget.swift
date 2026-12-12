import Darwin
import ExtilumeCore
import Foundation

// Only the isolated batch launcher supplies this environment; normal sessions have no batch quota.
final class InternalDisableBatchBudget {
    static let environmentKey = "EXTILUME_RECOVERY_BATCH_DIRECTORY"
    static let helperFaultExitStatus: Int32 = 83
    static let initialOwnerFaultExitStatus: Int32 = 84
    struct Policy: Codable {
        let bootSession: UUID
        let started: UInt64
        let deadline: UInt64
        let normalWakeReadiness: Bool?
        let exitOnly: Bool?
        let stableHelperLoss: Bool?
        let physicalUnplug: Bool?
        let initialOwnerLoss: Bool?
        let initialOwnerCompleteObservation: Bool?
        let wakeRestorationOwnerObservation: Bool?

        init(bootSession: UUID, started: UInt64, deadline: UInt64, normalWakeReadiness: Bool? = nil,
             exitOnly: Bool? = nil, stableHelperLoss: Bool? = nil, physicalUnplug: Bool? = nil,
             initialOwnerLoss: Bool? = nil, initialOwnerCompleteObservation: Bool? = nil,
             wakeRestorationOwnerObservation: Bool? = nil) {
            self.bootSession = bootSession
            self.started = started
            self.deadline = deadline
            self.normalWakeReadiness = normalWakeReadiness
            self.exitOnly = exitOnly
            self.stableHelperLoss = stableHelperLoss
            self.physicalUnplug = physicalUnplug
            self.initialOwnerLoss = initialOwnerLoss
            self.initialOwnerCompleteObservation = initialOwnerCompleteObservation
            self.wakeRestorationOwnerObservation = wakeRestorationOwnerObservation
        }
    }
    enum Failure: Error { case rejected }
    struct RestorationReceipt: Codable {
        let version: Int
        let app: ApplicationAutomationTarget
        let verifiedAtNanoseconds: UInt64
        let expectation: InternalApplicationExpectation
        let record: RecoveryRecord
    }
    struct HelperFaultRequest: Codable, Equatable {
        let target: ApplicationAutomationTarget
        let session: UUID
        let generation: UInt64
        let requestedAtNanoseconds: UInt64
    }
    struct HelperFaultReceipt: Codable {
        let request: HelperFaultRequest
        let consumedAtNanoseconds: UInt64
    }
    struct HelperFaultOwnerRestoration: Codable {
        let version: Int
        let owner: ApplicationAutomationTarget
        let decision: HelperFaultReceipt
        let record: RecoveryRecord
        let verifiedAtNanoseconds: UInt64
    }
    struct InitialOwnerFaultPreparation: Codable {
        let app: ApplicationAutomationTarget
        let owner: ApplicationAutomationTarget
        let helper: ApplicationAutomationTarget
        let applying: RecoveryRecord
        let readyAtNanoseconds: UInt64
    }
    struct InitialOwnerFaultAuthorization: Codable {
        let preparationSHA256: String
        let requestedAtNanoseconds: UInt64
    }
    struct InitialOwnerFaultReceipt: Codable {
        let authorization: InitialOwnerFaultAuthorization
        let consumedAtNanoseconds: UInt64
        let deadlineNanoseconds: UInt64
    }
    struct InitialOwnerCompleteTermination: Codable, Equatable {
        let owner: ApplicationAutomationTarget
        let preparationSHA256: String
        let stopSHA256: String
        let requestedAtNanoseconds: UInt64
        let deadlineNanoseconds: UInt64
    }
    struct InitialOwnerCompleteExit: Codable {
        let authorization: InitialOwnerCompleteTermination
        let exitObservedAtNanoseconds: UInt64
    }
    struct WakeRestorationTermination: Codable, Equatable {
        let app: ApplicationAutomationTarget
        let owner: ApplicationAutomationTarget
        let helper: ApplicationAutomationTarget
        let stopSHA256: String
        let stopRequestedAtNanoseconds: UInt64
        let requestedAtNanoseconds: UInt64
        let deadlineNanoseconds: UInt64
    }
    struct WakeRestorationExit: Codable {
        let authorization: WakeRestorationTermination
        let exitObservedAtNanoseconds: UInt64
    }
    private struct WakeRestorationEvidence: Decodable {
        let branch: String
        let recordAfterWake: RecoveryRecord
        let recordAtStop: RecoveryRecord
        let processes: [String: ApplicationAutomationTarget]
    }
    struct PhysicalUnplugQuit: Codable {
        let app: ApplicationAutomationTarget
        let requestedAtNanoseconds: UInt64
        let deadlineNanoseconds: UInt64
        let recordSHA256: String
        let reconnectedSnapshot: Snapshot
    }
    private let directory: LayoutCloseoutDirectory
    private let policyBytes: Data
    private let policy: Policy
    private let now: () throws -> UInt64
    private var firstAttempt: UInt64?
    private var completeObservationDeadline: UInt64?
    private var lastTime: UInt64
    private var stopped = false

    var allowsNormalWakeReadiness: Bool { policy.normalWakeReadiness == true }
    var verifiedQuitAction: String? {
        if policy.physicalUnplug == true { return quitRestoredUnplugAction }
        if policy.initialOwnerLoss == true || policy.initialOwnerCompleteObservation == true { return quitRestoredInitialOwnerAction }
        if policy.wakeRestorationOwnerObservation == true { return quitRestoredWakeOwnerAction }
        return nil
    }
    var helperFaultDirectoryDescriptor: Int32? { policy.stableHelperLoss == true ? directory.descriptor : nil }

    func verifyStoppedHelperFault(bundle: URL) throws {
        let name = directory.url.lastPathComponent
        guard policy.stableHelperLoss == true, try directory.read("policy.json") == policyBytes,
              try directory.read("stopped").isEmpty, name.hasSuffix(".native"),
              let candidate = UUID(uuidString: String(name.dropLast(".native".count))) else { throw Failure.rejected }
        try directory.requireAbsent("wake-consumed.json")
        _ = try directory.read("helper-fault-owner-restoration.json")
        try verifyStableHelperLossClearanceReceipt(bundle: bundle, candidate: candidate)
    }

    func consumePhysicalUnplugQuit() throws -> PhysicalUnplugQuit {
        guard policy.physicalUnplug == true else { throw Failure.rejected }
        let initial = try JSONDecoder().decode(UInt64.self, from: directory.read("initial-consumed.json"))
        return try consumeVerifiedQuit(prefix: "f5", after: initial)
    }

    func consumeInitialOwnerFaultQuit() throws -> PhysicalUnplugQuit {
        if policy.initialOwnerCompleteObservation == true {
            let exit = try verifiedInitialOwnerCompleteExit()
            return try consumeVerifiedQuit(prefix: "f4", after: exit.exitObservedAtNanoseconds)
        }
        guard policy.initialOwnerLoss == true else { throw Failure.rejected }
        let decoder = JSONDecoder()
        let receipt = try decoder.decode(InitialOwnerFaultReceipt.self, from: directory.read("initial-owner-fault.json"))
        let authorized = try decoder.decode(InitialOwnerFaultAuthorization.self,
                                            from: directory.read("initial-owner-fault-authorized.json"))
        guard receipt.authorization.preparationSHA256 == layoutCloseoutSHA256(try directory.read("initial-owner-fault-ready.json")),
              receipt.authorization.preparationSHA256 == authorized.preparationSHA256,
              receipt.authorization.requestedAtNanoseconds == authorized.requestedAtNanoseconds,
              policy.started <= authorized.requestedAtNanoseconds,
              authorized.requestedAtNanoseconds <= receipt.consumedAtNanoseconds,
              receipt.consumedAtNanoseconds < receipt.deadlineNanoseconds,
              receipt.deadlineNanoseconds <= policy.deadline else { throw Failure.rejected }
        try directory.requireAbsent("initial-consumed.json")
        return try consumeVerifiedQuit(prefix: "f3", after: receipt.consumedAtNanoseconds)
    }

    private func wakeRestorationEvidence(ownerPID: Int32, observedAt: UInt64) throws -> WakeRestorationTermination {
        guard policy.wakeRestorationOwnerObservation == true, try directory.read("policy.json") == policyBytes,
              try directory.read("stopped").isEmpty else { throw Failure.rejected }
        let decoder = JSONDecoder()
        let initial = try decoder.decode(UInt64.self, from: directory.read("initial-consumed.json"))
        let wake = try decoder.decode(UInt64.self, from: directory.read("wake-consumed.json"))
        let bytes = try directory.read("f1-stop-evidence.json")
        let evidence = try decoder.decode(WakeRestorationEvidence.self, from: bytes)
        let request = try decoder.decode(WakeRestorationTermination.self, from: directory.read("f1-owner-termination.json"))
        func registered(_ role: String) throws -> ApplicationAutomationTarget {
            try decoder.decode(ApplicationAutomationTarget.self, from: directory.read(role + "-process.json"))
        }
        try evidence.recordAfterWake.validate()
        var restoring = evidence.recordAfterWake
        guard restoring.phase == .owned, restoring.generation > 1, !restoring.sourceUnresolved,
              restoring.layoutPending, restoring.externalDisplay == nil, restoring.independentGuardVerified == nil,
              let inner = restoring.internalDisplay, inner.baseline, !inner.applied, inner.pending,
              inner.hardwareIdentity?.bootSession == policy.bootSession else { throw Failure.rejected }
        restoring.beginRestoration()
        let current = try now()
        guard evidence.branch == "F1", evidence.recordAtStop == restoring,
              request.app == (try registered("app")), request.owner == (try registered("owner")),
              request.helper == (try registered("helper")), request.owner.pid == ownerPID,
              request.app == (try ApplicationAutomationTarget.read(pid: getpid())),
              Set([request.app.pid, request.owner.pid, request.helper.pid]).count == 3,
              evidence.processes["app"] == request.app, evidence.processes["owner"] == request.owner,
              evidence.processes["helper"] == request.helper,
              request.stopSHA256 == layoutCloseoutSHA256(bytes),
              policy.started <= initial, initial < wake, wake < request.stopRequestedAtNanoseconds,
              request.stopRequestedAtNanoseconds <= request.requestedAtNanoseconds,
              request.requestedAtNanoseconds <= observedAt, observedAt <= current,
              observedAt < request.deadlineNanoseconds, request.deadlineNanoseconds <= policy.deadline,
              request.deadlineNanoseconds - request.stopRequestedAtNanoseconds <= 10_000_000_000
        else { throw Failure.rejected }
        return request
    }

    func recordWakeRestorationOwnerExit(ownerPID: Int32, status: Int32, observedAt: UInt64,
                                        quitStartedAt: UInt64, quitDeadline: UInt64) throws -> Bool {
        guard policy.wakeRestorationOwnerObservation == true else { return false }
        guard status == SIGKILL else { throw Failure.rejected }
        let request = try wakeRestorationEvidence(ownerPID: ownerPID, observedAt: observedAt)
        guard request.stopRequestedAtNanoseconds <= quitStartedAt, quitStartedAt <= request.requestedAtNanoseconds,
              request.deadlineNanoseconds <= quitDeadline else { throw Failure.rejected }
        try directory.write("f1-owner-exit.json", value: WakeRestorationExit(authorization: request, exitObservedAtNanoseconds: observedAt))
        return true
    }

    func consumeWakeRestorationOwnerFaultQuit() throws -> PhysicalUnplugQuit {
        let exit = try JSONDecoder().decode(WakeRestorationExit.self, from: directory.read("f1-owner-exit.json"))
        let request = try wakeRestorationEvidence(ownerPID: exit.authorization.owner.pid, observedAt: exit.exitObservedAtNanoseconds)
        guard request == exit.authorization else { throw Failure.rejected }
        return try consumeVerifiedQuit(prefix: "f1", after: exit.exitObservedAtNanoseconds, allowWake: true)
    }

    private func initialOwnerCompleteEvidence(ownerPID: Int32, observedAt: UInt64) throws -> InitialOwnerCompleteTermination {
        guard policy.initialOwnerCompleteObservation == true, try directory.read("policy.json") == policyBytes,
              try directory.read("stopped").isEmpty else { throw Failure.rejected }
        try directory.requireAbsent("wake-authorized.json")
        try directory.requireAbsent("wake-consumed.json")
        let decoder = JSONDecoder()
        let readyBytes = try directory.read("initial-owner-complete-ready.json")
        let ready = try decoder.decode(InitialOwnerFaultPreparation.self, from: readyBytes)
        let authorized = try decoder.decode(InitialOwnerFaultAuthorization.self,
                                            from: directory.read("initial-owner-complete-authorized.json"))
        let released = try decoder.decode(InitialOwnerFaultReceipt.self,
                                          from: directory.read("initial-owner-complete-released.json"))
        let consumed = try decoder.decode(UInt64.self, from: directory.read("initial-consumed.json"))
        let owner = try decoder.decode(ApplicationAutomationTarget.self, from: directory.read("owner-process.json"))
        let request = try decoder.decode(InitialOwnerCompleteTermination.self, from: directory.read("f4-owner-termination.json"))
        let hash = layoutCloseoutSHA256(readyBytes)
        let validStopHash = request.stopSHA256.utf8.count == 64 && request.stopSHA256.utf8.allSatisfy {
            (48...57).contains($0) || (97...102).contains($0)
        }
        let current = try now()
        guard owner.pid == ownerPID, owner == ready.owner, request.owner == owner,
              authorized.preparationSHA256 == hash, released.authorization.preparationSHA256 == hash,
              released.authorization.requestedAtNanoseconds == authorized.requestedAtNanoseconds,
              request.preparationSHA256 == hash, validStopHash,
              request.stopSHA256 == layoutCloseoutSHA256(try directory.read("f4-stop-evidence.json")),
              policy.started <= ready.readyAtNanoseconds, ready.readyAtNanoseconds <= authorized.requestedAtNanoseconds,
              authorized.requestedAtNanoseconds <= released.consumedAtNanoseconds,
              released.consumedAtNanoseconds <= consumed, consumed <= request.requestedAtNanoseconds,
              request.requestedAtNanoseconds < released.deadlineNanoseconds,
              request.requestedAtNanoseconds <= observedAt, observedAt <= current,
              observedAt < request.deadlineNanoseconds, request.deadlineNanoseconds <= policy.deadline,
              released.deadlineNanoseconds <= policy.deadline,
              request.deadlineNanoseconds - request.requestedAtNanoseconds <= 10_000_000_000
        else { throw Failure.rejected }
        return request
    }

    func recordInitialOwnerCompleteExit(ownerPID: Int32, status: Int32, observedAt: UInt64) throws -> Bool {
        guard policy.initialOwnerCompleteObservation == true else { return false }
        guard status == SIGKILL else { throw Failure.rejected }
        let request = try initialOwnerCompleteEvidence(ownerPID: ownerPID, observedAt: observedAt)
        let receipt = InitialOwnerCompleteExit(authorization: request, exitObservedAtNanoseconds: observedAt)
        try directory.write("f4-owner-exit.json", value: receipt)
        return true
    }

    private func verifiedInitialOwnerCompleteExit() throws -> InitialOwnerCompleteExit {
        let receipt = try JSONDecoder().decode(InitialOwnerCompleteExit.self, from: directory.read("f4-owner-exit.json"))
        let request = try initialOwnerCompleteEvidence(ownerPID: receipt.authorization.owner.pid,
                                                        observedAt: receipt.exitObservedAtNanoseconds)
        guard receipt.authorization == request else { throw Failure.rejected }
        return receipt
    }

    private func consumeVerifiedQuit(prefix: String, after initial: UInt64, allowWake: Bool = false) throws -> PhysicalUnplugQuit {
        guard try directory.read("policy.json") == policyBytes, try directory.read("stopped").isEmpty
        else { throw Failure.rejected }
        if !allowWake { try directory.requireAbsent("wake-consumed.json") }
        let decoder = JSONDecoder()
        let request = try decoder.decode(PhysicalUnplugQuit.self, from: directory.read(prefix + "-quit-request.json"))
        let registered = try decoder.decode(ApplicationAutomationTarget.self, from: directory.read("app-process.json"))
        let at = try now()
        guard try registered == ApplicationAutomationTarget.read(pid: getpid()), request.app == registered,
              policy.started <= initial, initial <= request.requestedAtNanoseconds,
              request.requestedAtNanoseconds <= at, at < request.deadlineNanoseconds,
              request.deadlineNanoseconds <= policy.deadline,
              request.deadlineNanoseconds - request.requestedAtNanoseconds <= 10_000_000_000,
              request.reconnectedSnapshot.displays.count == 2,
              request.reconnectedSnapshot.displays.allSatisfy({ $0.isOnline && $0.isActive && !$0.isMirrored })
        else { throw Failure.rejected }
        try directory.write(prefix + "-quit-consumed.json", value: request)
        guard try directory.read("policy.json") == policyBytes,
              try now() < request.deadlineNanoseconds else { throw Failure.rejected }
        return request
    }

    static func configured(environment: [String: String] = ProcessInfo.processInfo.environment) throws -> InternalDisableBatchBudget? {
        guard let path = environment[environmentKey] else { return nil }
        return try Self(path: path)
    }

    init(path: String, now: @escaping () throws -> UInt64 = ContinuousClock.nanoseconds,
         boot: () throws -> UUID = currentBootSession) throws {
        directory = try LayoutCloseoutDirectory(path)
        policyBytes = try directory.read("policy.json")
        policy = try JSONDecoder().decode(Policy.self, from: policyBytes)
        guard !(policy.exitOnly == true && policy.normalWakeReadiness == true),
              policy.stableHelperLoss != true || (policy.exitOnly == true && policy.normalWakeReadiness != true),
              policy.physicalUnplug != true || (policy.exitOnly == true && policy.stableHelperLoss != true),
              policy.initialOwnerLoss != true || (policy.exitOnly == true && policy.stableHelperLoss != true
                  && policy.physicalUnplug != true),
              policy.initialOwnerCompleteObservation != true || (policy.exitOnly == true
                  && policy.initialOwnerLoss != true && policy.stableHelperLoss != true && policy.physicalUnplug != true),
              policy.wakeRestorationOwnerObservation != true || (policy.normalWakeReadiness == true
                  && policy.exitOnly != true && policy.initialOwnerLoss != true && policy.initialOwnerCompleteObservation != true
                  && policy.stableHelperLoss != true && policy.physicalUnplug != true),
              policy.bootSession == (try boot()), policy.deadline > policy.started,
              policy.deadline - policy.started <= 180_000_000_000 else { throw Failure.rejected }
        self.now = now
        lastTime = policy.started
    }

    // F3 returns true for the dedicated exit; F4 releases one ordinary disable for observation.
    func consumeInitialOwnerFault(
        _ record: RecoveryRecord, appPID: Int32, ownerPID: Int32, helperPID: Int32,
        readProcess: (Int32) throws -> ApplicationAutomationTarget = ApplicationAutomationTarget.read,
        verifyProtection: () throws -> Void
    ) throws -> Bool {
        let observesComplete = policy.initialOwnerCompleteObservation == true
        guard policy.initialOwnerLoss == true || observesComplete else { return false }
        let prefix = observesComplete ? "initial-owner-complete" : "initial-owner-fault"
        let authorizationName = prefix + "-authorized.json"
        try record.validate()
        guard !stopped, record.phase == .applying, record.generation == 1, record.preDisableLayout == nil,
              !record.sourceUnresolved, record.independentGuardVerified == nil, record.externalDisplay == nil,
              let inner = record.internalDisplay, inner.baseline, !inner.applied, inner.pending,
              inner.hardwareIdentity?.bootSession == policy.bootSession,
              appPID > 1, ownerPID > 1, helperPID > 1, appPID != ownerPID, appPID != helperPID, ownerPID != helperPID
        else { throw Failure.rejected }
        let decoder = JSONDecoder()
        func registered(_ role: String, pid: Int32) throws -> ApplicationAutomationTarget {
            let value = try decoder.decode(ApplicationAutomationTarget.self, from: directory.read(role + "-process.json"))
            guard value.pid == pid, value == (try readProcess(pid)) else { throw Failure.rejected }
            return value
        }
        let app = try registered("app", pid: appPID)
        let owner = try registered("owner", pid: ownerPID)
        let helper = try registered("helper", pid: helperPID)
        let initialPermit = try directory.read("initial-authorized.json")
        let authorized = try decoder.decode(UInt64.self, from: initialPermit)
        try directory.requireAbsent("initial-consumed.json")
        try directory.requireAbsent("wake-authorized.json")
        try directory.requireAbsent("wake-consumed.json")
        try directory.requireAbsent(authorizationName)
        try verifyProtection()
        let readyAt = try now()
        guard policy.started <= authorized, authorized <= readyAt, readyAt < policy.deadline,
              try directory.read("policy.json") == policyBytes else { throw Failure.rejected }
        let preparation = try JSONEncoder().encode(InitialOwnerFaultPreparation(
            app: app, owner: owner, helper: helper, applying: record, readyAtNanoseconds: readyAt
        ))
        try publishInitialOwnerEvidence(prefix + "-ready", data: preparation)
        let readyDeadline = readyAt + min(policy.deadline - readyAt, 10_000_000_000)
        let requestBytes = try waitForInitialOwnerAuthorization(
            authorizationName, readyAt: readyAt, deadline: readyDeadline, verifyProtection: verifyProtection
        )
        let request = try decoder.decode(InitialOwnerFaultAuthorization.self, from: requestBytes)
        let at = try now()
        guard request.preparationSHA256 == layoutCloseoutSHA256(preparation),
              readyAt <= request.requestedAtNanoseconds, request.requestedAtNanoseconds <= at,
              at < policy.deadline, at - request.requestedAtNanoseconds < 10_000_000_000,
              try directory.read("policy.json") == policyBytes else { throw Failure.rejected }
        let deadline = observesComplete ? readyDeadline
            : request.requestedAtNanoseconds + min(policy.deadline - request.requestedAtNanoseconds, 10_000_000_000)
        let receipt = InitialOwnerFaultReceipt(
            authorization: request, consumedAtNanoseconds: at, deadlineNanoseconds: deadline
        )
        if !observesComplete {
            try directory.write("stopped", data: Data())
            stopped = true
            try directory.write("initial-owner-fault.json", value: receipt)
        } else {
            try directory.requireAbsent("stopped")
        }
        guard try directory.read("policy.json") == policyBytes,
              try directory.read("initial-authorized.json") == initialPermit,
              try directory.read(prefix + "-ready.json") == preparation,
              try directory.read(authorizationName) == requestBytes,
              try registered("app", pid: appPID) == app, try registered("owner", pid: ownerPID) == owner,
              try registered("helper", pid: helperPID) == helper else { throw Failure.rejected }
        try directory.requireAbsent("initial-consumed.json")
        try directory.requireAbsent("wake-authorized.json")
        try directory.requireAbsent("wake-consumed.json")
        try verifyProtection()
        let after = try now()
        guard after >= at, after < deadline else { throw Failure.rejected }
        if observesComplete {
            try publishInitialOwnerEvidence(prefix + "-released", data: JSONEncoder().encode(receipt))
            try directory.requireAbsent("stopped")
            try verifyProtection()
            let releasedAt = try now()
            guard releasedAt >= after, releasedAt < deadline,
                  try directory.read("policy.json") == policyBytes,
                  try directory.read("initial-authorized.json") == initialPermit,
                  try directory.read(authorizationName) == requestBytes else { throw Failure.rejected }
            lastTime = releasedAt
            completeObservationDeadline = deadline
        }
        return !observesComplete
    }

    private func publishInitialOwnerEvidence(_ name: String, data: Data) throws {
        let staged = "." + name + ".pending"
        try directory.write(staged, data: data)
        guard linkat(directory.descriptor, staged, directory.descriptor, name + ".json", 0) == 0
        else { throw Failure.rejected }
        while fsync(directory.descriptor) != 0 {
            guard errno == EINTR else { throw Failure.rejected }
        }
    }

    private func waitForInitialOwnerAuthorization(
        _ name: String, readyAt: UInt64, deadline: UInt64, verifyProtection: () throws -> Void
    ) throws -> Data {
        while true {
            try directory.requireAbsent("stopped")
            try verifyProtection()
            let at = try now()
            guard at >= readyAt, at < deadline else { throw Failure.rejected }
            var info = stat()
            if fstatat(directory.descriptor, name, &info, AT_SYMLINK_NOFOLLOW) == 0 {
                return try directory.read(name)
            }
            guard errno == ENOENT else { throw Failure.rejected }
            Thread.sleep(forTimeInterval: 0.02)
        }
    }

    func consumeHelperFault(record: RecoveryRecord, helper: ApplicationAutomationTarget,
                            owner: ApplicationAutomationTarget) throws -> Bool {
        guard policy.stableHelperLoss == true else { return false }
        try directory.verify()
        var info = stat()
        if fstatat(directory.descriptor, "helper-fault-request.json", &info, AT_SYMLINK_NOFOLLOW) != 0 {
            guard errno == ENOENT else { throw Failure.rejected }
            return false
        }
        let decoder = JSONDecoder()
        let requestBytes = try directory.read("helper-fault-request.json")
        let request = try decoder.decode(HelperFaultRequest.self, from: requestBytes)
        let helperBytes = try directory.read("helper-process.json")
        let ownerBytes = try directory.read("owner-process.json")
        let registeredHelper = try decoder.decode(ApplicationAutomationTarget.self, from: helperBytes)
        let registeredOwner = try decoder.decode(ApplicationAutomationTarget.self, from: ownerBytes)
        let initial = try decoder.decode(UInt64.self, from: directory.read("initial-consumed.json"))
        _ = try directory.read("stopped")
        try directory.requireAbsent("wake-consumed.json")
        try record.validate()
        let at = try now()
        guard let internalDisplay = record.internalDisplay, record.phase == .owned,
              record.layoutPending, !record.sourceUnresolved, record.externalDisplay == nil,
              record.independentGuardVerified == nil, internalDisplay.baseline, internalDisplay.pending,
              !internalDisplay.applied, internalDisplay.hardwareIdentity?.bootSession == policy.bootSession,
              request.target == helper, helper == registeredHelper, owner == registeredOwner,
              helper.pid > 1, owner.pid > 1, helper.pid != owner.pid,
              helper.startSeconds > 0, owner.startSeconds > 0,
              helper.startMicroseconds < 1_000_000, owner.startMicroseconds < 1_000_000,
              request.session == record.session, request.generation == record.generation,
              initial >= policy.started, request.requestedAtNanoseconds >= initial,
              request.requestedAtNanoseconds <= at, at < policy.deadline,
              at - request.requestedAtNanoseconds < 10_000_000_000,
              try directory.read("policy.json") == policyBytes else { throw Failure.rejected }
        try directory.requireAbsent("helper-fault-decision.json")
        try directory.write(".helper-fault-consumed.pending", value:
            HelperFaultReceipt(request: request, consumedAtNanoseconds: at))
        let after = try now()
        guard after >= at, after < policy.deadline,
              after - request.requestedAtNanoseconds < 10_000_000_000,
              try directory.read("policy.json") == policyBytes,
              try directory.read("helper-fault-request.json") == requestBytes,
              try directory.read("helper-process.json") == helperBytes,
              try directory.read("owner-process.json") == ownerBytes else { throw Failure.rejected }
        _ = try directory.read("stopped")
        try directory.requireAbsent("wake-consumed.json")
        guard linkat(directory.descriptor, ".helper-fault-consumed.pending", directory.descriptor,
                     "helper-fault-decision.json", 0) == 0 else { throw Failure.rejected }
        while fsync(directory.descriptor) != 0 {
            guard errno == EINTR else { throw Failure.rejected }
        }
        try directory.verify()
        let published = try now()
        guard published >= after, published < policy.deadline,
              published - request.requestedAtNanoseconds < 10_000_000_000 else { throw Failure.rejected }
        return true
    }

    func recordHelperFaultOwnerRestoration(
        _ record: RecoveryRecord, exitedHelper: pid_t, status: Int32,
        readOwner: () throws -> ApplicationAutomationTarget = { try ApplicationAutomationTarget.read(pid: getpid()) }
    ) throws {
        guard policy.stableHelperLoss == true, exitedHelper > 1,
              status == Self.helperFaultExitStatus << 8 else { throw Failure.rejected }
        let decoder = JSONDecoder()
        let decisionBytes = try directory.read("helper-fault-decision.json")
        let decision = try decoder.decode(HelperFaultReceipt.self, from: decisionBytes)
        let request = try decoder.decode(HelperFaultRequest.self, from: directory.read("helper-fault-request.json"))
        let helper = try decoder.decode(ApplicationAutomationTarget.self, from: directory.read("helper-process.json"))
        let owner = try decoder.decode(ApplicationAutomationTarget.self, from: directory.read("owner-process.json"))
        let at = try now()
        try record.validate()
        guard owner == (try readOwner()), owner.pid != helper.pid, helper.pid == exitedHelper,
              request == decision.request, request.target == helper,
              request.session == record.session, request.generation == record.generation,
              record.canClear, record.independentGuardVerified == nil, record.externalDisplay == nil,
              let inner = record.internalDisplay, inner.baseline, !inner.applied,
              inner.hardwareIdentity?.bootSession == policy.bootSession,
              policy.started <= request.requestedAtNanoseconds,
              request.requestedAtNanoseconds <= decision.consumedAtNanoseconds,
              decision.consumedAtNanoseconds <= at, at < policy.deadline,
              at - request.requestedAtNanoseconds < 10_000_000_000 else { throw Failure.rejected }
        _ = try directory.read("stopped")
        try directory.requireAbsent("wake-consumed.json")
        let staged = ".helper-fault-owner-restoration.pending"
        try directory.write(staged, value: HelperFaultOwnerRestoration(
            version: 1, owner: owner, decision: decision, record: record, verifiedAtNanoseconds: at
        ))
        guard try directory.read("policy.json") == policyBytes,
              try directory.read("helper-fault-decision.json") == decisionBytes,
              linkat(directory.descriptor, staged, directory.descriptor,
                     "helper-fault-owner-restoration.json", 0) == 0 else { throw Failure.rejected }
        while fsync(directory.descriptor) != 0 {
            guard errno == EINTR else { throw Failure.rejected }
        }
        try directory.verify()
    }

    func registerProcess(role: String, pid: Int32,
                         read: (Int32) throws -> ApplicationAutomationTarget = ApplicationAutomationTarget.read) throws {
        guard ["app", "owner", "helper"].contains(role) else { throw Failure.rejected }
        try directory.requireAbsent("stopped")
        let identity = try read(pid)
        let staged = "." + role + "-process.pending"
        try directory.write(staged, value: identity)
        guard try read(pid) == identity else { throw Failure.rejected }
        try directory.verify()
        // Publish complete bytes without replacing another registration; retain the consumed staging file.
        guard linkat(directory.descriptor, staged, directory.descriptor, role + "-process.json", 0) == 0 else {
            throw Failure.rejected
        }
        while fsync(directory.descriptor) != 0 {
            guard errno == EINTR else { throw Failure.rejected }
        }
        try directory.verify()
    }

    // Called only after the App's independent verifier, worker/helper exit, channel drain and record clear.
    func recordRestoration(_ record: RecoveryRecord, expectation: InternalApplicationExpectation) throws {
        try expectation.validate()
        guard expectation.matchesRestoredRecord(record), record.independentGuardVerified == true,
              try directory.read("policy.json") == policyBytes else { throw Failure.rejected }
        let app = try ApplicationAutomationTarget.read(pid: getpid())
        guard try JSONDecoder().decode(ApplicationAutomationTarget.self,
                                        from: directory.read("app-process.json")) == app else { throw Failure.rejected }
        let receipt = RestorationReceipt(version: 1, app: app, verifiedAtNanoseconds: try now(),
                                         expectation: expectation, record: record)
        guard receipt.verifiedAtNanoseconds >= policy.started else { throw Failure.rejected }
        try directory.write(".restoration.pending", value: receipt)
        try directory.verify()
        guard linkat(directory.descriptor, ".restoration.pending", directory.descriptor, "restoration.json", 0) == 0 else {
            throw Failure.rejected
        }
        while fsync(directory.descriptor) != 0 {
            guard errno == EINTR else { throw Failure.rejected }
        }
        try directory.verify()
    }

    // O_EXCL plus fsync consumes before any display write; a failed attempt never gets its slot back.
    func consume(wakeAt: UInt64?, configurationReadyAt: UInt64? = nil) throws {
        do {
            guard policy.initialOwnerLoss != true, !stopped,
                  policy.initialOwnerCompleteObservation != true || completeObservationDeadline != nil,
                  try directory.read("policy.json") == policyBytes else { throw Failure.rejected }
            try directory.requireAbsent("stopped")
            let deadline = completeObservationDeadline ?? policy.deadline
            let at = try now()
            guard at >= lastTime, at < deadline else { throw Failure.rejected }
            lastTime = at
            let name: String
            let windowStart: UInt64?
            if let firstAttempt {
                guard policy.exitOnly != true else { throw Failure.rejected }
                guard let wakeAt, wakeAt > firstAttempt, wakeAt <= at else { throw Failure.rejected }
                if let configurationReadyAt {
                    guard policy.normalWakeReadiness == true, configurationReadyAt >= wakeAt,
                          configurationReadyAt <= at else { throw Failure.rejected }
                }
                let start = configurationReadyAt ?? wakeAt
                guard at - start < 10_000_000_000 else { throw Failure.rejected }
                windowStart = start
                name = "wake-consumed.json"
            } else {
                guard wakeAt == nil, configurationReadyAt == nil else { throw Failure.rejected }
                windowStart = nil
                name = "initial-consumed.json"
            }
            let permitName = firstAttempt == nil ? "initial-authorized.json" : "wake-authorized.json"
            let authorizedAt = try JSONDecoder().decode(UInt64.self, from: directory.read(permitName))
            guard authorizedAt >= policy.started, authorizedAt <= at,
                  windowStart.map({ $0 >= authorizedAt }) ?? true else { throw Failure.rejected }
            try directory.write(name, value: at)
            // A slow durable write cannot extend the original window.
            let after = try now()
            guard after >= at, after < deadline,
                  windowStart.map({ after - $0 < 10_000_000_000 }) ?? true else { throw Failure.rejected }
            try directory.requireAbsent("stopped")
            guard try directory.read("policy.json") == policyBytes else { throw Failure.rejected }
            lastTime = after
            if firstAttempt == nil { firstAttempt = at }
        } catch {
            stopped = true
            try? directory.write("stopped", data: Data())
            throw error
        }
    }
}
