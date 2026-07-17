import Foundation
import CopilotCore

public typealias AudioFrameHeader = CopilotCore.AudioFrameHeader

public enum BinaryAudioCodecError: Error, Equatable {
    case invalidHeaderLength
    case unsupportedFrame
    case invalidChannelOrFlags
    case invalidPayloadShape
    case invalidMessageLength
}

public enum BinaryAudioCodec {
    public static let headerSize = 32
    public static let allowedFlags: UInt16 = 0x0007

    public static func encode(_ header: AudioFrameHeader) throws -> Data {
        guard header.flags & ~allowedFlags == 0 else {
            throw BinaryAudioCodecError.invalidChannelOrFlags
        }
        guard header.channel != .me || header.flags & AudioFrameFlag.noTrigger.rawValue != 0 else {
            throw BinaryAudioCodecError.invalidChannelOrFlags
        }
        guard header.sampleCount == 320,
              header.payloadBytes == 640,
              header.payloadBytes == header.sampleCount * 2 else {
            throw BinaryAudioCodecError.invalidPayloadShape
        }
        var data = Data("AMCP".utf8)
        data.append(UInt8(BuildIdentity.protocolVersion))
        data.append(channelCode(header.channel))
        appendBigEndian(header.flags, to: &data)
        appendBigEndian(header.sequence, to: &data)
        appendBigEndian(header.captureMonotonicNanos, to: &data)
        appendBigEndian(header.sampleCount, to: &data)
        appendBigEndian(header.payloadBytes, to: &data)
        return data
    }

    public static func decode(_ data: Data) throws -> AudioFrameHeader {
        guard data.count == headerSize else {
            throw BinaryAudioCodecError.invalidHeaderLength
        }
        let bytes = [UInt8](data)
        guard Array(bytes[0..<4]) == Array("AMCP".utf8),
              bytes[4] == UInt8(BuildIdentity.protocolVersion) else {
            throw BinaryAudioCodecError.unsupportedFrame
        }
        guard let channel = channel(bytes[5]) else {
            throw BinaryAudioCodecError.invalidChannelOrFlags
        }
        let flags: UInt16 = readBigEndian(bytes, offset: 6)
        guard flags & ~allowedFlags == 0 else {
            throw BinaryAudioCodecError.invalidChannelOrFlags
        }
        guard channel != .me || flags & AudioFrameFlag.noTrigger.rawValue != 0 else {
            throw BinaryAudioCodecError.invalidChannelOrFlags
        }
        let sequence: UInt64 = readBigEndian(bytes, offset: 8)
        let captureNanos: UInt64 = readBigEndian(bytes, offset: 16)
        let sampleCount: UInt32 = readBigEndian(bytes, offset: 24)
        let payloadBytes: UInt32 = readBigEndian(bytes, offset: 28)
        guard sampleCount == 320,
              payloadBytes == 640,
              payloadBytes == sampleCount * 2 else {
            throw BinaryAudioCodecError.invalidPayloadShape
        }
        return AudioFrameHeader(
            channel: channel,
            flags: flags,
            sequence: sequence,
            captureMonotonicNanos: captureNanos,
            sampleCount: sampleCount,
            payloadBytes: payloadBytes
        )
    }

    public static func decodeFrame(_ message: Data) throws -> (AudioFrameHeader, Data) {
        guard message.count >= headerSize else {
            throw BinaryAudioCodecError.invalidMessageLength
        }
        let header = try decode(message.prefix(headerSize))
        guard message.count == headerSize + Int(header.payloadBytes) else {
            throw BinaryAudioCodecError.invalidMessageLength
        }
        return (header, message.dropFirst(headerSize))
    }

    private static func channelCode(_ channel: AudioChannel) -> UInt8 {
        switch channel {
        case .remote: 1
        case .me: 2
        }
    }

    private static func channel(_ code: UInt8) -> AudioChannel? {
        switch code {
        case 1: .remote
        case 2: .me
        default: nil
        }
    }

    private static func appendBigEndian<T: FixedWidthInteger>(_ value: T, to data: inout Data) {
        var bigEndian = value.bigEndian
        withUnsafeBytes(of: &bigEndian) { data.append(contentsOf: $0) }
    }

    private static func readBigEndian<T: FixedWidthInteger>(
        _ bytes: [UInt8],
        offset: Int
    ) -> T {
        var value: T = 0
        for byte in bytes[offset..<(offset + MemoryLayout<T>.size)] {
            value = (value << 8) | T(byte)
        }
        return value
    }
}
