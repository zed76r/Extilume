import AppKit
import XCTest
@testable import ExtilumeNative

@MainActor
final class RecoveryConfirmationWindowTests: XCTestCase {
    func testBatchPlacementPrefersFittingExternalScreenAndRecomputesAfterDisconnect() async throws {
        let size = NSSize(width: 480, height: 250)
        let external = NSRect(x: -1600, y: -100, width: 1600, height: 900)
        let builtIn = NSRect(x: 0, y: 25, width: 1200, height: 800)
        let placement = RecoveryConfirmationWindowController.placement
        let left = try XCTUnwrap(placement(size, [(builtIn, false), (external, true)]))
        XCTAssertEqual(left.origin, NSPoint(x: -1040, y: 225))
        XCTAssertTrue(left.screen.contains(NSRect(origin: left.origin, size: size)))
        XCTAssertNil(placement(size, [(builtIn, false), (.zero, true)]))
        XCTAssertNil(placement(size, [(builtIn, false)]))
        XCTAssertNil(placement(size, [(external, true)]))
        XCTAssertNil(placement(size, [(external, true), (builtIn, true)]))
        XCTAssertNil(placement(size, [(builtIn, false), (external, true), (external, true)]))
        XCTAssertNil(placement(size, []))
        XCTAssertNil(placement(size, [(builtIn, false), (NSRect(x: 0, y: 0, width: 479, height: 800), true)]))
    }

    func testCancelledBatchIgnoresLatePresentationWithoutOpeningWindow() async {
        let controller = RecoveryConfirmationWindowController(waitForReadback: true, record: { XCTFail() }, finish: {})
        XCTAssertTrue(controller.confirmButton.keyEquivalent.isEmpty)
        XCTAssertFalse(controller.confirmButton.acceptsFirstMouse(for: nil))
        controller.windowWillClose(Notification(name: NSWindow.willCloseNotification))
        controller.presentBatchRecovery { XCTFail() }
        XCTAssertNil(controller.window)
        XCTAssertFalse(controller.confirmButton.isEnabled)
    }

    func testBatchRequiresAVisiblePanelEvenIfTheButtonWasEnabledDirectly() async throws {
        var calls = 0
        var finishes = 0
        let controller = RecoveryConfirmationWindowController(waitForReadback: true, record: { calls += 1 }, finish: { finishes += 1 })
        XCTAssertFalse(controller.confirmButton.isEnabled)
        controller.showWindow(nil)
        XCTAssertNil(controller.window)
        controller.confirmButton.isEnabled = true
        XCTAssertTrue(controller.confirmButton.acceptsFirstMouse(for: nil))
        _ = controller.perform(NSSelectorFromString("confirmRecovery"))
        XCTAssertEqual(calls, 0)
        controller.loadWindow()
        let panel = try XCTUnwrap(controller.window as? NSPanel)
        XCTAssertFalse(panel.isVisible)
        XCTAssertTrue(panel.styleMask.contains(.nonactivatingPanel))
        XCTAssertTrue(panel.becomesKeyOnlyIfNeeded)
        XCTAssertEqual(panel.level, .floating)
        XCTAssertNil(panel.defaultButtonCell)
        _ = controller.perform(NSSelectorFromString("confirmRecovery"))
        XCTAssertEqual(calls, 0)
        controller.endButton.performClick(nil)
        controller.presentBatchRecovery { XCTFail() }
        XCTAssertEqual(finishes, 1)
        XCTAssertFalse(controller.confirmButton.isEnabled)
        XCTAssertFalse(controller.recorded)
    }

    func testLoadingDoesNotRecordOrProvideDefaultConfirmation() async throws {
        var calls = 0
        var finishes = 0
        let controller = RecoveryConfirmationWindowController(record: { calls += 1 }, finish: { finishes += 1 })
        XCTAssertNil(controller.window)
        controller.loadWindow()
        let window = try XCTUnwrap(controller.window)
        XCTAssertFalse(window.isVisible)
        XCTAssertFalse(window.isReleasedWhenClosed)
        XCTAssertTrue(window.contentView === controller.verificationView)
        XCTAssertTrue(window.delegate === controller)
        XCTAssertNil(window.defaultButtonCell)
        XCTAssertTrue(controller.confirmButton.keyEquivalent.isEmpty)
        XCTAssertFalse(controller.recorded)
        XCTAssertEqual(calls, 0)
        XCTAssertEqual(finishes, 0)
    }

    func testConfirmationRecordsSynchronouslyOnceAndFinishesAutomatically() async {
        var calls = 0
        var finishes = 0
        let controller = RecoveryConfirmationWindowController(record: { calls += 1 }, finish: { finishes += 1 })
        controller.confirmButton.performClick(nil)
        XCTAssertEqual(calls, 1)
        XCTAssertTrue(controller.recorded)
        XCTAssertEqual(finishes, 1)
        XCTAssertFalse(controller.confirmButton.isEnabled)
        controller.confirmButton.performClick(nil)
        controller.endButton.performClick(nil)
        controller.windowWillClose(Notification(name: NSWindow.willCloseNotification))
        XCTAssertEqual(calls, 1)
        XCTAssertEqual(finishes, 1)
    }

    func testCancelAndWindowCloseNeverRecordAndFinishOnce() async {
        for cancelWithButton in [true, false] {
            var calls = 0
            var finishes = 0
            let controller = RecoveryConfirmationWindowController(record: { calls += 1 }, finish: { finishes += 1 })
            if cancelWithButton {
                controller.endButton.performClick(nil)
            } else {
                controller.windowWillClose(Notification(name: NSWindow.willCloseNotification))
            }
            controller.confirmButton.performClick(nil)
            controller.endButton.performClick(nil)
            controller.windowWillClose(Notification(name: NSWindow.willCloseNotification))
            XCTAssertEqual(calls, 0)
            XCTAssertEqual(finishes, 1)
            XCTAssertFalse(controller.recorded)
            XCTAssertFalse(controller.confirmButton.isEnabled)
        }
    }

    func testFailureCannotRetryAndDoesNotExposeOriginalError() async {
        var calls = 0
        var finishes = 0
        let controller = RecoveryConfirmationWindowController(record: {
            calls += 1
            throw NSError(domain: "private-detail", code: 1, userInfo: [NSLocalizedDescriptionKey: "private-detail"])
        }, finish: { finishes += 1 })
        controller.confirmButton.performClick(nil)
        XCTAssertEqual(calls, 1)
        XCTAssertFalse(controller.recorded)
        XCTAssertFalse(controller.confirmButton.isEnabled)
        XCTAssertEqual(finishes, 0)
        XCTAssertEqual(controller.statusLabel.stringValue, "记录失败，无法再次确认。请关闭窗口并检查本次结果。")
        controller.confirmButton.performClick(nil)
        XCTAssertEqual(calls, 1)
        controller.endButton.performClick(nil)
        controller.endButton.performClick(nil)
        controller.windowWillClose(Notification(name: NSWindow.willCloseNotification))
        XCTAssertEqual(finishes, 1)
    }
}
