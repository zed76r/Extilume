import ExtilumeCore
import Foundation

struct SwitchTiming: Sendable {
    struct Marker: Encodable, Sendable {
        let type = "display-switch"
        let request: UUID?
        let continuousNs: UInt64
        let pid: pid_t
        let peer: pid_t?
        let stage: String
        let failure: String?
    }

    @TaskLocal static var current: SwitchTiming?
    static let enabled = ProcessInfo.processInfo.environment["EXTILUME_SWITCH_TIMING"] == "1"
    static let process = enabled ? SwitchTiming(request: nil) : nil
    let request: UUID?
    var emit: @Sendable (Marker) -> Void = { marker in
        if let data = try? JSONEncoder().encode(marker) {
            print(String(decoding: data, as: UTF8.self))
        }
    }

    func mark(_ stage: String, peer: pid_t? = nil, error: Error? = nil, at time: UInt64? = nil) {
        guard let now = try? time ?? ContinuousClock.nanoseconds() else { return }
        emit(Marker(request: request, continuousNs: now, pid: getpid(), peer: peer,
                    stage: stage, failure: error.map(snapshotWitnessFailureCode)))
    }

    // GCD 不自动继承 TaskLocal，捕获入队时的请求，避免旧任务借用新请求。
    static func carry(_ work: @escaping @Sendable () -> Void) -> @Sendable () -> Void {
        let timing = current
        return { $current.withValue(timing, operation: work) }
    }
}

func traceSwitch(_ stage: String, peer: pid_t? = nil, error: Error? = nil) {
    (SwitchTiming.current ?? SwitchTiming.process)?.mark(stage, peer: peer, error: error)
}
