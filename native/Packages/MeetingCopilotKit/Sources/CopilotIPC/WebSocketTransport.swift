import Foundation

public enum WebSocketTransportMessage: Sendable, Equatable {
    case text(String)
    case binary(Data)
}

public enum WebSocketTransportError: Error, Sendable, Equatable {
    case invalidEndpoint
    case notConnected
    case closed
    case unexpectedMessage
}

public protocol WebSocketTransporting: Sendable {
    func connect(endpoint: URL, sessionToken: Data) async throws
    func send(_ message: WebSocketTransportMessage) async throws
    func receive() async throws -> WebSocketTransportMessage
    func close() async
}

public actor WebSocketTransport: WebSocketTransporting {
    public static let origin = "copilot://native"
    public static let subprotocolName = "ai-meeting-copilot.v1"

    private let session: URLSession
    private var task: URLSessionWebSocketTask?

    public init(session: URLSession? = nil) {
        if let session {
            self.session = session
        } else {
            let configuration = URLSessionConfiguration.ephemeral
            configuration.urlCache = nil
            configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
            self.session = URLSession(configuration: configuration)
        }
    }

    public func connect(endpoint: URL, sessionToken: Data) async throws {
        guard Self.isLoopback(endpoint), task == nil else {
            throw WebSocketTransportError.invalidEndpoint
        }
        var request = URLRequest(url: endpoint)
        request.setValue(Self.origin, forHTTPHeaderField: "Origin")
        request.setValue(Self.subprotocolName, forHTTPHeaderField: "Sec-WebSocket-Protocol")
        request.setValue(
            "Bearer \(Self.base64URL(sessionToken))",
            forHTTPHeaderField: "Authorization"
        )
        let task = session.webSocketTask(with: request)
        self.task = task
        task.resume()
    }

    public func send(_ message: WebSocketTransportMessage) async throws {
        guard let task else { throw WebSocketTransportError.notConnected }
        switch message {
        case let .text(value):
            try await task.send(.string(value))
        case let .binary(value):
            try await task.send(.data(value))
        }
    }

    public func receive() async throws -> WebSocketTransportMessage {
        guard let task else { throw WebSocketTransportError.notConnected }
        switch try await task.receive() {
        case let .string(value): return .text(value)
        case let .data(value): return .binary(value)
        @unknown default: throw WebSocketTransportError.unexpectedMessage
        }
    }

    public func close() async {
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
    }

    public static func isLoopback(_ endpoint: URL) -> Bool {
        guard endpoint.scheme == "ws", endpoint.user == nil, endpoint.password == nil,
              endpoint.fragment == nil, endpoint.port != nil else { return false }
        return endpoint.host == "127.0.0.1" || endpoint.host == "[::1]" || endpoint.host == "::1"
    }

    public static func base64URL(_ bytes: Data) -> String {
        bytes.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }
}
