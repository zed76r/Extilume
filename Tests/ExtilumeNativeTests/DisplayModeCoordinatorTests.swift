import Foundation
import XCTest
import ExtilumeCore
@testable import ExtilumeNative

@MainActor
final class DisplayModeCoordinatorTests: XCTestCase {
    private final class Preferences: DisplayModePreferenceStoring {
        var selectedMode: DisplayApplicationMode?
        var externalHandoffRequested = false
        var failHandoffSave = false
        func select(_ mode: DisplayApplicationMode) throws { selectedMode = mode }
        func setExternalHandoffRequested(_ requested: Bool) throws {
            if failHandoffSave { throw RecoveryStoreError.ioFailure }
            externalHandoffRequested = requested
        }
    }

    @MainActor private final class Session: PrimaryApplicationControlling, ExternalConnectionRecoveryControlling {
        var handler: (@Sendable (PrimarySessionStatus) -> Void)?
        var quitCompletion: (@Sendable (Bool) -> Void)?
        var starts = 0
        var recoveries = 0
        var confirmations = 0
        var retries = 0
        var recoveryOnly = false
        var onRecover: (() -> Void)?
        var connectionPreparation: (@Sendable (Result<ExternalConnectionRecoveryConfirmation?, Error>) -> Void)?
        var confirmedRecoveries = 0
        func prepareConnectionRecovery(completion: @escaping @Sendable (Result<ExternalConnectionRecoveryConfirmation?, Error>) -> Void) {
            connectionPreparation = completion
        }
        func recoverAfterConfirmingConnection(_ confirmation: ExternalConnectionRecoveryConfirmation) {
            confirmedRecoveries += 1
        }
        func startApplication(registerEvents: Bool, recoveryOnly: Bool,
                              onStatus: @escaping @Sendable (PrimarySessionStatus) -> Void) {
            starts += 1
            self.recoveryOnly = recoveryOnly
            handler = onStatus
        }
        func retryApplication() { retries += 1 }
        func recoverApplication() { recoveries += 1; onRecover?() }
        func confirmCurrentConfiguration() { confirmations += 1 }
        func quitApplication(completion: @escaping @Sendable (Bool) -> Void) { quitCompletion = completion }
    }

    private func directory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                               attributes: [.posixPermissions: 0o700])
        return directory
    }

    func testConnectionConfirmationForwardsOnlyOnceToPreparedOwner() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        try saveExternalRecord(root)
        let preferences = Preferences()
        preferences.externalHandoffRequested = true
        let session = Session()
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences,
            availableModes: [.externalPrimary, .internalOnly]) { _, _, _ in session }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        session.handler?(.applied)
        await drain()
        let record = try XCTUnwrap(RecoveryStore(directory: root).load())
        let token = ExternalConnectionRecoveryConfirmation(record: record)
        let ready = expectation(description: "connection request forwarded")
        coordinator.prepareConnectionRecovery { received in
            XCTAssertTrue((try? received.get()) === token)
            ready.fulfill()
        }
        session.connectionPreparation?(.success(token))
        await fulfillment(of: [ready], timeout: 2)
        XCTAssertTrue(preferences.externalHandoffRequested)
        coordinator.recoverAfterConfirmingConnection(token)
        XCTAssertEqual(session.confirmedRecoveries, 1)
        XCTAssertFalse(preferences.externalHandoffRequested)
        session.handler?(.manualConfiguration)
        await drain()
        coordinator.recoverAfterConfirmingConnection(token)
        XCTAssertEqual(session.confirmedRecoveries, 1)
    }

    private func drain() async {
        for _ in 0..<4 { await Task.yield() }
        try? await Task.sleep(for: .milliseconds(10))
    }

    func testFirstLaunchAndSavedOnlyExternalWaitForExplicitAction() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let preferences = Preferences()
        var calls = 0
        var coordinator: DisplayModeCoordinator? = try DisplayModeCoordinator(directory: root, preferences: preferences) { _, _, _ in
            calls += 1
            return Session()
        }
        coordinator?.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        XCTAssertNil(coordinator?.selectedMode)
        XCTAssertEqual(calls, 0)
        coordinator = nil
        preferences.selectedMode = .externalOnly
        let restored = try DisplayModeCoordinator(directory: root, preferences: preferences) { _, _, _ in
            calls += 1
            return Session()
        }
        restored.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        XCTAssertEqual(restored.selectedMode, .externalOnly)
        XCTAssertTrue(restored.requiresExplicitActivation)
        XCTAssertEqual(calls, 0)
        restored.selectMode(.externalOnly)
        XCTAssertFalse(restored.requiresExplicitActivation)
        XCTAssertEqual(calls, 1)
    }

    func testExternalHandoffIsAvailableByDefaultAndRequiresSelection() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let preferences = Preferences()
        var calls = 0
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences) { _, _, _ in
            calls += 1
            return Session()
        }

        XCTAssertEqual(coordinator.availableModes, [.externalPrimary, .externalOnly, .internalOnly])
        let application = MenuBarApplicationDelegate(controllerFactory: { coordinator }, lidIsOpen: { true })
        application.startSession()
        let action = try XCTUnwrap(application.menu.item(withTitle: "停用外接屏"))
        XCTAssertFalse(action.isHidden)
        XCTAssertTrue(action.isEnabled)
        XCTAssertNil(coordinator.selectedMode)
        XCTAssertFalse(preferences.externalHandoffRequested)
        XCTAssertEqual(calls, 0)
        coordinator.selectMode(.internalOnly)
        XCTAssertEqual(coordinator.selectedMode, .internalOnly)
        XCTAssertTrue(preferences.externalHandoffRequested)
        XCTAssertEqual(calls, 1)
    }

    func testSavedHandoffResumesAfterCoordinatorRecreation() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let name = "ExtilumePreferenceTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        let preferences = DisplayModePreferences(defaults: defaults)
        try preferences.select(.internalOnly)
        try preferences.setExternalHandoffRequested(true)
        let external = Session()
        var target: URL?
        let coordinator = try DisplayModeCoordinator(
            directory: root,
            preferences: DisplayModePreferences(defaults: defaults),
            availableModes: [.externalPrimary, .externalOnly, .internalOnly]
        ) { mode, directory, store in
            XCTAssertEqual(mode, .internalOnly)
            target = directory
            XCTAssertNotNil(store)
            return external
        }

        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        XCTAssertFalse(coordinator.requiresExplicitActivation)
        XCTAssertEqual(external.starts, 1)
        XCTAssertFalse(external.recoveryOnly)
        XCTAssertEqual(target, root)
    }

    func testSettledExternalRecordRetiresBeforeStartupEvenWithSavedHandoff() throws {
        for requested in [false, true] {
            let root = try directory()
            defer { try? FileManager.default.removeItem(at: root) }
            try saveExternalRecord(root, settled: true)
            let previous = try XCTUnwrap(RecoveryStore(directory: root).load())
            XCTAssertTrue(previous.canClear)
            XCTAssertNotNil(previous.externalDisplay?.identity.bootSession)
            let preferences = Preferences()
            preferences.selectedMode = .internalOnly
            preferences.externalHandoffRequested = requested
            var creations = 0
            let statuses = StatusValues()
            let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences,
                availableModes: [.externalPrimary, .internalOnly]) { _, _, _ in
                creations += 1
                return Session()
            }

            coordinator.startApplication(registerEvents: false, recoveryOnly: false) { statuses.append($0) }
            XCTAssertNil(try RecoveryStore(directory: root).load())
            XCTAssertFalse(preferences.externalHandoffRequested)
            XCTAssertTrue(coordinator.requiresExplicitActivation)
            XCTAssertEqual(creations, 0)
            XCTAssertEqual(statuses.last, .waiting)
        }
    }

    func testSettledMixedResponsibilitiesRetainConflictProtection() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        try saveExternalRecord(root, settled: true, mixed: true)
        let previous = try XCTUnwrap(RecoveryStore(directory: root).load())
        XCTAssertTrue(previous.canClear)
        XCTAssertNotNil(previous.internalDisplay)
        XCTAssertNotNil(previous.externalDisplay)
        let preferences = Preferences()
        preferences.selectedMode = .internalOnly
        preferences.externalHandoffRequested = true
        let statuses = StatusValues()
        var creations = 0
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences) { _, _, _ in
            creations += 1
            return Session()
        }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { statuses.append($0) }
        XCTAssertEqual(try RecoveryStore(directory: root).load(), previous)
        XCTAssertTrue(preferences.externalHandoffRequested)
        XCTAssertEqual(statuses.last, .recoveryIncomplete)
        XCTAssertEqual(creations, 0)
    }

    func testUnsettledExternalRecordsStillStartRecovery() throws {
        for unresolved in [false, true] {
            let root = try directory()
            defer { try? FileManager.default.removeItem(at: root) }
            try saveExternalRecord(root, unresolved: unresolved)
            let previous = try XCTUnwrap(RecoveryStore(directory: root).load())
            XCTAssertFalse(previous.canClear)
            XCTAssertEqual(previous.sourceUnresolved, unresolved)
            let session = Session()
            var modes: [DisplayApplicationMode] = []
            let coordinator = try DisplayModeCoordinator(directory: root, preferences: Preferences()) { mode, _, _ in
                modes.append(mode)
                return session
            }
            coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
            XCTAssertEqual(modes, [.internalOnly])
            XCTAssertTrue(session.recoveryOnly)
            XCTAssertEqual(try RecoveryStore(directory: root).load(), previous)
        }
    }

    func testSettledExternalRecordSurvivesPreferenceSaveFailure() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        try saveExternalRecord(root, settled: true)
        let previous = try XCTUnwrap(RecoveryStore(directory: root).load())
        let preferences = Preferences()
        preferences.externalHandoffRequested = true
        preferences.failHandoffSave = true
        var creations = 0
        XCTAssertThrowsError(try DisplayModeCoordinator(directory: root, preferences: preferences) { _, _, _ in
            creations += 1
            return Session()
        })
        XCTAssertEqual(try RecoveryStore(directory: root).load(), previous)
        XCTAssertTrue(preferences.externalHandoffRequested)
        XCTAssertEqual(creations, 0)
    }

    func testExistingExternalRootResponsibilityOverridesOnlyInMemoryModeForRecovery() async throws {
        for savedMode in [Optional<DisplayApplicationMode>.none, .some(.externalPrimary)] {
            let root = try directory()
            defer { try? FileManager.default.removeItem(at: root) }
            try saveExternalRecord(root)
            let preferences = Preferences()
            preferences.selectedMode = savedMode
            let external = Session()
            var modes: [DisplayApplicationMode] = []
            var target: URL?
            let statuses = StatusValues()
            let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences) { mode, directory, store in
                modes.append(mode)
                target = directory
                XCTAssertNotNil(store)
                return external
            }

            coordinator.startApplication(registerEvents: false, recoveryOnly: false) { statuses.append($0) }
            external.handler?(.applied)
            await drain()

            XCTAssertEqual(coordinator.availableModes, [.externalPrimary, .externalOnly, .internalOnly])
            XCTAssertEqual(modes, [.internalOnly])
            XCTAssertEqual(target, root)
            XCTAssertEqual(external.starts, 1)
            XCTAssertTrue(external.recoveryOnly)
            XCTAssertEqual(coordinator.selectedMode, .internalOnly)
            XCTAssertFalse(coordinator.requiresExplicitActivation)
            XCTAssertEqual(preferences.selectedMode, savedMode)
            XCTAssertEqual(statuses.last, .applied)

            coordinator.restoreForConfiguration()
            XCTAssertEqual(external.recoveries, 1)
        }
    }

    func testSwitchWaitsForRecoveryAndIgnoresLateOldStatus() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let preferences = Preferences()
        let primary = Session()
        let internalSession = Session()
        var modes: [DisplayApplicationMode] = []
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences) { mode, _, store in
            modes.append(mode)
            XCTAssertEqual(store != nil, mode == .externalPrimary)
            return mode == .externalPrimary ? primary : internalSession
        }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        coordinator.selectMode(.externalPrimary)
        primary.handler?(.applied)
        await drain()
        let timing = SwitchTimingRecorder()
        let rejected = SwitchTimingRecorder()
        timing.record { coordinator.selectMode(.externalOnly) }
        rejected.record { coordinator.selectMode(.externalPrimary) }
        XCTAssertEqual(rejected.stages, ["rejected"])
        XCTAssertFalse(timing.stages.contains("applied_published"))
        XCTAssertEqual(modes, [.externalPrimary])
        primary.handler?(.applied)
        primary.quitCompletion?(true)
        await drain()
        XCTAssertEqual(modes, [.externalPrimary, .externalOnly])
        XCTAssertEqual(internalSession.starts, 1)
        XCTAssertEqual(timing.stages, ["external_only_accepted", "handoff_started", "applying_published",
                                       "old_mode_restored", "handoff_finished", "applying_published"])
        primary.handler?(.quitFailed)
        internalSession.handler?(.wakeRecovery)
        await drain()
        coordinator.selectMode(.externalOnly)
        coordinator.selectMode(.externalPrimary)
        coordinator.restoreForConfiguration()
        XCTAssertEqual(coordinator.selectedMode, .externalOnly)
        XCTAssertNil(internalSession.quitCompletion)
        XCTAssertEqual(internalSession.recoveries, 0)
        internalSession.handler?(.applied)
        await drain()
        coordinator.restoreForConfiguration()
        coordinator.restoreForConfiguration()
        XCTAssertEqual(internalSession.recoveries, 1)
        internalSession.handler?(.manualConfiguration)
        await drain()
        coordinator.confirmCurrentConfiguration()
        XCTAssertEqual(internalSession.confirmations, 1)
    }

    func testInternalOnlySwitchWaitsForOldOwnerAndIgnoresLateStatus() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let preferences = Preferences()
        let primary = Session()
        let external = Session()
        var modes: [DisplayApplicationMode] = []
        let statuses = StatusValues()
        let coordinator = try DisplayModeCoordinator(
            directory: root,
            preferences: preferences,
            availableModes: [.externalPrimary, .externalOnly, .internalOnly]
        ) { mode, directory, store in
            modes.append(mode)
            XCTAssertEqual(directory, root)
            XCTAssertNotNil(store)
            return mode == .externalPrimary ? primary : external
        }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { statuses.append($0) }
        coordinator.selectMode(.externalPrimary)
        primary.handler?(.applied)
        await drain()

        coordinator.selectMode(.internalOnly)
        coordinator.selectMode(.externalPrimary)
        XCTAssertEqual(modes, [.externalPrimary])
        XCTAssertEqual(coordinator.selectedMode, .internalOnly)
        XCTAssertTrue(preferences.externalHandoffRequested)

        primary.handler?(.applicationFailedRestored)
        primary.quitCompletion?(true)
        await drain()
        XCTAssertEqual(modes, [.externalPrimary, .internalOnly])
        XCTAssertEqual(external.starts, 1)
        XCTAssertFalse(external.recoveryOnly)
        external.handler?(.applied)
        await drain()
        coordinator.selectMode(.internalOnly)
        XCTAssertEqual(external.retries, 0)
        primary.handler?(.quitFailed)
        await drain()
        XCTAssertEqual(statuses.last, .applied)
    }

    func testInternalOnlyRestoreClearsHandoffIntentBeforeDispatch() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let preferences = Preferences()
        let external = Session()
        external.onRecover = { XCTAssertFalse(preferences.externalHandoffRequested) }
        let coordinator = try DisplayModeCoordinator(
            directory: root,
            preferences: preferences,
            availableModes: [.externalPrimary, .externalOnly, .internalOnly]
        ) { _, _, _ in external }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        coordinator.selectMode(.internalOnly)
        external.handler?(.applied)
        await drain()

        coordinator.selectMode(.internalOnly)
        XCTAssertEqual(external.retries, 0)
        coordinator.restoreForConfiguration()

        XCTAssertFalse(preferences.externalHandoffRequested)
        XCTAssertEqual(external.recoveries, 1)
    }

    func testInternalOnlyQuitFailureKeepsExternalRecoveryResponsibility() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        try saveExternalRecord(root)
        let preferences = Preferences()
        preferences.selectedMode = .internalOnly
        preferences.externalHandoffRequested = true
        let external = Session()
        let coordinator = try DisplayModeCoordinator(
            directory: root,
            preferences: preferences,
            availableModes: [.externalPrimary, .externalOnly, .internalOnly]
        ) { _, _, _ in external }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        external.handler?(.applied)
        await drain()

        let quit = expectation(description: "Failed restore must report failure")
        coordinator.quitApplication { success in
            XCTAssertFalse(success)
            quit.fulfill()
        }
        XCTAssertFalse(preferences.externalHandoffRequested)
        external.quitCompletion?(false)
        await fulfillment(of: [quit], timeout: 1)

        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent("recovery-record.json").path))
    }

    func testExternalOnlySelectionWaitsForExternalOwnerRestoration() async throws {
        for restored in [false, true] {
            let root = try directory()
            defer { try? FileManager.default.removeItem(at: root) }
            let preferences = Preferences()
            let external = Session()
            var modes: [DisplayApplicationMode] = []
            let statuses = StatusValues()
            let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences,
                availableModes: [.externalPrimary, .externalOnly, .internalOnly]) { mode, _, _ in
                modes.append(mode)
                return external
            }
            coordinator.startApplication(registerEvents: false, recoveryOnly: false) { statuses.append($0) }
            coordinator.selectMode(.internalOnly)
            external.handler?(.applied)
            await drain()

            coordinator.selectMode(.externalOnly)
            XCTAssertEqual(modes, [.internalOnly])
            XCTAssertTrue(coordinator.hasExternalRecoveryOwner)
            XCTAssertFalse(preferences.externalHandoffRequested)
            let finishRestore = try XCTUnwrap(external.quitCompletion)
            finishRestore(restored)
            await drain()

            if restored {
                XCTAssertFalse(coordinator.hasExternalRecoveryOwner)
                XCTAssertEqual(modes, [.internalOnly, .externalOnly])
                XCTAssertEqual(statuses.last, .applying)
            } else {
                XCTAssertEqual(modes, [.internalOnly], "Unfinished restoration must block the next mode")
                XCTAssertEqual(statuses.last, .recoveryIncomplete)
                external.handler?(.quitFailed)
                await drain()
                XCTAssertEqual(statuses.last, .recoveryIncomplete, "A late mode-handoff failure is not an application quit")
                coordinator.recoverApplication()
                XCTAssertEqual(external.recoveries, 1)
                external.handler?(.manualConfiguration)
                await drain()
                let quit = expectation(description: "A real quit remains a quit after mode recovery")
                coordinator.quitApplication { success in
                    XCTAssertFalse(success)
                    quit.fulfill()
                }
                external.quitCompletion?(false)
                await fulfillment(of: [quit], timeout: 1)
                external.handler?(.quitFailed)
                await drain()
                XCTAssertEqual(statuses.last, .quitFailed)
            }
        }
    }

    func testFailedRecoveryRetainsOwnerUntilRestoredThenAllowsExplicitRetry() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let preferences = Preferences()
        let internalSession = Session()
        var calls = 0
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences) { _, _, _ in
            calls += 1
            return internalSession
        }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        coordinator.selectMode(.externalOnly)
        internalSession.handler?(.applied)
        await drain()
        coordinator.selectMode(.externalPrimary)
        internalSession.quitCompletion?(false)
        await drain()
        XCTAssertEqual(calls, 1)
        coordinator.selectMode(.externalOnly)
        XCTAssertEqual(calls, 1)
        coordinator.recoverApplication()
        XCTAssertEqual(internalSession.recoveries, 1)
        internalSession.handler?(.applicationFailedRestored)
        await drain()
        coordinator.selectMode(.externalOnly)
        XCTAssertEqual(calls, 1)
        internalSession.quitCompletion?(true)
        await drain()
        XCTAssertEqual(calls, 2, "A completed recovery permits a fresh explicit session")
    }

    func testExternalOnlyRetryAfterRuntimeRecoverySettlesOldOwnerBeforeStarting() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let old = Session()
        let fresh = Session()
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: Preferences()) { _, _, _ in
            old.starts == 0 ? old : fresh
        }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        coordinator.selectMode(.externalOnly)
        old.handler?(.applied)
        old.handler?(.recoveryIncomplete)
        await drain()
        coordinator.recoverApplication()
        XCTAssertEqual(old.recoveries, 1)
        old.handler?(.applicationFailedRestored)
        await drain()
        XCTAssertNil(old.quitCompletion)
        coordinator.retryApplication()
        XCTAssertEqual(old.retries, 0)
        XCTAssertEqual(fresh.starts, 0)
        let settle = try XCTUnwrap(old.quitCompletion)
        settle(true)
        await drain()
        XCTAssertEqual(fresh.starts, 1)
    }

    func testRootLeaseBlocksSecondOwnerEvenWithSeparateModeState() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let owner = try DisplayModeCoordinator(directory: root, preferences: Preferences()) { _, _, _ in Session() }
        try withExtendedLifetime(owner) {
            XCTAssertThrowsError(try DisplayModeCoordinator(directory: root, preferences: Preferences()) { _, _, _ in Session() })
            XCTAssertThrowsError(try PrimaryController(directory: root))
        }
    }

    func testBlockedIntentCannotTurnPrimaryOwnerStatusIntoOnlyExternalSuccessOrConfirmation() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let preferences = Preferences()
        let primary = Session()
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences) { _, _, _ in primary }
        let statuses = StatusValues()
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { statuses.append($0) }
        coordinator.selectMode(.externalPrimary)
        primary.handler?(.applied)
        await drain()
        coordinator.selectMode(.externalOnly)
        primary.quitCompletion?(false)
        await drain()
        primary.handler?(.manualConfiguration)
        await drain()
        guard case .unsupported = statuses.last else { return XCTFail("Old owner must not expose only-external actions") }
        coordinator.confirmCurrentConfiguration()
        XCTAssertEqual(primary.confirmations, 0)
        primary.handler?(.applied)
        await drain()
        guard case .unsupported = statuses.last else { return XCTFail("Preference is not physical effect") }
        coordinator.selectMode(.externalPrimary)
        XCTAssertEqual(statuses.last, .applying)
        primary.quitCompletion?(true)
        await drain()
        primary.handler?(.applied)
        await drain()
        XCTAssertEqual(statuses.last, .applied)
    }

    func testRecoveredRetiringPrimaryIsReplacedBeforeReapplication() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let old = Session()
        let fresh = Session()
        var creations = 0
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: Preferences()) { _, _, _ in
            creations += 1
            return creations == 1 ? old : fresh
        }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        coordinator.selectMode(.externalPrimary)
        old.handler?(.applied)
        await drain()
        coordinator.selectMode(.externalOnly)
        old.quitCompletion?(false)
        await drain()
        coordinator.recoverApplication()
        old.handler?(.applicationFailedRestored)
        await drain()
        coordinator.selectMode(.externalPrimary)
        XCTAssertEqual(old.retries, 0)
        old.quitCompletion?(true)
        await drain()
        XCTAssertEqual(creations, 2)
        XCTAssertEqual(fresh.starts, 1)
    }

    func testCleanupFailureKeepsRecoveryOwnerAndRejectsQuitUntilRetried() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        try saveRestoredRecord(root)
        let primary = Session()
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: Preferences()) { _, _, _ in primary }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        XCTAssertTrue(primary.recoveryOnly)
        primary.handler?(.applicationFailedRestored)
        await drain()
        let record = root.appendingPathComponent("recovery-record.json")
        try FileManager.default.setAttributes([.posixPermissions: 0o400], ofItemAtPath: record.path)
        coordinator.selectMode(.externalOnly)
        primary.quitCompletion?(true)
        await drain()
        let rejected = expectation(description: "Unsettled cleanup cannot report successful quit")
        coordinator.quitApplication { success in XCTAssertFalse(success); rejected.fulfill() }
        await fulfillment(of: [rejected], timeout: 1)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: record.path)
        coordinator.recoverApplication()
        primary.quitCompletion?(true)
        await drain()
        XCTAssertFalse(FileManager.default.fileExists(atPath: record.path))
    }

    private func saveRestoredRecord(_ directory: URL) throws {
        let builtIn = UUID(uuidString: "00000000-0000-4000-8000-000000000001")!
        let external = UUID(uuidString: "00000000-0000-4000-8000-000000000002")!
        let layout = try DisplayLayout(main: builtIn, origins: [builtIn: DisplayOrigin(x: 0, y: 0),
                                                             external: DisplayOrigin(x: 100, y: 0)])
        var record = try RecoveryRecord(baseline: layout, target: layout)
        try record.markApplying()
        try record.confirmApplied(layout)
        record.beginRestoration()
        try record.confirmRestored(actual: layout)
        let store = try RecoveryStore(directory: directory)
        try store.acquireExclusiveOwnership()
        try store.save(record)
    }

    private func saveExternalRecord(_ directory: URL, settled: Bool = false, unresolved: Bool = false, mixed: Bool = false) throws {
        let builtIn = UUID(uuidString: "00000000-0000-4000-8000-000000000001")!
        let external = UUID(uuidString: "00000000-0000-4000-8000-000000000002")!
        let baseline = try DisplayLayout(main: builtIn, origins: [
            builtIn: DisplayOrigin(x: 0, y: 0), external: DisplayOrigin(x: 100, y: 0)
        ])
        let target = try DisplayLayout(main: builtIn, origins: [builtIn: DisplayOrigin(x: 0, y: 0)])
        let identity = ExternalDisplayIdentity(
            uuid: external,
            registryPath: "IOService:/test/display",
            edidUUID: "test-edid",
            bootSession: UUID(uuidString: "00000000-0000-4000-8000-000000000003")!,
            registryEntryID: 42
        )
        let responsibility = ExternalDisplayResponsibility(
            identity: identity, numericIDHint: 7, baseline: true, applied: false
        )
        var record = try RecoveryRecord(baseline: baseline, target: baseline,
            internalDisplay: mixed ? InternalDisplayResponsibility(identity: builtIn, baseline: true, applied: true) : nil,
            externalDisplay: responsibility)
        try record.markApplying()
        try record.confirmApplied(target, internalEnabled: true, externalEnabled: false)
        if settled {
            record.beginRestoration()
            try record.confirmRestored(actual: baseline, internalEnabled: true, externalEnabled: true)
        } else if unresolved {
            XCTAssertThrowsError(try record.observe(target, source: .unknown))
        }
        let store = try RecoveryStore(directory: directory)
        try store.acquireExclusiveOwnership()
        try store.save(record)
    }

    private final class StatusValues: @unchecked Sendable {
        private let lock = NSLock()
        private var values: [PrimarySessionStatus] = []
        func append(_ status: PrimarySessionStatus) { lock.withLock { values.append(status) } }
        var last: PrimarySessionStatus? { lock.withLock { values.last } }
    }

    func testModePreferencesSurviveRecreationAndIgnoreLegacyFailureLock() throws {
        let name = "ExtilumePreferenceTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        let preferences = DisplayModePreferences(defaults: defaults)
        XCTAssertNil(preferences.selectedMode)
        XCTAssertFalse(preferences.externalHandoffRequested)
        try preferences.select(.externalOnly)
        XCTAssertEqual(DisplayModePreferences(defaults: defaults).selectedMode, .externalOnly)
        try preferences.setExternalHandoffRequested(true)
        XCTAssertTrue(DisplayModePreferences(defaults: defaults).externalHandoffRequested)
        try preferences.setExternalHandoffRequested(false)
        XCTAssertFalse(DisplayModePreferences(defaults: defaults).externalHandoffRequested)
        try preferences.select(.externalPrimary)
        defaults.set("unsupported", forKey: "explicitDisplayMode.v1")
        XCTAssertNil(preferences.selectedMode)
        defaults.set("malformed", forKey: "internalControlFailure.v1")
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        var starts = 0
        let coordinator = try DisplayModeCoordinator(directory: root, preferences: preferences) { _, _, _ in
            starts += 1
            return Session()
        }
        coordinator.startApplication(registerEvents: false, recoveryOnly: false) { _ in }
        XCTAssertEqual(starts, 0)
        coordinator.selectMode(.externalOnly)
        XCTAssertEqual(starts, 1)
        XCTAssertEqual(defaults.string(forKey: "internalControlFailure.v1"), "malformed")
    }
}
