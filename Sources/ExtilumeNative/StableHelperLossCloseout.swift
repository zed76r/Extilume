import Darwin
import ExtilumeCore
import Foundation

struct StableHelperLossCloseoutAuthorization: Codable {
    let scope: String
    let approved: Bool
    let authorizedAtNanoseconds: UInt64
    let candidate: UUID
    let manifestSHA256: String
    let resultSHA256: String
    let ownerProofSHA256: String
    let appRegistrationSHA256: String
    let recordSHA256: String
    let expectedCSHA256: String
}

private struct StableHelperLossManifest: Decodable {
    let version: Int
    let scope: String
    let candidate: UUID
    let budgetDirectory: String
    let files: [String: String]
}

private struct StableHelperLossResult: Decodable {
    let scope: String
    let faultObservationVerified: Bool
    let faultSoftwareRestorationVerified: Bool
    let faultPhysicalEndpointVerified: Bool
    let confirmationOutcome: String
    let confirmationPresentedAtNs: UInt64
    let confirmationAtNs: UInt64
    let confirmedReadbackUpperNs: UInt64
    let nativeDisableObserved: Int
    let stopReason: String?
}

private struct StableHelperLossCloseoutReceipt: Codable {
    let candidate: UUID
    let recordSHA256: String
    let recordAbsent: Bool
    let completedAtNanoseconds: UInt64
}

func verifyStableHelperLossClearanceReceipt(bundle: URL, candidate: UUID) throws {
    let evidence = try LayoutCloseoutDirectory(bundle.path)
    let receipt = try JSONDecoder().decode(StableHelperLossCloseoutReceipt.self,
        from: evidence.read("helper-loss-closeout-complete.json"))
    guard receipt.candidate == candidate, receipt.recordAbsent,
          try layoutCloseoutSHA256(evidence.read("helper-loss-closeout-record.backup.json")) == receipt.recordSHA256
    else { throw LayoutCloseoutError.observation }
}

func closeStableHelperLossRecord(
    bundle: LayoutCloseoutDirectory,
    executableSHA256: String,
    now: () throws -> UInt64 = ContinuousClock.nanoseconds,
    boot: () throws -> UUID = currentBootSession,
    checkProcesses: (ApplicationAutomationTarget, ApplicationAutomationTarget, ApplicationAutomationTarget, String) throws -> Void,
    readSnapshot: () throws -> Snapshot = freshSnapshot,
    readInternal: (UUID, UInt32, InternalDisplayHardwareIdentity, UInt64) throws -> InternalDisplayState = {
        try freshInternalDisplay(identity: $0, numericIDHint: $1, hardwareIdentity: $2,
                                 trace: { _ in }, deadlineNanoseconds: $3)
    }
) throws {
    let decoder = JSONDecoder()
    let requestName = "helper-loss-closeout.authorized.json"
    let requestBytes = try bundle.read(requestName)
    let request = try decoder.decode(StableHelperLossCloseoutAuthorization.self, from: requestBytes)
    let started = try now()
    let (deadline, overflow) = request.authorizedAtNanoseconds.addingReportingOverflow(30_000_000_000)
    guard request.approved, request.scope == "stable-helper-loss-record-closeout-v1", !overflow,
          request.authorizedAtNanoseconds <= started, started < deadline else { throw LayoutCloseoutError.authorization }

    let manifestBytes = try bundle.read("manifest.json")
    let manifest = try decoder.decode(StableHelperLossManifest.self, from: manifestBytes)
    guard manifest.version == 1, manifest.scope == "stable-helper-loss-single-batch-v1",
          manifest.candidate == request.candidate, layoutCloseoutSHA256(manifestBytes) == request.manifestSHA256,
          manifest.files["bin/extilume-probe"] == executableSHA256 else { throw LayoutCloseoutError.authorization }
    let resultBytes = try bundle.read("result.json")
    let result = try decoder.decode(StableHelperLossResult.self, from: resultBytes)
    guard result.scope == manifest.scope, result.faultObservationVerified, result.faultSoftwareRestorationVerified,
          result.faultPhysicalEndpointVerified, result.nativeDisableObserved == 1, result.stopReason == nil,
          layoutCloseoutSHA256(resultBytes) == request.resultSHA256 else { throw LayoutCloseoutError.observation }
    let appRelativePath = "Extilume.app/Contents/MacOS/Extilume"
    let appURL = bundle.url.appendingPathComponent(appRelativePath)
    guard try layoutCloseoutSHA256(Data(contentsOf: appURL)) == manifest.files[appRelativePath] else {
        throw LayoutCloseoutError.authorization
    }
    let snapshotBytes = try bundle.read("helper-loss-final-2.json")
    let expected = try decoder.decode(Snapshot.self, from: snapshotBytes)
    let evidence = try LayoutCloseoutDirectory(URL(fileURLWithPath: manifest.budgetDirectory)
        .appendingPathComponent(manifest.candidate.uuidString.lowercased() + ".native", isDirectory: true).path)
    let policyBytes = try evidence.read("policy.json")
    let policy = try decoder.decode(InternalDisableBatchBudget.Policy.self, from: policyBytes)
    let proofName = "helper-fault-owner-restoration.json"
    let proofFile = try evidence.readBound(proofName)
    let proof = try decoder.decode(InternalDisableBatchBudget.HelperFaultOwnerRestoration.self, from: proofFile.bytes)
    let decision = try evidence.read("helper-fault-decision.json")
    let fault = try decoder.decode(InternalDisableBatchBudget.HelperFaultReceipt.self, from: decision)
    let helper = try decoder.decode(ApplicationAutomationTarget.self, from: evidence.read("helper-process.json"))
    let owner = try decoder.decode(ApplicationAutomationTarget.self, from: evidence.read("owner-process.json"))
    let appFile = try evidence.readBound("app-process.json")
    let app = try decoder.decode(ApplicationAutomationTarget.self, from: appFile.bytes)
    let (readback, readbackOverflow) = fault.request.requestedAtNanoseconds.addingReportingOverflow(result.confirmedReadbackUpperNs)
    guard proof.version == 1, policy.stableHelperLoss == true, policy.exitOnly == true,
          policy.normalWakeReadiness != true, policy.bootSession == (try boot()),
          Set([helper.pid, owner.pid, app.pid]).count == 3, proof.owner == owner, fault.request.target == helper,
          proof.decision.request == fault.request, proof.decision.consumedAtNanoseconds == fault.consumedAtNanoseconds,
          policy.started <= fault.request.requestedAtNanoseconds,
          fault.request.requestedAtNanoseconds <= fault.consumedAtNanoseconds,
          fault.consumedAtNanoseconds <= proof.verifiedAtNanoseconds, proof.verifiedAtNanoseconds < policy.deadline,
          result.confirmationOutcome == "confirmed",
          proof.verifiedAtNanoseconds <= result.confirmationPresentedAtNs,
          result.confirmationPresentedAtNs < result.confirmationAtNs,
          result.confirmedReadbackUpperNs < 10_000_000_000,
          !readbackOverflow, result.confirmationAtNs <= readback, readback < policy.deadline,
          readback <= request.authorizedAtNanoseconds,
          fault.request.session == proof.record.session, fault.request.generation == proof.record.generation,
          layoutCloseoutSHA256(proofFile.bytes) == request.ownerProofSHA256,
          layoutCloseoutSHA256(appFile.bytes) == request.appRegistrationSHA256,
          layoutCloseoutSHA256(snapshotBytes) == request.expectedCSHA256 else { throw LayoutCloseoutError.observation }
    let expectation = try InternalApplicationExpectation(record: proof.record)
    guard expectation.matchesRestoredRecord(proof.record), proof.record.independentGuardVerified == nil,
          proof.record.externalDisplay == nil,
          let hardware = expectation.hardware, hardware.bootSession == policy.bootSession,
          try expected.layout() == expectation.baseline, expected.displays.count == 2,
          expected.displays.allSatisfy({ $0.isOnline && $0.isActive && !$0.isMirrored }),
          expected.displays.contains(where: {
              if case .physical = $0.identity { return !$0.isMain }
              return false
          }),
          let inner = expected.displays.first(where: { $0.identity == .builtIn && $0.isMain }),
          inner.identityUUID == expectation.internalIdentity else { throw LayoutCloseoutError.observation }

    let stateDirectory = try LayoutCloseoutDirectory(bundle.url.appendingPathComponent("state").path)
    let records = try LayoutCloseoutDirectory(stateDirectory.url.appendingPathComponent("internal-session").path)
    let recordFile = try records.readBound("recovery-record.json")
    let (device, inode) = try recordDirectoryIdentity(records)
    let store = try RecoveryStore(directory: records.url)
    try store.acquireExclusiveOwnership()
    try store.verifyDirectoryIdentity(device: device, inode: inode)

    func checkpoint() throws {
        let time = try now()
        guard started <= time, time < deadline, try boot() == policy.bootSession,
              try bundle.read(requestName) == requestBytes, try bundle.read("result.json") == resultBytes,
              try evidence.read("policy.json") == policyBytes, try evidence.read("helper-fault-decision.json") == decision
              else { throw LayoutCloseoutError.environment }
        let published = try evidence.readBound(proofName)
        let staged = try evidence.readBound(".helper-fault-owner-restoration.pending")
        guard published.device == proofFile.device, published.inode == proofFile.inode, published.bytes == proofFile.bytes,
              staged.device == published.device, staged.inode == published.inode else { throw LayoutCloseoutError.storage }
        let registeredApp = try evidence.readBound("app-process.json")
        let stagedApp = try evidence.readBound(".app-process.pending")
        guard registeredApp.device == appFile.device, registeredApp.inode == appFile.inode,
              registeredApp.bytes == appFile.bytes, stagedApp.device == appFile.device, stagedApp.inode == appFile.inode else {
            throw LayoutCloseoutError.storage
        }
        guard try evidence.read("stopped").isEmpty else { throw LayoutCloseoutError.observation }
        try evidence.requireAbsent("wake-consumed.json")
        try stateDirectory.verify()
        try records.verify()
        try checkProcesses(app, owner, helper, appURL.path)
    }

    func readExpectedC() throws {
        let actual = try readSnapshot()
        guard actual.displays.sorted(by: { $0.id < $1.id }) == expected.displays.sorted(by: { $0.id < $1.id }) else {
            throw LayoutCloseoutError.observation
        }
    }

    try checkpoint()
    guard layoutCloseoutSHA256(recordFile.bytes) == request.recordSHA256,
          let stored = try store.loadWithOriginalBytes(), stored.bytes == recordFile.bytes, stored.record == proof.record
          else { throw LayoutCloseoutError.observation }
    try bundle.requireAbsent("helper-loss-closeout-complete.json")
    try bundle.write("helper-loss-closeout-attempt.json", data: requestBytes)
    try readExpectedC()
    let internalState = try readInternal(expectation.internalIdentity, inner.id, hardware, deadline)
    guard internalState.id == inner.id, internalState.matches(identity: expectation.internalIdentity, hardwareIdentity: hardware),
          internalState.isEnabled else { throw LayoutCloseoutError.observation }
    let backupName = "helper-loss-closeout-record.backup.json"
    try bundle.write(backupName, data: recordFile.bytes)
    let backup = try bundle.readBound(backupName)
    func verifyBackup() throws {
        let current = try bundle.readBound(backupName)
        guard current.device == backup.device, current.inode == backup.inode, current.bytes == recordFile.bytes else {
            throw LayoutCloseoutError.storage
        }
    }
    try checkpoint()
    try readExpectedC()
    try verifyBackup()
    let original = try records.readBound("recovery-record.json")
    guard original.device == recordFile.device, original.inode == recordFile.inode, original.bytes == recordFile.bytes,
          try store.loadWithOriginalBytes()?.bytes == recordFile.bytes, try now() < deadline else {
        throw LayoutCloseoutError.storage
    }
    try store.clear()
    guard try store.load() == nil else { throw LayoutCloseoutError.storage }
    try checkpoint()
    try verifyBackup()
    let completed = try now()
    guard started <= completed, completed < deadline else { throw LayoutCloseoutError.environment }
    try bundle.write("helper-loss-closeout-complete.json", value: StableHelperLossCloseoutReceipt(
        candidate: request.candidate, recordSHA256: request.recordSHA256,
        recordAbsent: true, completedAtNanoseconds: completed
    ))
}

private func recordDirectoryIdentity(_ directory: LayoutCloseoutDirectory) throws -> (Int64, UInt64) {
    var info = stat()
    guard fstat(directory.descriptor, &info) == 0 else { throw LayoutCloseoutError.storage }
    return (Int64(info.st_dev), info.st_ino)
}

func runStableHelperLossCloseout(requestPath: String) throws {
    guard requestPath.hasPrefix("/"), let executable = Bundle.main.executableURL else { throw LayoutCloseoutError.authorization }
    let bundle = try LayoutCloseoutDirectory(executable.deletingLastPathComponent().deletingLastPathComponent().path)
    guard executable.lastPathComponent == "extilume-probe", executable.deletingLastPathComponent().lastPathComponent == "bin",
          requestPath == bundle.url.appendingPathComponent("helper-loss-closeout.authorized.json").path else {
        throw LayoutCloseoutError.authorization
    }
    try closeStableHelperLossRecord(bundle: bundle, executableSHA256: layoutCloseoutSHA256(Data(contentsOf: executable)),
        checkProcesses: { app, owner, helper, appPath in
            guard try ApplicationAutomationTarget.read(pid: app.pid) == app,
                  layoutCloseoutProcessHasExited(owner.pid), layoutCloseoutProcessHasExited(helper.pid) else {
                throw LayoutCloseoutError.controllerPresent
            }
            var observedApp = false
            try checkLayoutCloseoutProcesses(allowController: { pid, image in
                let matches = pid == app.pid && image == appPath
                    && (try? ApplicationAutomationTarget.read(pid: pid)) == app
                if matches { observedApp = true }
                return matches
            })
            guard observedApp else { throw LayoutCloseoutError.controllerPresent }
        })
}
