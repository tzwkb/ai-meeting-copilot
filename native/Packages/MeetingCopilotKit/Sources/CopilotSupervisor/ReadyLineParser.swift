import Foundation

public enum RuntimeValidationStatus: String, Sendable, Equatable, Codable {
    case finalValidated = "final_validated"
    case provisionalUnvalidated = "provisional_unvalidated"
}

public struct ServiceReadyLine: Sendable, Equatable {
    public let port: UInt16
    public let protocolVersion: Int
    public let runtimeValidationStatus: RuntimeValidationStatus
    public let serviceProcessIdentifier: Int32
}

public enum ReadyLineParserError: Error, Sendable, Equatable {
    case invalidEncoding
    case invalidShape
    case unsupportedProtocol
    case invalidPort
    case invalidServiceProcessIdentifier
}

public enum ReadyLineParser {
    private struct Payload: Decodable {
        let type: String
        let port: Int
        let protocolVersion: Int
        let runtimeValidationStatus: RuntimeValidationStatus
        let serviceProcessIdentifier: Int64

        enum CodingKeys: String, CodingKey, CaseIterable {
            case type, port
            case protocolVersion = "protocol_version"
            case runtimeValidationStatus = "runtime_validation_status"
            case serviceProcessIdentifier = "service_process_id"
        }

        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            guard Set(container.allKeys) == Set(CodingKeys.allCases) else {
                throw ReadyLineParserError.invalidShape
            }
            type = try container.decode(String.self, forKey: .type)
            port = try container.decode(Int.self, forKey: .port)
            protocolVersion = try container.decode(Int.self, forKey: .protocolVersion)
            runtimeValidationStatus = try container.decode(
                RuntimeValidationStatus.self,
                forKey: .runtimeValidationStatus
            )
            serviceProcessIdentifier = try container.decode(
                Int64.self,
                forKey: .serviceProcessIdentifier
            )
        }
    }

    public static func parse(_ line: String) throws -> ServiceReadyLine {
        guard !line.contains("\n"), !line.contains("\r"),
              let data = line.data(using: .utf8) else {
            throw ReadyLineParserError.invalidEncoding
        }
        let expectedKeys = Set([
            "type", "port", "protocol_version", "runtime_validation_status",
            "service_process_id",
        ])
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == expectedKeys else {
            throw ReadyLineParserError.invalidShape
        }
        let payload: Payload
        do {
            payload = try JSONDecoder().decode(Payload.self, from: data)
        } catch let error as ReadyLineParserError {
            throw error
        } catch {
            throw ReadyLineParserError.invalidShape
        }
        guard payload.type == "ready" else { throw ReadyLineParserError.invalidShape }
        guard payload.protocolVersion == 1 else {
            throw ReadyLineParserError.unsupportedProtocol
        }
        guard let port = UInt16(exactly: payload.port), port > 0 else {
            throw ReadyLineParserError.invalidPort
        }
        guard let serviceProcessIdentifier = Int32(exactly: payload.serviceProcessIdentifier),
              serviceProcessIdentifier > 0 else {
            throw ReadyLineParserError.invalidServiceProcessIdentifier
        }
        return ServiceReadyLine(
            port: port,
            protocolVersion: payload.protocolVersion,
            runtimeValidationStatus: payload.runtimeValidationStatus,
            serviceProcessIdentifier: serviceProcessIdentifier
        )
    }
}
