import Darwin
import ExtilumeCore
import Foundation

@MainActor
final class DisplayModeCoordinator: PrimaryApplicationControlling, DisplayModeSelecting, ExternalConnectionRecoveryControlling {
    typealias ControllerFactory = @MainActor (DisplayApplicationMode, URL, RecoveryStore?) throws -> any PrimaryApplicationControlling

    private let directory: URL
    private let lease: RecoveryStore
    private let preferences: any DisplayModePreferenceStoring
    private let factory: ControllerFactory
    private let inputSettings: ExternalDisplayInputSettings
    private let allowsAutomaticStart: Bool
    let availableModes: [DisplayApplicationMode]
    private var controller: (any PrimaryApplicationControlling)?
    private var activeMode: DisplayApplicationMode?
    private var generation = UUID()
    private var switchTiming: SwitchTiming?
    private var status: PrimarySessionStatus = .waiting
    private var ownerStatus: PrimarySessionStatus = .waiting
    private var onStatus: (@Sendable (PrimarySessionStatus) -> Void)?
    private var registerEvents = true
    private var transitionPending = false
    private var quitPending = false
    private var ownerRetiring = false
    private var handoffCleanupPending = false
    // Retrying a failed mode handoff must not resume an application quit.
    private var handoffRecoveryPending = false
    private var actionPending = false
    private var pendingStartupRecovery: DisplayApplicationMode?
    private var conflictingResponsibilities = false
    private var connectionRecoveryConfirmation: (ExternalConnectionRecoveryConfirmation, UUID)?
    private var pendingExplicitInputSession: ExternalAutomaticInputSession?

    private(set) var selectedMode: DisplayApplicationMode?
    private(set) var requiresExplicitActivation = false
    var modeDidChange: (@MainActor () -> Void)?
    var hasExternalRecoveryOwner: Bool {
        activeMode == .internalOnly && controller is any ExternalConnectionRecoveryControlling
    }

    init(directory: URL, preferences: any DisplayModePreferenceStoring = DisplayModePreferences(),
         allowsAutomaticStart: Bool = true,
         availableModes: [DisplayApplicationMode] = [.externalPrimary, .externalOnly, .internalOnly],
         inputSettings: ExternalDisplayInputSettings = ExternalDisplayInputSettings(),
         factory: @escaping ControllerFactory = { mode, directory, store in
             switch mode {
             case .externalPrimary: try PrimaryController(directory: directory, recoveryStore: store)
             case .externalOnly: try InternalApplicationController(directory: directory)
             case .internalOnly: try ExternalApplicationController(directory: directory, recoveryStore: store)
             }
         }) throws {
        self.directory = directory
        self.preferences = preferences
        self.allowsAutomaticStart = allowsAutomaticStart
        self.availableModes = availableModes
        self.inputSettings = inputSettings
        self.factory = factory
        selectedMode = preferences.selectedMode
        requiresExplicitActivation = selectedMode == .externalOnly
            || (selectedMode == .internalOnly && !preferences.externalHandoffRequested)
        lease = try RecoveryStore(directory: directory)
        try lease.acquireExclusiveOwnership()
        var previous = try lease.load()
        if previous?.externalDisplay != nil, previous?.internalDisplay == nil, previous?.canClear == true {
            try preferences.setExternalHandoffRequested(false)
            try lease.clear()
            previous = nil
            if selectedMode == .internalOnly { requiresExplicitActivation = true }
        }
        if previous?.internalDisplay != nil { conflictingResponsibilities = true }
        if let previous {
            pendingStartupRecovery = previous.externalDisplay == nil ? .externalPrimary : .internalOnly
            if previous.externalDisplay != nil {
                selectedMode = .internalOnly
                requiresExplicitActivation = false
            }
        }
        let internalDirectory = directory.appendingPathComponent("internal-session", isDirectory: true)
        if FileManager.default.fileExists(atPath: internalDirectory.path) {
            let internalStore = try RecoveryStore(directory: internalDirectory)
            var pending = false
            do { try internalStore.acquireExclusiveOwnership() }
            catch RecoveryStoreError.ownershipUnavailable { pending = true }
            if try internalStore.load() != nil { pending = true }
            if pending {
                if previous != nil && previous?.canClear != true { conflictingResponsibilities = true }
                pendingStartupRecovery = .externalOnly
            }
        }
    }

    func startApplication(registerEvents: Bool, recoveryOnly: Bool,
                          onStatus: @escaping @Sendable (PrimarySessionStatus) -> Void) {
        guard self.onStatus == nil else { return }
        self.onStatus = onStatus
        self.registerEvents = registerEvents
        if conflictingResponsibilities { publish(.recoveryIncomplete); return }
        if !allowsAutomaticStart {
            publish(pendingStartupRecovery == nil ? .waiting : .recoveryIncomplete)
            return
        }
        if let pendingStartupRecovery {
            start(pendingStartupRecovery, recoveryOnly: true)
        } else if !recoveryOnly, selectedMode == .externalPrimary {
            start(.externalPrimary, recoveryOnly: false)
        } else if !recoveryOnly, selectedMode == .internalOnly, preferences.externalHandoffRequested,
                  availableModes.contains(.internalOnly) {
            start(.internalOnly, recoveryOnly: false)
        } else {
            publish(.waiting)
        }
    }

    func selectMode(_ mode: DisplayApplicationMode) {
        pendingExplicitInputSession = nil
        selectMode(mode, inputSelection: nil)
    }

    private func selectMode(_ mode: DisplayApplicationMode, inputSelection: ExternalAutomaticInputSession?) {
        let timing = SwitchTiming.current
        guard availableModes.contains(mode), !transitionPending, !quitPending, !actionPending, status.canSelectMode else {
            timing?.mark("rejected")
            return
        }
        inputSettings.cancelInputDetection()
        if selectedMode == mode, activeMode == mode, ownerStatus == .applied, !ownerRetiring {
            timing?.mark("no_op")
            publish(status)
            return
        }
        switchTiming = timing
        pendingExplicitInputSession = inputSelection
        do {
            try preferences.select(mode)
            if mode == .internalOnly { try preferences.setExternalHandoffRequested(true) }
        }
        catch { timing?.mark("rejected", error: error); pendingExplicitInputSession = nil; publish(.unsupported("无法保存模式选择")); return }
        timing?.mark(mode == .externalPrimary ? "primary_accepted" : "external_only_accepted")
        selectedMode = mode
        if mode == .internalOnly {
            (controller as? ExternalApplicationController)?.setAutomaticReapplicationAllowed(true)
        }
        requiresExplicitActivation = false
        modeDidChange?()
        if controller == nil { start(mode, recoveryOnly: false, explicitSelection: true); return }
        if activeMode == mode, pendingStartupRecovery == nil, !ownerRetiring {
            if status.canRetryApplication || ((mode == .externalOnly || mode == .internalOnly)
                && (status == .waiting || isUnsupported(status))) {
                publish(.applying)
                configureInput(for: controller, sendOnStart: false)
                timing?.mark("retry")
                controller?.retryApplication()
            }
            else { timing?.mark("no_op"); publish(ownerStatus) }
            return
        }
        finishHandoff(to: mode)
    }

    func retryApplication() {
        guard !transitionPending, !quitPending, !actionPending, status.canRetryApplication,
              let selectedMode else { SwitchTiming.current?.mark("rejected"); return }
        selectMode(selectedMode)
    }

    func restoreForConfiguration() {
        guard !transitionPending, !quitPending, !actionPending,
              let activeMode, (activeMode == .externalOnly || activeMode == .internalOnly),
              status == .applied, let controller else { return }
        inputSettings.cancelInputDetection()
        pendingExplicitInputSession = nil
        if activeMode == .internalOnly, !clearExternalHandoffRequest() { return }
        actionPending = true
        publish(.applying)
        controller.recoverApplication()
    }

    func recoverApplication() {
        guard !transitionPending, !quitPending, !actionPending, status.canRetryRecovery,
              !conflictingResponsibilities else { return }
        inputSettings.cancelInputDetection()
        pendingExplicitInputSession = nil
        if activeMode == .internalOnly, !clearExternalHandoffRequest() { return }
        if handoffCleanupPending { finishHandoff(to: nil); return }
        if let controller { actionPending = true; controller.recoverApplication() }
        else if let pendingStartupRecovery { start(pendingStartupRecovery, recoveryOnly: true) }
    }

    func confirmCurrentConfiguration() {
        guard !transitionPending, !quitPending, !actionPending, let controller,
              !(activeMode == .externalOnly && status == .quitFailed),
              status.canConfirmConfiguration || (activeMode == .externalOnly && status == .manualConfiguration) else { return }
        inputSettings.cancelInputDetection()
        pendingExplicitInputSession = nil
        actionPending = true
        controller.confirmCurrentConfiguration()
    }

    func prepareConnectionRecovery(completion: @escaping @Sendable (Result<ExternalConnectionRecoveryConfirmation?, Error>) -> Void) {
        inputSettings.cancelInputDetection()
        pendingExplicitInputSession = nil
        connectionRecoveryConfirmation?.0.cancel()
        connectionRecoveryConfirmation = nil
        guard activeMode == .internalOnly, !transitionPending, !quitPending, !actionPending,
              !conflictingResponsibilities, status == .applied || status.canRetryRecovery,
              let recovery = controller as? any ExternalConnectionRecoveryControlling else {
            completion(.failure(RecoveryError.invalidTransition))
            return
        }
        let owner = generation
        recovery.prepareConnectionRecovery { [weak self] result in
            Self.onMainRunLoop { [weak self] in
                guard let self, self.generation == owner, self.activeMode == .internalOnly,
                      !self.transitionPending, !self.quitPending, !self.actionPending else {
                    if case .success(let confirmation) = result { confirmation?.cancel() }
                    completion(.failure(RecoveryError.invalidTransition))
                    return
                }
                if case .success(let confirmation?) = result { self.connectionRecoveryConfirmation = (confirmation, owner) }
                completion(result)
            }
        }
    }

    func recoverAfterConfirmingConnection(_ confirmation: ExternalConnectionRecoveryConfirmation) {
        guard let prepared = connectionRecoveryConfirmation, prepared.0 === confirmation, prepared.1 == generation,
              activeMode == .internalOnly, !transitionPending, !quitPending, !actionPending,
              !conflictingResponsibilities, status == .applied || status.canRetryRecovery,
              let recovery = controller as? any ExternalConnectionRecoveryControlling else {
            confirmation.cancel()
            return
        }
        connectionRecoveryConfirmation = nil
        guard clearExternalHandoffRequest() else { confirmation.cancel(); return }
        actionPending = true
        publish(.applying)
        recovery.recoverAfterConfirmingConnection(confirmation)
    }

    func verifyClearedHelperFault() throws {
        guard status == .recoveryIncomplete, activeMode == .externalOnly, selectedMode == .externalOnly,
              !transitionPending, !quitPending, !actionPending, !conflictingResponsibilities,
              let internalController = controller as? InternalApplicationController else { throw RecoveryError.invalidTransition }
        try internalController.verifyClearedHelperFault()
    }

    func quitApplication(completion: @escaping @Sendable (Bool) -> Void) {
        quitApplication(physicalUnplug: nil, completion: completion)
    }

    var isReadyForPhysicalUnplugQuit: Bool {
        [.recoveryIncomplete, .applicationFailedRestored, .quitFailed, .quitWaitingForDisplays].contains(status)
            && activeMode == .externalOnly && selectedMode == .externalOnly && !actionPending
            && !transitionPending && !quitPending && !handoffCleanupPending && !conflictingResponsibilities
            && (controller as? InternalApplicationController)?.isReadyForPhysicalUnplugQuit == true
    }

    func quitAfterPhysicalUnplug(_ request: InternalDisableBatchBudget.PhysicalUnplugQuit,
                                 completion: @escaping @Sendable (Bool) -> Void) {
        guard isReadyForPhysicalUnplugQuit else { completion(false); return }
        quitApplication(physicalUnplug: request, completion: completion)
    }

    private func quitApplication(physicalUnplug: InternalDisableBatchBudget.PhysicalUnplugQuit?,
                                 completion: @escaping @Sendable (Bool) -> Void) {
        guard !transitionPending, !quitPending, !conflictingResponsibilities else { completion(false); return }
        inputSettings.cancelInputDetection()
        pendingExplicitInputSession = nil
        if activeMode == .internalOnly, !clearExternalHandoffRequest() { completion(false); return }
        guard !handoffCleanupPending else { completion(false); return }
        guard let controller else {
            completion(pendingStartupRecovery == nil)
            return
        }
        switchTiming?.mark("cancelled")
        switchTiming = nil
        quitPending = true
        handoffRecoveryPending = false
        ownerRetiring = true
        let oldGeneration = generation
        let finished: @Sendable (Bool) -> Void = { [weak self] restored in
            Self.onMainRunLoop { [weak self] in
                guard let self, self.generation == oldGeneration else { completion(false); return }
                self.quitPending = false
                if !restored { self.publish(.quitFailed) }
                completion(restored)
            }
        }
        if let physicalUnplug {
            guard let internalController = controller as? InternalApplicationController else { finished(false); return }
            internalController.quitAfterPhysicalUnplug(physicalUnplug, completion: finished)
        } else {
            controller.quitApplication(completion: finished)
        }
    }

    private func start(_ mode: DisplayApplicationMode, recoveryOnly: Bool, explicitSelection: Bool = false) {
        do {
            let target: URL
            let sharedStore: RecoveryStore?
            if mode == .externalPrimary {
                target = directory
                sharedStore = lease
            } else if mode == .internalOnly {
                target = directory
                sharedStore = lease
            } else {
                target = directory.appendingPathComponent("internal-session", isDirectory: true)
                if mkdir(target.path, mode_t(0o700)) != 0 && errno != EEXIST { throw RecoveryStoreError.ioFailure }
                _ = try RecoveryStore(directory: target)
                sharedStore = nil
            }
            let next = try factory(mode, target, sharedStore)
            let run = UUID()
            generation = run
            controller = next
            activeMode = mode
            ownerRetiring = false
            handoffRecoveryPending = false
            if let externalController = next as? ExternalApplicationController {
                externalController.setAutomaticReapplicationAllowed(
                    availableModes.contains(.internalOnly) && preferences.externalHandoffRequested
                )
            }
            configureInput(for: next, sendOnStart: explicitSelection && !recoveryOnly)
            publish(.applying)
            next.startApplication(registerEvents: registerEvents && !(mode == .externalPrimary && recoveryOnly),
                                  recoveryOnly: recoveryOnly) { [weak self] value in
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.generation == run, !self.transitionPending else { return }
                    self.actionPending = false
                    self.ownerStatus = value
                    // Recovery verifies the record. Only the old owner's quit can clear it before a new disable.
                    if mode == .externalOnly, value == .applicationFailedRestored { self.ownerRetiring = true }
                    if mode == .internalOnly, value == .manualConfiguration,
                       !self.clearExternalHandoffRequest() { return }
                    self.publish(value == .quitFailed && self.handoffRecoveryPending ? .recoveryIncomplete : value)
                }
            }
        } catch {
            pendingExplicitInputSession = nil
            publish(pendingStartupRecovery == nil ? .unsupported("无法安全启动模式，请重新选择") : .recoveryIncomplete)
        }
    }

    private func finishHandoff(to mode: DisplayApplicationMode?) {
        if activeMode == .internalOnly, !clearExternalHandoffRequest() { return }
        switchTiming?.mark("handoff_started")
        transitionPending = true
        ownerRetiring = true
        publish(.applying)
        let oldGeneration = generation
        controller?.quitApplication { [weak self] restored in
            Self.onMainRunLoop { [weak self] in
                guard let self, self.generation == oldGeneration else { return }
                self.switchTiming?.mark(restored ? "old_mode_restored" : "restore_failed")
                self.transitionPending = false
                guard restored else {
                    self.pendingExplicitInputSession = nil
                    self.handoffRecoveryPending = true
                    self.publish(.recoveryIncomplete); return
                }
                do { try self.lease.clear() }
                catch {
                    self.pendingExplicitInputSession = nil
                    self.handoffCleanupPending = true
                    self.publish(.recoveryIncomplete)
                    return
                }
                self.generation = UUID()
                self.controller = nil
                self.activeMode = nil
                self.pendingStartupRecovery = nil
                self.handoffCleanupPending = false
                self.handoffRecoveryPending = false
                self.ownerRetiring = false
                if let mode {
                    self.switchTiming?.mark("handoff_finished")
                    SwitchTiming.$current.withValue(self.switchTiming) {
                        self.start(mode, recoveryOnly: false, explicitSelection: true)
                    }
                }
                else { self.publish(.applicationFailedRestored) }
            }
        }
    }

    private func configureInput(for owner: (any PrimaryApplicationControlling)?, sendOnStart: Bool) {
        guard let external = owner as? ExternalApplicationController else { return }
        let explicit = pendingExplicitInputSession
        pendingExplicitInputSession = nil
        external.configureAutomaticInput(explicit ?? inputSettings.automaticSession, sendOnStart: sendOnStart || explicit != nil,
                                         requiresMatchingTarget: explicit != nil) { [weak self] result in
            DispatchQueue.main.async { [weak self] in self?.inputSettings.recordResult(result) }
        }
    }

    private func isUnsupported(_ status: PrimarySessionStatus) -> Bool {
        if case .unsupported = status { return true }
        return false
    }

    private func clearExternalHandoffRequest() -> Bool {
        guard preferences.externalHandoffRequested else { return true }
        do { try preferences.setExternalHandoffRequested(false); return true }
        catch { publish(.recoveryIncomplete); return false }
    }

    private func publish(_ status: PrimarySessionStatus) {
        let visible: PrimarySessionStatus
        if status == .applied, let activeMode, activeMode != selectedMode {
            visible = .unsupported("所选模式尚未生效，当前仍为\(activeMode.title)")
        } else if status == .manualConfiguration, let activeMode, activeMode != selectedMode {
            visible = .unsupported("所选模式尚未生效，\(activeMode.title)会话已暂停")
        } else { visible = status }
        self.status = visible
        let timing = switchTiming
        if visible != .applying {
            timing?.mark(visible == .applied ? "applied_published" : "incomplete_published")
            switchTiming = nil
        } else { timing?.mark("applying_published") }
        SwitchTiming.$current.withValue(timing) { onStatus?(visible) }
    }

    private nonisolated static func onMainRunLoop(_ action: @escaping @MainActor @Sendable () -> Void) {
        RunLoop.main.perform(inModes: [.common, .modalPanel]) { MainActor.assumeIsolated { action() } }
    }
}

extension DisplayModeCoordinator: ExternalDisplayInputSourcesSelecting {
    var detectedInputOptions: [UInt16] { inputSettings.detectedInputOptions }
    var detectingInputSources: Bool { inputSettings.detectingInputSources }
    var inputDiscoveryMessage: String? { inputSettings.inputDiscoveryMessage }
    private var permitsInputAction: Bool {
        availableModes.contains(.internalOnly) && inputSettings.permitsExplicitInputSelection
            && !transitionPending && !quitPending && !actionPending
            && !conflictingResponsibilities && status.canSelectMode
    }
    var canDetectInputSources: Bool { permitsInputAction && !detectingInputSources }
    var canSelectDetectedInput: Bool { permitsInputAction && !detectedInputOptions.isEmpty }

    func detectInputSources() {
        guard canDetectInputSources else { return }
        inputSettings.detectInputSources()
    }

    func disableExternal(selectingInput input: UInt16) {
        guard canSelectDetectedInput, let session = inputSettings.explicitSession(selecting: input) else {
            publish(status)
            return
        }
        if activeMode == .internalOnly, ownerStatus == .applied, !ownerRetiring,
           let external = controller as? ExternalApplicationController {
            actionPending = true
            publish(.applying)
            external.selectInputWhileDisabled(session)
        } else {
            selectMode(.internalOnly, inputSelection: session)
        }
    }
}

extension DisplayModeCoordinator: ExternalDisplayInputSettingsSelecting {
    var inputOptions: [UInt16] { inputSettings.inputOptions }
    var selectedPCInput: UInt16? { inputSettings.selectedPCInput }
    var automaticInputEnabled: Bool { inputSettings.automaticInputEnabled }
    var inputUnavailableReason: String? { inputSettings.inputUnavailableReason }
    var inputResultText: String? { inputSettings.inputResultText }
    var inputSettingsDidChange: (@MainActor () -> Void)? {
        get { inputSettings.inputSettingsDidChange }
        set { inputSettings.inputSettingsDidChange = newValue }
    }
    func selectPCInput(_ input: UInt16) { inputSettings.selectPCInput(input) }
    func setAutomaticInput(_ enabled: Bool) { inputSettings.setAutomaticInput(enabled) }
}
