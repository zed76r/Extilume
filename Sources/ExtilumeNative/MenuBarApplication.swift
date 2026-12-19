import AppKit
import Darwin
import ExtilumeCore

@MainActor
protocol PrimaryApplicationControlling {
    func startApplication(registerEvents: Bool, recoveryOnly: Bool, onStatus: @escaping @Sendable (PrimarySessionStatus) -> Void)
    func retryApplication()
    func recoverApplication()
    func confirmCurrentConfiguration()
    func quitApplication(completion: @escaping @Sendable (Bool) -> Void)
}

extension PrimaryController: PrimaryApplicationControlling {}

@MainActor
public func runMenuBarApplication() throws {
    let applicationLease = try acquireApplicationControlLease()
    let launchOptions = try applicationLaunchOptions(arguments: Array(CommandLine.arguments.dropFirst())) {
        try FileManager.default.url(
            for: .applicationSupportDirectory, in: .userDomainMask,
            appropriateFor: nil, create: true
        )
    }
    let controller: DisplayModeCoordinator
    let batch = try InternalDisableBatchBudget.configured()
    guard (batch != nil) == launchOptions.recoveryBatch else { throw ApplicationLaunchError.invalidArguments }
    if launchOptions.recoveryBatch {
        guard let batch else { throw ApplicationLaunchError.invalidArguments }
        guard let defaults = UserDefaults(suiteName: applicationPreferenceSuiteName(for: launchOptions.stateDirectory)) else {
            throw ApplicationLaunchError.invalidArguments
        }
        let preferences = try recoveryBatchLaunchPreferences(for: launchOptions.stateDirectory, defaults: defaults)
        let batchPath = batch.path
        let modes: [DisplayApplicationMode] = batch.allowsReturnToPrimary ? [.externalOnly, .externalPrimary] : [.externalOnly]
        controller = try DisplayModeCoordinator(directory: launchOptions.stateDirectory, preferences: preferences,
                                               allowsAutomaticStart: false, availableModes: modes,
                                               factory: { mode, directory, store in
            switch mode {
            case .externalOnly:
                return try InternalApplicationController(directory: directory, restorationReceipt: { record, expectation in
                    try batch.recordRestoration(record, expectation: expectation)
                })
            case .externalPrimary where batch.allowsReturnToPrimary:
                let internalDirectory = directory.appendingPathComponent("internal-session", isDirectory: true)
                let verifyInternalClear: @Sendable () throws -> Void = {
                    let internalStore = try RecoveryStore(directory: internalDirectory)
                    try internalStore.acquireExclusiveOwnership()
                    guard try internalStore.load() == nil else { throw RecoveryError.unfinishedTransaction }
                }
                try batch.preparePrimaryController(verifyInternalClear: verifyInternalClear)
                return try PrimaryController(directory: directory, recoveryStore: store, originWriter: { origins, option in
                    if option == .forSession {
                        try configureOrigins(origins, option: option)
                        return
                    }
                    guard option == .forAppOnly else { throw InternalDisableBatchBudget.Failure.rejected }
                    let gate = try InternalDisableBatchBudget(path: batchPath)
                    let snapshot = { try freshSnapshot() }
                    let internalDisplay = { (identity: UUID, id: UInt32, hardware: InternalDisplayHardwareIdentity) in
                        try freshInternalDisplay(identity: identity, numericIDHint: id, hardwareIdentity: hardware)
                    }
                    try gate.consumePrimaryWrite(origins, verifyInternalClear: verifyInternalClear, snapshotReader: snapshot, internalReader: internalDisplay)
                    try configureOrigins(origins, option: option, validateBeforeCommit: {
                        try gate.validatePrimaryWrite(origins, consumed: true, verifyInternalClear: verifyInternalClear, snapshotReader: snapshot, internalReader: internalDisplay)
                    })
                })
            default:
                throw InternalDisableBatchBudget.Failure.rejected
            }
        })
    } else if launchOptions.verifiesExternalHandoff {
        let launchPreferences = try externalHandoffLaunchPreferences(for: launchOptions.stateDirectory)
        controller = try DisplayModeCoordinator(
            directory: launchOptions.stateDirectory,
            preferences: launchPreferences.preferences,
            availableModes: [.externalPrimary, .externalOnly, .internalOnly],
            inputSettings: ExternalDisplayInputSettings(defaults: launchPreferences.defaults, permitsExplicitInputSelection: true)
        )
    } else {
        controller = try DisplayModeCoordinator(directory: launchOptions.stateDirectory)
    }
    let application = NSApplication.shared
    let delegate = MenuBarApplicationDelegate(controllerFactory: { controller },
        batchReady: batch.map { budget in { try budget.registerProcess(role: "app", pid: getpid()) } },
        verifyStoppedHelperFault: batch.map { budget in
            { try budget.verifyStoppedHelperFault(bundle: launchOptions.stateDirectory.deletingLastPathComponent()) }
        },
        consumePhysicalUnplugQuit: batch.flatMap { budget in
            switch budget.verifiedQuitAction {
            case quitRestoredUnplugAction: return { try budget.consumePhysicalUnplugQuit() }
            case quitRestoredInitialOwnerAction: return { try budget.consumeInitialOwnerFaultQuit() }
            case quitRestoredWakeOwnerAction: return { try budget.consumeWakeRestorationOwnerFaultQuit() }
            default: return nil
            }
        },
        verifiedQuitAction: batch?.verifiedQuitAction ?? quitRestoredUnplugAction,
        developmentBuild: true)
    application.delegate = delegate
    application.setActivationPolicy(.accessory)
    withExtendedLifetime((delegate, applicationLease)) { application.run() }
}

@MainActor
final class MenuBarApplicationDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let menu = NSMenu()
    private let controllerFactory: () throws -> any PrimaryApplicationControlling
    private let requestTermination: () -> Void
    private let batchReady: (() throws -> Void)?
    private var wakeStates: [BatchMenuState]?
    private var firstBlockedState: BatchMenuState?
    private let verifyStoppedHelperFault: (() throws -> Void)?
    private let consumePhysicalUnplugQuit: (() throws -> InternalDisableBatchBudget.PhysicalUnplugQuit)?
    private let verifiedQuitAction: String
    private let replyTermination: (Bool) -> Void
    private let openSettings: (URL) -> Void
    private let lidIsOpen: () -> Bool
    private let confirmConnectionRecovery: () -> Bool
    private var controller: (any PrimaryApplicationControlling)?
    private var statusItem: NSStatusItem?
    private var signals: [DispatchSourceSignal] = []
    private let fixedModeItem = NSMenuItem(title: "模式：外屏主屏", action: nil, keyEquivalent: "")
    private var modeItems: [NSMenuItem] = []
    private var statusMode: DisplayApplicationMode?
    private let stateItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private let retryItem = NSMenuItem(title: "重试", action: nil, keyEquivalent: "")
    private let recoverItem = NSMenuItem(title: "重试恢复", action: nil, keyEquivalent: "")
    private let restoreForConfigurationItem = NSMenuItem(title: "恢复双屏以调整排列", action: nil, keyEquivalent: "")
    private let confirmItem = NSMenuItem(title: "设为恢复布局", action: nil, keyEquivalent: "")
    private let monitorInputItem = NSMenuItem(title: "显示器输入源", action: nil, keyEquivalent: "")
    private let inputUnavailableItem = NSMenuItem(title: "输入源不可用，不影响停用外接屏", action: nil, keyEquivalent: "")
    private let inputResultItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private let settingsItem = NSMenuItem(title: "打开显示设置", action: nil, keyEquivalent: "")
    private let quitItem = NSMenuItem(title: "退出并恢复", action: nil, keyEquivalent: "q")
    private var status: PrimarySessionStatus = .waiting
    private var recoveryInProgress = false
    private var confirmationInProgress = false
    private var connectionRecoveryRequest: UUID?
    private var connectionRecoveryConfirmation: ExternalConnectionRecoveryConfirmation?
    private var controllerGeneration = UUID()
    private var automationQuitScheduled = false
    private var automationQuitAction: String?
    private var terminationPending = false
    private var quitAfterRecovery = false

    init(
        controllerFactory: @escaping () throws -> any PrimaryApplicationControlling,
        batchReady: (() throws -> Void)? = nil,
        verifyStoppedHelperFault: (() throws -> Void)? = nil,
        consumePhysicalUnplugQuit: (() throws -> InternalDisableBatchBudget.PhysicalUnplugQuit)? = nil,
        verifiedQuitAction: String = quitRestoredUnplugAction,
        lidIsOpen: @escaping () -> Bool = { clamshellState() == "开盖" },
        developmentBuild: Bool = false,
        requestTermination: @escaping () -> Void = { NSApplication.shared.terminate(nil) },
        replyTermination: @escaping (Bool) -> Void = { NSApplication.shared.reply(toApplicationShouldTerminate: $0) },
        openSettings: @escaping (URL) -> Void = { NSWorkspace.shared.open($0) },
        confirmConnectionRecovery: @escaping () -> Bool = {
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "确认当前外接屏连接"
            alert.informativeText = "请确认：当前连接的是本次交接前的同一台外接显示器，并通过 HDMI 直连原来的 Mac 端口。拔插后接回也可以；若换了显示器、换了接口或不确定，请取消。\n\n确认后将尝试启用 Mac 的 HDMI 输出。认错显示器可能短暂向所接屏幕输出 Mac 画面。恢复后仍需核验恢复结果，请将显示器切到 Mac 输入并检查画面。\n\n此确认仅用于这一次恢复，不会确认或保存显示器排列。"
            alert.addButton(withTitle: "取消")
            alert.addButton(withTitle: "确认连接并尝试恢复")
            alert.buttons[0].keyEquivalent = "\r"
            alert.buttons[1].keyEquivalent = ""
            return alert.runModal() == .alertSecondButtonReturn
        }
    ) {
        self.controllerFactory = controllerFactory
        self.batchReady = batchReady
        self.verifyStoppedHelperFault = verifyStoppedHelperFault
        self.consumePhysicalUnplugQuit = consumePhysicalUnplugQuit
        self.verifiedQuitAction = verifiedQuitAction
        self.requestTermination = requestTermination
        self.replyTermination = replyTermination
        self.openSettings = openSettings
        self.lidIsOpen = lidIsOpen
        self.confirmConnectionRecovery = confirmConnectionRecovery
        super.init()
        menu.autoenablesItems = false
        menu.delegate = self
        fixedModeItem.isEnabled = false
        stateItem.isEnabled = false
        if developmentBuild {
            let developmentItem = NSMenuItem(title: "开发版 · 仅外屏尚未准入日用", action: nil, keyEquivalent: "")
            developmentItem.isEnabled = false
            menu.addItem(developmentItem)
        }
        menu.addItem(fixedModeItem)
        menu.addItem(stateItem)
        menu.addItem(.separator())
        retryItem.target = self
        retryItem.action = #selector(retryApplication)
        menu.addItem(retryItem)
        recoverItem.target = self
        recoverItem.action = #selector(retryRecovery)
        menu.addItem(recoverItem)
        restoreForConfigurationItem.target = self
        restoreForConfigurationItem.action = #selector(restoreForConfiguration)
        confirmItem.target = self
        confirmItem.action = #selector(confirmCurrentConfiguration)
        menu.addItem(confirmItem)
        menu.addItem(monitorInputItem)
        inputUnavailableItem.isEnabled = false
        menu.addItem(inputUnavailableItem)
        inputResultItem.isEnabled = false
        menu.addItem(inputResultItem)
        settingsItem.action = #selector(openDisplaySettings)
        settingsItem.target = self
        menu.addItem(settingsItem)
        menu.addItem(.separator())
        quitItem.target = self
        quitItem.action = #selector(quitApplication)
        menu.addItem(quitItem)
        render()
    }

    func menuWillOpen(_ menu: NSMenu) {
        render()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.image = menuBarIcon()
        item.menu = menu
        statusItem = item
        render()
        let application = NSApplication.shared
        let policy: String
        switch application.activationPolicy() {
        case .regular: policy = "regular"
        case .accessory: policy = "accessory"
        case .prohibited: policy = "prohibited"
        @unknown default: policy = "unknown"
        }
        print("菜单栏运行：入口=\(item.isVisible ? "是" : "否")；窗口数=\(application.windows.count)；策略=\(policy)")
        print("窗口类别：\(application.windows.map { String(describing: type(of: $0)) }.joined(separator: ","))")
        for number in [SIGINT, SIGTERM] {
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
            source.setEventHandler { [weak self] in
                DispatchQueue.main.async { [weak self] in
                    print("收到正常停止信号")
                    self?.requestTermination()
                }
            }
            signals.append(source)
            source.resume()
        }
        NSAppleEventManager.shared().setEventHandler(
            self, andSelector: #selector(handleAutomation(_:withReplyEvent:)),
            forEventClass: applicationAutomationEvent, andEventID: applicationAutomationCommand)
        startSession()
    }

    func startSession() {
        startController(recoveryOnly: false)
        do { try batchReady?() }
        catch { requestTermination() }
    }

    private func startController(recoveryOnly: Bool) {
        cancelConnectionRecovery()
        controllerGeneration = UUID()
        let generation = controllerGeneration
        do {
            let controller = try controllerFactory()
            self.controller = controller
            if let selector = controller as? any DisplayModeSelecting {
                if modeItems.isEmpty {
                    menu.removeItem(fixedModeItem)
                    menu.insertItem(restoreForConfigurationItem, at: menu.index(of: confirmItem))
                    for (index, mode) in selector.availableModes.enumerated() {
                        let item = NSMenuItem(title: mode.title, action: #selector(selectMode(_:)), keyEquivalent: "")
                        item.target = self
                        item.representedObject = mode.rawValue
                        menu.insertItem(item, at: index)
                        modeItems.append(item)
                    }
                }
                selector.modeDidChange = { [weak self] in
                    guard let self else { return }
                    self.cancelConnectionRecovery()
                    self.render()
                }
            }
            (controller as? any ExternalDisplayInputSettingsSelecting)?.inputSettingsDidChange = { [weak self] in
                self?.render()
            }
            render()
            controller.startApplication(registerEvents: true, recoveryOnly: recoveryOnly) { [weak self] status in
                let timing = SwitchTiming.current
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.controllerGeneration == generation else { return }
                    self.receive(status)
                    if !self.terminationPending { timing?.mark(status == .applying ? "applying_rendered" : "status_rendered") }
                }
            }
        } catch {
            recoveryInProgress = false
            status = quitAfterRecovery ? .quitFailed : .recoveryIncomplete
            quitAfterRecovery = false
            render()
        }
    }

    private func receive(_ newStatus: PrimarySessionStatus) {
        print("会话状态：\(newStatus.text)")
        guard !terminationPending || newStatus == .quitWaitingForDisplays else { return }
        defer { if batchReady != nil { recordBatchMenuState() } }
        if connectionRecoveryRequest != nil {
            if newStatus == status {
                render()
                return
            }
            cancelConnectionRecovery()
        }
        status = newStatus
        statusMode = modeSelector?.selectedMode
        if newStatus == .applying {
            render()
            return
        }
        recoveryInProgress = false
        confirmationInProgress = false
        if quitAfterRecovery {
            quitAfterRecovery = false
            if !newStatus.needsRecovery {
                requestTermination()
                return
            }
            status = .quitFailed
        }
        render()
    }

    // A status poll can miss both the initial loss of protection and an entire wake transition.
    private func recordBatchMenuState() {
        if status == .wakeRecovery, wakeStates == nil { wakeStates = [] }
        let firstFault = status == .recoveryIncomplete && firstBlockedState == nil
        // Four wake transitions at most. Keep an extra entry so overflow fails validation.
        let captureWake = wakeStates.map { $0.count < 5 } ?? false
        guard firstFault || captureWake else { return }
        let observed: PrimarySessionStatus
        if case .unsupported = status { observed = .unsupported("") } else { observed = status }
        let state = BatchMenuState(continuousNs: (try? ContinuousClock.nanoseconds()) ?? 0,
            sessionState: observed, selectedMode: modeSelector?.selectedMode, stateMode: statusMode,
            requiresExplicitActivation: modeSelector?.requiresExplicitActivation,
            appliedCheckmark: modeItems.contains { $0.state == .on }, actions: automationItems.map(\.0))
        if firstFault { firstBlockedState = state }
        if captureWake { wakeStates?.append(state) }
    }

    private var modeSelector: (any DisplayModeSelecting)? { controller as? any DisplayModeSelecting }

    private var canSelectMode: Bool {
        controller != nil && !recoveryInProgress && !confirmationInProgress && !automationQuitScheduled && !terminationPending
            && status.canSelectMode
    }

    private var canRestoreForConfiguration: Bool {
        (modeSelector?.selectedMode == .externalOnly || modeSelector?.selectedMode == .internalOnly) && status == .applied
            && statusMode == modeSelector?.selectedMode && modeSelector?.requiresExplicitActivation == false && canSelectMode
    }

    private var statusText: String {
        guard let selector = modeSelector else { return status.text }
        if status.needsRecovery || status == .restoringAndQuitting || status == .manualConfigurationForQuit {
            return status.text
        }
        guard let mode = selector.selectedMode else { return "请选择显示模式" }
        if status == .applying && mode != .internalOnly && connectionRecoveryController != nil {
            return "正在恢复外接屏…"
        }
        if selector.requiresExplicitActivation {
            return mode == .internalOnly ? "请点击“停用外接屏”以应用" : "已选择仅外屏，等待点击模式应用"
        }
        if status == .applied && statusMode != mode { return "已选择模式，尚未应用" }
        if mode == .externalOnly {
            switch status {
            case .applying: return "正在停用内屏…"
            case .applied: return "仅外屏已生效"
            case .manualConfiguration: return "双屏已恢复，可调整或确认排列"
            default: break
            }
        }
        if mode == .internalOnly {
            switch status {
            case .applying: return "正在停用外接屏…"
            case .applied: return "外接屏已停用，可手动切换显示器输入源"
            case .manualConfiguration: return "外接屏已恢复，请切换显示器到 Mac"
            default: break
            }
        }
        return status.text
    }

    var accessibilityStatusLabel: String {
        if modeSelector?.selectedMode == .internalOnly { return "Extilume，\(stateItem.title)" }
        let mode = modeSelector.map { $0.selectedMode?.title ?? "未选择" } ?? "外屏主屏"
        return "Extilume，模式：\(mode)，\(stateItem.title)"
    }

    private func render() {
        let busy = recoveryInProgress || confirmationInProgress || automationQuitScheduled || terminationPending
        let needsOpenLid = !busy && status == .recoveryIncomplete && connectionRecoveryController != nil && !lidIsOpen()
        let text = needsOpenLid ? "恢复未完成，请开盖完成核验" : connectionRecoveryRequest != nil ? "正在确认连接…" : confirmationInProgress ? "正在确认排列…" : (recoveryInProgress ? "正在恢复…" : statusText)
        stateItem.title = text
        let externalOnly = modeSelector?.selectedMode == .externalOnly
        let internalOnly = modeSelector?.selectedMode == .internalOnly
        let modeIsApplied = status == .applied && statusMode == modeSelector?.selectedMode
            && modeSelector?.requiresExplicitActivation == false && !busy
        for item in modeItems {
            if item.representedObject as? String == DisplayApplicationMode.internalOnly.rawValue {
                item.state = .off
                item.isHidden = (internalOnly || connectionRecoveryController != nil) && status.needsRecovery
                item.title = internalOnly && (recoveryInProgress || status == .restoringAndQuitting) ? "正在恢复外接屏…"
                    : internalOnly && status == .applying ? "正在停用外接屏…"
                    : internalOnly && modeIsApplied ? "恢复外接屏" : "停用外接屏"
                item.toolTip = internalOnly && modeIsApplied
                    ? "恢复 Mac 外屏配置后，请手动切换显示器到 Mac；不会自动重新停用外接屏。" : nil
            } else {
                item.state = modeIsApplied && item.representedObject as? String == statusMode?.rawValue ? .on : .off
            }
            item.isEnabled = canSelectMode
        }
        retryItem.title = status == .manualConfiguration ? (internalOnly ? "再次停用外接屏" : (externalOnly ? "应用仅外屏" : "设为外屏主屏")) : "重试"
        retryItem.isHidden = !status.canRetryApplication || internalOnly
        retryItem.isEnabled = status.canRetryApplication && !busy
        recoverItem.title = needsOpenLid ? "开盖后重试恢复" : "重试恢复"
        recoverItem.isHidden = !status.canRetryRecovery
        recoverItem.isEnabled = status.canRetryRecovery && !busy && !needsOpenLid
        let recoveryHint = needsOpenLid
            ? "请打开笔记本上盖，再点“重试恢复”以完成完整双屏布局的恢复核验。"
            : status == .quitWaitingForDisplays
            ? "请打开笔记本上盖或接回原外接显示器，再点“重试恢复”以恢复并退出。" : nil
        stateItem.toolTip = recoveryHint
        recoverItem.toolTip = recoveryHint
        restoreForConfigurationItem.isHidden = !canRestoreForConfiguration || internalOnly
        restoreForConfigurationItem.isEnabled = canRestoreForConfiguration
        restoreForConfigurationItem.toolTip = internalOnly
            ? "恢复 Mac 外屏配置后，请手动切换显示器到 Mac；不会自动重新停用外接屏。"
            : "先恢复双屏，再调整排列并设为恢复布局；不会自动重新停用内屏。"
        let canConfirm = (status.canConfirmConfiguration && !(externalOnly && status == .quitFailed))
            || (externalOnly && status == .manualConfiguration)
        confirmItem.isHidden = !canConfirm
        confirmItem.isEnabled = canConfirm && controller != nil && !busy
        confirmItem.toolTip = status == .quitFailed
            ? "将当前排列设为退出时的恢复目标，不切换主屏；保存后请再次点“退出并恢复”。"
            : "将当前排列设为退出时的恢复目标，不会立即切换主屏。保存后可点“设为外屏主屏”，也可等待下一次连接或唤醒。若已请求退出，则不再自动接管。"
        if externalOnly {
            confirmItem.toolTip = status == .quitFailed
                ? "将当前排列设为退出时的恢复目标，不停用内屏；保存后请再次点“退出并恢复”。"
                : "将当前排列设为退出时的恢复目标，不会立即停用内屏。保存后请点“应用仅外屏”或再次点击已选模式。"
        }
        if internalOnly {
            confirmItem.toolTip = "独立核对完整双屏后，将你确认的排列设为恢复布局；不会重新停用外屏。"
        }
        renderInputSettings()
        settingsItem.isEnabled = !confirmationInProgress && connectionRecoveryRequest == nil
        quitItem.isEnabled = status.canQuit && !busy
        statusItem?.button?.setAccessibilityLabel(accessibilityStatusLabel)
        statusItem?.button?.toolTip = "Extilume：\(text)"
    }

    private var inputSettings: (any ExternalDisplayInputSettingsSelecting)? {
        controller as? any ExternalDisplayInputSettingsSelecting
    }

    private var inputSources: (any ExternalDisplayInputSourcesSelecting)? {
        controller as? any ExternalDisplayInputSourcesSelecting
    }

    private var showsInputSettings: Bool {
        modeSelector?.availableModes.contains(.internalOnly) == true || modeSelector?.selectedMode == .internalOnly
    }

    private var canEditInputSettings: Bool {
        showsInputSettings && canSelectMode && inputSettings?.inputUnavailableReason == nil
            && inputSettings?.inputOptions.isEmpty == false
    }

    private func renderInputSettings() {
        monitorInputItem.isHidden = !showsInputSettings
        inputUnavailableItem.isHidden = !showsInputSettings
            || (inputSettings?.inputUnavailableReason == nil && inputSettings?.inputOptions.isEmpty == false)
        if let sources = inputSources {
            inputUnavailableItem.isHidden = !showsInputSettings || sources.detectingInputSources
                || !sources.detectedInputOptions.isEmpty
        }
        inputUnavailableItem.toolTip = inputSources == nil
            ? inputSettings?.inputUnavailableReason : inputSources?.inputDiscoveryMessage
        inputResultItem.isHidden = !showsInputSettings || inputSettings?.inputResultText == nil
        inputResultItem.title = inputSettings?.inputResultText ?? ""
        let submenu = NSMenu()
        submenu.autoenablesItems = false
        monitorInputItem.submenu = submenu
        monitorInputItem.isEnabled = showsInputSettings
        guard showsInputSettings else { return }
        if let sources = inputSources {
            let detect = NSMenuItem(title: sources.detectingInputSources ? "正在检测输入源…" : "检测输入源",
                                    action: #selector(detectInputSources), keyEquivalent: "")
            detect.target = self
            detect.isEnabled = canSelectMode && sources.canDetectInputSources && !sources.detectingInputSources
            submenu.addItem(detect)
            if let message = sources.inputDiscoveryMessage {
                let result = NSMenuItem(title: message, action: nil, keyEquivalent: "")
                result.isEnabled = false
                submenu.addItem(result)
            }
            if !sources.detectingInputSources && sources.detectedInputOptions.isEmpty {
                let hint = NSMenuItem(title: "未识别输入源，不影响停用外接屏", action: nil, keyEquivalent: "")
                hint.isEnabled = false
                submenu.addItem(hint)
            }
            for input in sources.detectedInputOptions {
                let name: String
                switch input {
                case 0x0F: name = "标准 DP 1"
                case 0x10: name = "标准 DP 2"
                case 0x11: name = "标准 HDMI 1"
                case 0x12: name = "标准 HDMI 2"
                default: name = "输入"
                }
                let option = NSMenuItem(title: String(format: "停用外接屏并切至%@（0x%02X）", name, Int(input)),
                                        action: #selector(disableExternalSelectingInput(_:)), keyEquivalent: "")
                option.target = self
                option.representedObject = NSNumber(value: input)
                option.isEnabled = canSelectMode && sources.canSelectDetectedInput && !sources.detectingInputSources
                option.toolTip = "请按显示器实际端口确认；先停用外接屏，再尝试切换输入源。切换失败仍保持停用。"
                submenu.addItem(option)
            }
            return
        }
        if !inputUnavailableItem.isHidden {
            let reason = inputSettings?.inputUnavailableReason ?? "未识别到可用输入源，请使用显示器按键切换"
            let reasonItem = NSMenuItem(title: reason, action: nil, keyEquivalent: "")
            reasonItem.isEnabled = false
            submenu.addItem(reasonItem)
        }
        for input in inputSettings?.inputOptions ?? [] {
            let option = NSMenuItem(
                title: String(format: "PC 输入 0x%02X（请确认端口）", Int(input)),
                action: #selector(selectPCInput(_:)), keyEquivalent: ""
            )
            option.target = self
            option.representedObject = NSNumber(value: input)
            option.state = inputSettings?.selectedPCInput == input ? .on : .off
            option.isEnabled = canEditInputSettings
            submenu.addItem(option)
        }
        let toggle = NSMenuItem(title: "停用后切到所选 PC 输入", action: #selector(toggleAutomaticInput), keyEquivalent: "")
        toggle.target = self
        toggle.state = inputSettings?.automaticInputEnabled == true ? .on : .off
        if let settings = inputSettings, let input = settings.selectedPCInput {
            toggle.isEnabled = canEditInputSettings && settings.inputOptions.contains(input)
        } else {
            toggle.isEnabled = false
        }
        toggle.toolTip = "可选：只在点击停用外接屏后尝试切换一次；请保留显示器实体输入按钮。输入读回不代表 PC 画面已确认。"
        submenu.addItem(toggle)
    }

    @objc private func detectInputSources() {
        guard showsInputSettings, canSelectMode, let sources = inputSources,
              sources.canDetectInputSources, !sources.detectingInputSources else { return }
        sources.detectInputSources()
        render()
    }

    @objc private func disableExternalSelectingInput(_ sender: NSMenuItem) {
        guard showsInputSettings, canSelectMode, let sources = inputSources,
              sources.canSelectDetectedInput, !sources.detectingInputSources,
              let number = sender.representedObject as? NSNumber,
              let input = UInt16(exactly: number.intValue), sources.detectedInputOptions.contains(input) else { return }
        status = .applying
        render()
        sources.disableExternal(selectingInput: input)
        render()
    }

    @objc private func selectPCInput(_ sender: NSMenuItem) {
        guard canEditInputSettings, let settings = inputSettings,
              let number = sender.representedObject as? NSNumber,
              let input = UInt16(exactly: number.intValue), settings.inputOptions.contains(input) else { return }
        settings.selectPCInput(input)
        render()
    }

    @objc private func toggleAutomaticInput() {
        guard canEditInputSettings, let settings = inputSettings,
              let input = settings.selectedPCInput, settings.inputOptions.contains(input) else { return }
        settings.setAutomaticInput(!settings.automaticInputEnabled)
        render()
    }

    @objc private func selectMode(_ sender: NSMenuItem) {
        let timing = SwitchTiming.enabled ? SwitchTiming(request: UUID()) : nil
        let entered = timing == nil ? nil : try? ContinuousClock.nanoseconds()
        guard canSelectMode, let selector = modeSelector,
              let rawValue = sender.representedObject as? String,
              let mode = DisplayApplicationMode(rawValue: rawValue),
              selector.availableModes.contains(mode) else { timing?.mark("rejected"); return }
        if mode != .internalOnly { timing?.mark("menu_action", at: entered) }
        if mode == .internalOnly, selector.selectedMode == .internalOnly {
            if canRestoreForConfiguration {
                restoreForConfiguration()
                return
            }
            if status.canRetryApplication {
                retryApplication()
                return
            }
        }
        status = .applying
        render()
        SwitchTiming.$current.withValue(mode == .internalOnly ? nil : timing) { selector.selectMode(mode) }
        render()
    }

    @objc private func restoreForConfiguration() {
        guard canRestoreForConfiguration, let selector = modeSelector else { return }
        beginExplicitRecovery { selector.restoreForConfiguration() }
    }

    @objc private func retryApplication() {
        let timing = SwitchTiming.enabled && modeSelector?.selectedMode != .internalOnly ? SwitchTiming(request: UUID()) : nil
        timing?.mark("retry_action")
        guard status.canRetryApplication, !recoveryInProgress, !confirmationInProgress, !terminationPending,
              let controller else { timing?.mark("rejected"); return }
        status = .applying
        render()
        SwitchTiming.$current.withValue(timing) { controller.retryApplication() }
    }

    @objc private func retryRecovery() {
        guard status.canRetryRecovery, !recoveryInProgress, !confirmationInProgress, !terminationPending else { return }
        let retryQuit = status == .quitFailed || status == .quitWaitingForDisplays
        if retryQuit, controller != nil, connectionRecoveryController == nil {
            requestTermination()
            return
        }
        beginExplicitRecovery(quitAfterRecovery: retryQuit) { [self] in
            if let controller {
                controller.recoverApplication()
            } else {
                startController(recoveryOnly: true)
            }
        }
    }

    private var connectionRecoveryController: (any ExternalConnectionRecoveryControlling)? {
        guard let owner = controller as? any ExternalConnectionRecoveryControlling,
              owner.hasExternalRecoveryOwner else { return nil }
        return owner
    }

    private func cancelConnectionRecovery() {
        guard connectionRecoveryRequest != nil else { return }
        connectionRecoveryConfirmation?.cancel()
        connectionRecoveryConfirmation = nil
        connectionRecoveryRequest = nil
        recoveryInProgress = false
    }

    private func beginExplicitRecovery(quitAfterRecovery: Bool = false, ordinaryRecovery: @escaping @MainActor () -> Void) {
        recoveryInProgress = true
        guard let owner = connectionRecoveryController else {
            self.quitAfterRecovery = quitAfterRecovery
            render()
            ordinaryRecovery()
            return
        }
        let request = UUID()
        connectionRecoveryRequest = request
        render()
        owner.prepareConnectionRecovery { [weak self] result in
            RunLoop.main.perform(inModes: [.common, .modalPanel]) { [weak self] in
                MainActor.assumeIsolated {
                    guard let self, self.connectionRecoveryRequest == request,
                          self.connectionRecoveryController === owner, !self.terminationPending else {
                        if case .success(let confirmation) = result { confirmation?.cancel() }
                        return
                    }
                    let confirmation: ExternalConnectionRecoveryConfirmation?
                    do { confirmation = try result.get() }
                    catch {
                        self.cancelConnectionRecovery()
                        self.render()
                        return
                    }
                    self.connectionRecoveryConfirmation = confirmation
                    let accepted = confirmation == nil || self.confirmConnectionRecovery()
                    // NSAlert runs a nested event loop; recheck the intent after the user's answer.
                    guard self.connectionRecoveryRequest == request,
                          self.connectionRecoveryController === owner, !self.terminationPending else {
                        confirmation?.cancel()
                        return
                    }
                    self.connectionRecoveryRequest = nil
                    self.connectionRecoveryConfirmation = nil
                    guard accepted else {
                        confirmation?.cancel()
                        self.recoveryInProgress = false
                        self.render()
                        return
                    }
                    self.quitAfterRecovery = quitAfterRecovery
                    self.render()
                    if let confirmation {
                        owner.recoverAfterConfirmingConnection(confirmation)
                    } else {
                        ordinaryRecovery()
                    }
                }
            }
        }
    }

    @objc private func openDisplaySettings() {
        guard !confirmationInProgress, connectionRecoveryRequest == nil else { return }
        guard let url = URL(string: "x-apple.systempreferences:com.apple.Displays-Settings.extension") else { return }
        openSettings(url)
    }

    @objc private func confirmCurrentConfiguration() {
        let canConfirm = (status.canConfirmConfiguration
            && !(modeSelector?.selectedMode == .externalOnly && status == .quitFailed))
            || (modeSelector?.selectedMode == .externalOnly && status == .manualConfiguration)
        guard canConfirm, !recoveryInProgress, !confirmationInProgress,
              !terminationPending, let controller else { return }
        confirmationInProgress = true
        render()
        controller.confirmCurrentConfiguration()
    }

    @objc private func quitApplication() {
        guard status.canQuit, !recoveryInProgress, !confirmationInProgress,
              !automationQuitScheduled, !terminationPending else { return }
        requestTermination()
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        print("处理正常退出请求")
        automationQuitScheduled = false
        guard !terminationPending else { return .terminateLater }
        if connectionRecoveryRequest != nil {
            cancelConnectionRecovery()
            render()
            return .terminateCancel
        }
        guard !recoveryInProgress, !confirmationInProgress else { return .terminateCancel }
        if automationQuitAction == quitClearedHelperFaultAction {
            // This session's recovery receipt was already issued after independent verification.
            return canQuitClearedHelperFault ? .terminateNow : .terminateCancel
        }
        guard let controller else {
            status = .quitFailed
            render()
            return .terminateCancel
        }
        let unplugQuit: InternalDisableBatchBudget.PhysicalUnplugQuit?
        if automationQuitAction == verifiedQuitAction {
            guard canQuitAfterPhysicalUnplug, let consumePhysicalUnplugQuit,
                  let request = try? consumePhysicalUnplugQuit() else { return .terminateCancel }
            unplugQuit = request
        } else {
            unplugQuit = nil
        }
        terminationPending = true
        status = .restoringAndQuitting
        render()
        let finished: @Sendable (Bool) -> Void = { [weak self] restored in
            // terminateLater 的嵌套事件循环不能再次排空当前主队列。
            RunLoop.main.perform(inModes: [.common, .modalPanel]) { [weak self] in
                MainActor.assumeIsolated {
                    guard let self else { return }
                    self.terminationPending = false
                    if !restored {
                        if self.status != .quitWaitingForDisplays {
                            self.status = .quitFailed
                        }
                        self.render()
                    }
                    print(restored ? "退出恢复已确认" : "退出恢复未完成")
                    self.replyTermination(restored)
                }
            }
        }
        if let unplugQuit {
            guard let coordinator = controller as? DisplayModeCoordinator else { finished(false); return .terminateLater }
            coordinator.quitAfterPhysicalUnplug(unplugQuit, completion: finished)
        } else {
            controller.quitApplication(completion: finished)
        }
        return .terminateLater
    }
}


extension MenuBarApplicationDelegate {
    private var canQuitAfterPhysicalUnplug: Bool {
        consumePhysicalUnplugQuit != nil && statusMode == .externalOnly && !automationQuitScheduled && !terminationPending
            && !recoveryInProgress && !confirmationInProgress && connectionRecoveryRequest == nil
            && (controller as? DisplayModeCoordinator)?.isReadyForPhysicalUnplugQuit == true
    }

    private var canQuitClearedHelperFault: Bool {
        guard status == .recoveryIncomplete, let verifyStoppedHelperFault,
              let coordinator = controller as? DisplayModeCoordinator else { return false }
        do {
            try verifyStoppedHelperFault()
            try coordinator.verifyClearedHelperFault()
            return true
        } catch { return false }
    }

    private var automationItems: [(String, NSMenuItem)] {
        var items = [(String, NSMenuItem)]()
        for item in modeItems {
            guard let mode = item.representedObject as? String else { continue }
            // The internal-only menu item toggles; expose its actual action, not a misleading mode setter.
            let action = mode == DisplayApplicationMode.internalOnly.rawValue
                ? (canRestoreForConfiguration ? "restore-external" : "disable-external") : "apply-" + mode
            items.append((action, item))
        }
        items += [("retry", retryItem), ("retry-recovery", recoverItem),
                  ("restore-for-configuration", restoreForConfigurationItem),
                  ("confirm-configuration", confirmItem), ("quit", quitItem)]
        return items.filter { !$0.1.isHidden && $0.1.isEnabled }
    }

    func automationReply(_ request: ApplicationAutomationRequest) -> ApplicationAutomationReply {
        render()
        let available = automationItems
        func reply(_ result: String) -> ApplicationAutomationReply {
            ApplicationAutomationReply(result: result, status: stateItem.title, actions: automationItems.map(\.0),
                sessionState: status, selectedMode: modeSelector?.selectedMode, stateMode: statusMode,
                requiresExplicitActivation: modeSelector?.requiresExplicitActivation,
                physicalUnplugQuitReady: consumePhysicalUnplugQuit != nil && verifiedQuitAction == quitRestoredUnplugAction
                    ? canQuitAfterPhysicalUnplug : nil,
                initialOwnerFaultQuitReady: consumePhysicalUnplugQuit != nil && verifiedQuitAction == quitRestoredInitialOwnerAction
                    ? canQuitAfterPhysicalUnplug : nil,
                wakeRestorationOwnerFaultQuitReady: consumePhysicalUnplugQuit != nil && verifiedQuitAction == quitRestoredWakeOwnerAction
                    ? canQuitAfterPhysicalUnplug : nil,
                wakeStates: wakeStates, firstBlockedState: firstBlockedState)
        }
        if let target = request.target, (try? ApplicationAutomationTarget.read(pid: getpid())) != target {
            return reply("target-mismatch")
        }
        var result = "status"
        if request.action == quitClearedHelperFaultAction {
            guard request.target != nil, available.map(\.0) == ["retry-recovery"],
                  canQuitClearedHelperFault else { return reply("unavailable") }
            automationQuitScheduled = true
            render()
            return reply("accepted")
        }
        if request.action == verifiedQuitAction {
            guard request.target != nil, canQuitAfterPhysicalUnplug else { return reply("unavailable") }
            automationQuitScheduled = true
            render()
            return reply("accepted")
        }
        if request.action != "status" {
            guard request.allowDisplayWrite else {
                return reply("authorization-required")
            }
            guard let item = available.first(where: { $0.0 == request.action })?.1,
                  let action = item.action else {
                return reply("unavailable")
            }
            // Physical connection confirmation remains a human dialog, never an implicit AI assertion.
            if connectionRecoveryController != nil {
                return reply("human-confirmation-required")
            }
            if request.action == "quit" {
                automationQuitScheduled = true
            } else {
                _ = perform(action, with: item)
            }
            result = "accepted"
        }
        render()
        return reply(result)
    }

    @objc nonisolated func handleAutomation(_ event: NSAppleEventDescriptor, withReplyEvent reply: NSAppleEventDescriptor) {
        guard let data = event.paramDescriptor(forKeyword: keyDirectObject)?.stringValue?.data(using: .utf8),
              data.count <= 4096,
              let request = try? JSONDecoder().decode(ApplicationAutomationRequest.self, from: data) else {
            reply.setParam(NSAppleEventDescriptor(string: "invalid-request"), forKeyword: keyErrorString)
            reply.setParam(NSAppleEventDescriptor(int32: -1700), forKeyword: keyErrorNumber)
            return
        }
        // In-process Apple Events may dispatch on the sender thread; UI state stays on the main actor.
        let result = Thread.isMainThread
            ? MainActor.assumeIsolated { automationReply(request) }
            : DispatchQueue.main.sync { automationReply(request) }
        if let encoded = try? JSONEncoder().encode(result) {
            reply.setParam(NSAppleEventDescriptor(string: String(decoding: encoded, as: UTF8.self)), forKeyword: keyDirectObject)
        }
        if ["quit", quitClearedHelperFaultAction, verifiedQuitAction].contains(request.action), result.result == "accepted" {
            // Return the Apple Event reply before AppKit enters its modal termination loop.
            DispatchQueue.main.async { [weak self] in
                guard let self, self.automationQuitScheduled else { return }
                self.automationQuitScheduled = false
                self.automationQuitAction = request.action
                defer { self.automationQuitAction = nil }
                self.render()
                self.requestTermination()
            }
        }
    }
}
