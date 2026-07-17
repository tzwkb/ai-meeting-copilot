import CopilotCore
import Foundation

public enum ControlMessageCodecError: Error, Sendable, Equatable {
    case payloadTooLarge
    case invalidUTF8
    case invalidControlMessage
}

public struct ControlMessageCodec: Sendable {
    public let maximumPayloadBytes: Int

    public init(maximumPayloadBytes: Int = 256 * 1_024) {
        precondition(maximumPayloadBytes > 0)
        self.maximumPayloadBytes = maximumPayloadBytes
    }

    public func encode(_ command: ClientCommand) throws -> String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let data = try encoder.encode(command)
        guard data.count <= maximumPayloadBytes else {
            throw ControlMessageCodecError.payloadTooLarge
        }
        guard let value = String(data: data, encoding: .utf8) else {
            throw ControlMessageCodecError.invalidUTF8
        }
        return value
    }

    public func decodeServerEvent(_ value: String) throws -> ServerEvent {
        guard let data = value.data(using: .utf8) else {
            throw ControlMessageCodecError.invalidUTF8
        }
        guard data.count <= maximumPayloadBytes else {
            throw ControlMessageCodecError.payloadTooLarge
        }
        do {
            return try JSONDecoder().decode(ServerEvent.self, from: data)
        } catch {
            throw ControlMessageCodecError.invalidControlMessage
        }
    }
}
