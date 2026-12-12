import ExtilumeCore
import Foundation

enum WakeExternalMismatch: String, Error {
    case displaySet = "wake-display-set"
    case identity = "wake-external-identity"
    case inactive = "wake-external-inactive"
    case mode = "wake-external-mode"
    case layout = "wake-external-layout"
}

// Only a previously confirmed, write-free C can authorize read-only wake waiting.
struct InternalWakeTopologyReadiness {
    let record: RecoveryRecord
    let snapshot: Snapshot

    init(record: RecoveryRecord, snapshot: Snapshot) throws {
        try record.validate()
        guard record.phase == .owned, !record.requiresRecovery, !record.sourceUnresolved,
              record.externalDisplay == nil,
              let internalDisplay = record.internalDisplay, internalDisplay.baseline,
              internalDisplay.hardwareIdentity != nil,
              snapshot.assessment.isSupported, snapshot.displays.count == 2,
              snapshot.displays.filter({ $0.identity == .physical }).count == 1,
              snapshot.displays.allSatisfy({ $0.isActive && $0.isOnline && !$0.isMirrored }),
              try snapshot.layout() == record.baseline else { throw RecoveryError.unresolvedSource }
        _ = try snapshot.builtInDisplay(identity: internalDisplay.identity)
        self.record = record
        self.snapshot = snapshot
    }

    func isWaiting(current: Snapshot, internalState: InternalDisplayState, record: RecoveryRecord,
                   pausedReadiness: Bool = false) throws -> Bool {
        guard record == self.record, let responsibility = record.internalDisplay,
              internalState.matches(identity: responsibility.identity, hardwareIdentity: responsibility.hardwareIdentity),
              internalState.isEnabled else { throw RecoveryError.identityConflict }
        let expected = try snapshot.builtInDisplay(identity: responsibility.identity)
        let actual = try current.builtInDisplay(identity: responsibility.identity)
        guard actual == expected, actual.id == internalState.id,
              actual.isActive == internalState.isActive, actual.isOnline == internalState.isOnline else {
            throw RecoveryError.identityConflict
        }
        if current.displays.count == 1 { return true }
        guard current.displays.count == snapshot.displays.count,
              let external = current.displays.first(where: { $0.identity != .builtIn }),
              let original = snapshot.displays.first(where: { $0.identity == .physical }) else {
            throw WakeExternalMismatch.displaySet
        }
        guard external.identity == .physical, external.identityUUID == original.identityUUID,
              external.id == original.id else { throw WakeExternalMismatch.identity }
        // 同一外屏重新协商期间只等待，绝不采纳中间模式或坐标。
        if pausedReadiness, !external.isMirrored, !external.isMain, external != original { return true }
        guard external.isOnline, external.isActive else { throw WakeExternalMismatch.inactive }
        guard external.mode == original.mode else { throw WakeExternalMismatch.mode }
        guard external == original, try current.layout() == record.baseline else { throw WakeExternalMismatch.layout }
        return false
    }

    func verifyComplete(current: Snapshot, record: RecoveryRecord) throws {
        guard record == self.record, !record.requiresRecovery, !record.sourceUnresolved,
              current == snapshot else { throw RecoveryError.identityConflict }
    }
}

struct InternalNormalWakeReapplication {
    let epoch: UUID
    let topology: InternalWakeTopologyReadiness
    let verifiedAt: UInt64

    func verify(current: Snapshot, record: RecoveryRecord, epoch: UUID) throws {
        guard epoch == self.epoch else { throw InternalControlCancellation.pauseRequested }
        try topology.verifyComplete(current: current, record: record)
    }

    func verifyPrepared(_ prepared: RecoveryRecord, epoch: UUID) throws {
        guard epoch == self.epoch else { throw InternalControlCancellation.pauseRequested }
        guard prepared.session == topology.record.session, prepared.baseline == topology.record.baseline,
              prepared.generation > topology.record.generation,
              prepared.generation - topology.record.generation == 1 else { throw RecoveryError.identityConflict }
    }
}
