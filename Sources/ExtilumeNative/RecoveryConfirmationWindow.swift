import AppKit

private final class BatchConfirmationButton: NSButton {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { isEnabled }
}

@MainActor
final class RecoveryConfirmationWindowController: NSWindowController, NSWindowDelegate {
    let verificationView = NSView(frame: NSRect(x: 0, y: 0, width: 480, height: 320))
    let confirmButton: NSButton
    let endButton = NSButton(title: "关闭", target: nil, action: nil)
    let statusLabel = NSTextField(wrappingLabelWithString: "等待人工确认 · 尚未记录")
    private(set) var recorded = false
    private let record: () throws -> Void
    private let finish: () -> Void
    private var attempted = false
    private var finished = false
    private let batch: Bool
    private var presented = false
    private var onPresented: (() throws -> Void)?

    init(waitForReadback: Bool = false, record: @escaping () throws -> Void, finish: @escaping () -> Void) {
        confirmButton = waitForReadback
            ? BatchConfirmationButton(title: "确认双屏可用，未使用救援", target: nil, action: nil)
            : NSButton(title: "内屏和桌面已恢复可用", target: nil, action: nil)
        self.batch = waitForReadback
        self.record = record
        self.finish = finish
        super.init(window: nil)
        if waitForReadback {
            verificationView.setFrameSize(NSSize(width: 480, height: 220))
            endButton.title = "取消本次确认"
            confirmButton.isEnabled = false
            statusLabel.stringValue = "请保持双屏，等待独立读回完成"
        }
        buildView()
    }

    func presentBatchRecovery(onPresented: @escaping () throws -> Void) {
        guard batch, !finished, !attempted, !presented, self.onPresented == nil else { return }
        self.onPresented = onPresented
        statusLabel.stringValue = "正在显示确认窗口…"
        if window == nil { loadWindow() }
        refreshBatchWindow()
    }

    static func placement(size: NSSize, screens: [(visible: NSRect, external: Bool)]) -> (screen: NSRect, origin: NSPoint)? {
        guard screens.count == 2, screens.contains(where: { !$0.external }),
              let screen = screens.first(where: { $0.external })?.visible,
              screen.width >= size.width, screen.height >= size.height else { return nil }
        return (screen, NSPoint(x: floor(screen.midX - size.width / 2), y: floor(screen.midY - size.height / 2)))
    }

    private func placement(for window: NSWindow) -> (screen: NSRect, origin: NSPoint)? {
        let current = NSScreen.screens
        let screens = current.compactMap { screen -> (NSRect, Bool)? in
            guard let id = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? CGDirectDisplayID,
                  CGDisplayIsActive(id) != 0, CGDisplayIsAsleep(id) == 0, CGDisplayIsInMirrorSet(id) == 0 else { return nil }
            return (screen.visibleFrame, CGDisplayIsBuiltin(id) == 0)
        }
        guard screens.count == current.count else { return nil }
        return Self.placement(size: window.frame.size, screens: screens)
    }

    private func isPresented(_ window: NSWindow, on screen: NSRect) -> Bool {
        window.isVisible && window.isOnActiveSpace && screen.contains(window.frame) && window.occlusionState.contains(.visible)
    }

    private func refreshBatchWindow() {
        guard !finished, !attempted, let window else { return }
        // AppKit publishes screen layout and occlusion asynchronously during recovery.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { [weak self] in self?.refreshBatchWindow() }
        guard let target = placement(for: window) else {
            confirmButton.isEnabled = false
            if window.isVisible { window.orderOut(nil) }
            return
        }
        if !isPresented(window, on: target.screen) {
            confirmButton.isEnabled = false
            window.setFrameOrigin(target.origin)
            window.orderFrontRegardless()
            return
        }
        if let onPresented {
            do { try onPresented() }
            catch { endRecording(); return }
            self.onPresented = nil
            presented = true
            statusLabel.stringValue = "等待人工确认 · 尚未记录"
        }
        confirmButton.isEnabled = presented && !finished && !attempted
    }

    required init?(coder: NSCoder) { nil }

    override func showWindow(_ sender: Any?) {
        guard !batch else { return }
        if window == nil { loadWindow() }
        super.showWindow(sender)
    }

    override func loadWindow() {
        let window: NSWindow
        if batch {
            let panel = NSPanel(contentRect: verificationView.frame, styleMask: [.titled, .closable, .nonactivatingPanel],
                                backing: .buffered, defer: false)
            panel.level = .floating
            panel.becomesKeyOnlyIfNeeded = true
            panel.hidesOnDeactivate = false
            panel.collectionBehavior = [.canJoinAllSpaces, .canJoinAllApplications, .fullScreenAuxiliary]
            window = panel
        } else {
            window = NSWindow(contentRect: verificationView.frame, styleMask: [.titled, .closable], backing: .buffered, defer: false)
        }
        window.title = "恢复可用人工确认"
        window.isReleasedWhenClosed = false
        window.contentView = verificationView
        window.delegate = self
        self.window = window
    }

    private func buildView() {
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 16
        stack.translatesAutoresizingMaskIntoConstraints = false
        verificationView.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: verificationView.leadingAnchor, constant: 24),
            stack.trailingAnchor.constraint(equalTo: verificationView.trailingAnchor, constant: -24),
            stack.topAnchor.constraint(equalTo: verificationView.topAnchor, constant: 24),
            stack.bottomAnchor.constraint(lessThanOrEqualTo: verificationView.bottomAnchor, constant: -24)
        ])
        func label(_ text: String, font: NSFont = .systemFont(ofSize: 13)) -> NSTextField {
            let field = NSTextField(wrappingLabelWithString: text)
            field.font = font
            stack.addArrangedSubview(field)
            field.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            return field
        }
        if batch {
            _ = label("内屏和外屏都能正常使用吗？", font: .systemFont(ofSize: 21, weight: .semibold))
            _ = label("请检查两屏桌面。画面异常、无法操作或用过救援时，请取消。")
            confirmButton.controlSize = .large
            confirmButton.bezelColor = .controlAccentColor
        } else {
            _ = label("恢复可用人工确认", font: .systemFont(ofSize: 21, weight: .semibold))
            _ = label("请在实际看到内屏及本次应恢复的桌面均可正常操作后，点击下方按钮。点击时记录一次人工确认时刻，并关闭窗口。")
            let disclosure = label("此记录仅代表人工观察；显示配置仍需独立核验，故障恢复耗时仍需单独评估。")
            disclosure.textColor = .secondaryLabelColor
        }
        confirmButton.bezelStyle = .rounded
        confirmButton.target = self
        confirmButton.action = #selector(confirmRecovery)
        confirmButton.keyEquivalent = ""
        confirmButton.setAccessibilityHelp(batch ? "确认双屏均可正常操作且未使用救援，记录人工确认时刻。" : "确认内屏及本次应恢复的桌面均可正常操作后，记录当前人工确认时刻。")
        statusLabel.font = .systemFont(ofSize: 13, weight: .medium)
        endButton.bezelStyle = .rounded
        endButton.target = self
        endButton.action = #selector(endRecording)
        if batch {
            let actions = NSStackView(views: [confirmButton, endButton])
            actions.spacing = 12
            stack.addArrangedSubview(actions)
            statusLabel.textColor = .secondaryLabelColor
        } else {
            stack.addArrangedSubview(confirmButton)
        }
        stack.addArrangedSubview(statusLabel)
        statusLabel.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        if !batch { stack.addArrangedSubview(endButton) }
    }

    @objc private func confirmRecovery() {
        guard confirmButton.isEnabled, !attempted, !finished else { return }
        if batch {
            guard presented, let panel = verificationView.window as? NSPanel,
                  let target = placement(for: panel), isPresented(panel, on: target.screen) else { return }
        }
        attempted = true
        confirmButton.isEnabled = false
        verificationView.window?.makeFirstResponder(nil)
        do {
            try record()
            recorded = true
            statusLabel.stringValue = "已记录人工确认时刻"
            endRecording()
        } catch {
            statusLabel.stringValue = "记录失败，无法再次确认。请关闭窗口并检查本次结果。"
            NSAccessibility.post(element: statusLabel, notification: .valueChanged)
        }
    }

    @objc private func endRecording() {
        finishOnce()
        verificationView.window?.close()
    }

    func windowWillClose(_ notification: Notification) { finishOnce() }

    private func finishOnce() {
        guard !finished else { return }
        finished = true
        onPresented = nil
        confirmButton.isEnabled = false
        finish()
    }
}
