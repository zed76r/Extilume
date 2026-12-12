import ExtilumeNative
import Darwin
import Foundation

setlinebuf(stdout)

if CommandLine.arguments.dropFirst().elementsEqual(["--batch-observer-check"]) {
    // Exercise the signed image and worker's parent check without starting any controller.
    let parent = getppid()
    print("ready")
    guard readLine() == "verify", parent > 1, getppid() == parent else { exit(EXIT_FAILURE) }
    print("verified")
    guard readLine() == "finish", getppid() == parent else { exit(EXIT_FAILURE) }
} else if runApplicationAutomationIfRequested() {
    // The client addresses the existing App without starting a session.
} else if runInternalApplicationWorkerIfRequested() {
    // The private session owner runs independently of the menu process.
} else if ["--display-snapshot", "--active-display-snapshot", "--internal-display-snapshot", "--external-display-snapshot", "--external-recovery-snapshot", "--external-display-input", "--display-guard"]
    .contains(CommandLine.arguments.dropFirst().first ?? "") {
    runDisplayProbe()
} else {
    do {
        try runMenuBarApplication()
    } catch {
        FileHandle.standardError.write(Data("启动失败：无法安全启动 Extilume。\n".utf8))
        exit(EXIT_FAILURE)
    }
}
