import AVFAudio
import Foundation

private final class ConverterInputSupply: @unchecked Sendable {
    private let buffer: AVAudioPCMBuffer
    private let lock = NSLock()
    private var supplied = false

    init(buffer: AVAudioPCMBuffer) {
        self.buffer = buffer
    }

    func next(
        status: UnsafeMutablePointer<AVAudioConverterInputStatus>
    ) -> AVAudioBuffer? {
        lock.lock()
        defer { lock.unlock() }
        guard !supplied else {
            status.pointee = .noDataNow
            return nil
        }
        supplied = true
        status.pointee = .haveData
        return buffer
    }
}

public enum AudioFrameConverterError: Error, Sendable, Equatable {
    case unsupportedInputFormat
    case invalidInputPlanes
    case conversionFailed(String)
    case missingOutputData
}

public final class AudioFrameConverter {
    private struct FormatIdentity: Equatable {
        let sampleRate: Double
        let formatID: AudioFormatID
        let formatFlags: AudioFormatFlags
        let bytesPerFrame: UInt32
        let channels: UInt32
        let bitsPerChannel: UInt32

        init(_ format: AudioStreamBasicDescription) {
            sampleRate = format.mSampleRate
            formatID = format.mFormatID
            formatFlags = format.mFormatFlags
            bytesPerFrame = format.mBytesPerFrame
            channels = format.mChannelsPerFrame
            bitsPerChannel = format.mBitsPerChannel
        }
    }

    private let outputFormat: AVAudioFormat
    private var converter: AVAudioConverter?
    private var inputIdentity: FormatIdentity?
    private var pendingBytes: [UInt8] = []
    private var pendingCaptureNanos: UInt64?
    private var lastInputEndNanos: UInt64?

    public private(set) var generation: UInt64 = 0

    public init() {
        guard let format = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: Double(AudioFrame.sampleRate),
            channels: 1,
            interleaved: true
        ) else {
            preconditionFailure("16-kHz mono S16LE must be supported")
        }
        outputFormat = format
    }

    public func convert(_ frame: RealtimeIngressFrame) throws -> [ConvertedAudioFrame] {
        let inputBuffer = try makeInputBuffer(frame)
        let activeConverter = try prepareConverter(for: inputBuffer.format)
        updateTimeline(frame, frameCount: inputBuffer.frameLength)
        if pendingCaptureNanos == nil {
            pendingCaptureNanos = frame.captureTimestampNanoseconds
        }
        let ratio = outputFormat.sampleRate / inputBuffer.format.sampleRate
        let estimatedFrames = ceil(Double(inputBuffer.frameLength) * ratio) + 64
        let capacity = AVAudioFrameCount(max(estimatedFrames, Double(AudioFrame.samplesPerFrame)))
        guard let outputBuffer = AVAudioPCMBuffer(pcmFormat: outputFormat, frameCapacity: capacity) else {
            throw AudioFrameConverterError.unsupportedInputFormat
        }

        let inputSupply = ConverterInputSupply(buffer: inputBuffer)
        var conversionError: NSError?
        let status = activeConverter.convert(to: outputBuffer, error: &conversionError) { _, inputStatus in
            inputSupply.next(status: inputStatus)
        }
        if status == .error || conversionError != nil {
            throw AudioFrameConverterError.conversionFailed(
                conversionError.map(String.init(describing:)) ?? "AVAudioConverter returned an error"
            )
        }

        let byteCount = Int(outputBuffer.frameLength) * MemoryLayout<Int16>.size
        guard byteCount > 0 else { return [] }
        let outputBuffers = UnsafeMutableAudioBufferListPointer(outputBuffer.mutableAudioBufferList)
        guard let source = outputBuffers.first?.mData,
              Int(outputBuffers.first?.mDataByteSize ?? 0) >= byteCount else {
            throw AudioFrameConverterError.missingOutputData
        }
        pendingBytes.append(
            contentsOf: UnsafeRawBufferPointer(start: source, count: byteCount)
        )
        return emitCompleteFrames()
    }

    public func reset() {
        converter?.reset()
        converter = nil
        inputIdentity = nil
        pendingBytes.removeAll(keepingCapacity: false)
        pendingCaptureNanos = nil
        lastInputEndNanos = nil
        generation &+= 1
    }

    public func requiresDiscontinuity(for format: AudioStreamBasicDescription) -> Bool {
        guard let inputIdentity else { return false }
        return inputIdentity != FormatIdentity(format)
    }

    public func requiresClockDiscontinuity(
        for frame: RealtimeIngressFrame,
        maximumGapNanos: UInt64 = 100_000_000
    ) -> Bool {
        guard let lastInputEndNanos else { return false }
        let timestamp = frame.captureTimestampNanoseconds
        let gap = timestamp >= lastInputEndNanos
            ? timestamp - lastInputEndNanos
            : lastInputEndNanos - timestamp
        return gap > maximumGapNanos
    }

    private func prepareConverter(for inputFormat: AVAudioFormat) throws -> AVAudioConverter {
        let identity = FormatIdentity(inputFormat.streamDescription.pointee)
        if let converter, inputIdentity == identity {
            return converter
        }
        guard let rebuilt = AVAudioConverter(from: inputFormat, to: outputFormat) else {
            throw AudioFrameConverterError.unsupportedInputFormat
        }
        rebuilt.primeMethod = .none
        converter = rebuilt
        inputIdentity = identity
        pendingBytes.removeAll(keepingCapacity: false)
        pendingCaptureNanos = nil
        lastInputEndNanos = nil
        generation &+= 1
        return rebuilt
    }

    private func makeInputBuffer(_ frame: RealtimeIngressFrame) throws -> AVAudioPCMBuffer {
        var streamDescription = frame.format
        guard streamDescription.mFormatID == kAudioFormatLinearPCM,
              streamDescription.mSampleRate > 0,
              streamDescription.mChannelsPerFrame > 0,
              streamDescription.mBytesPerFrame > 0,
              let inputFormat = AVAudioFormat(streamDescription: &streamDescription),
              let firstPlane = frame.planes.first else {
            throw AudioFrameConverterError.unsupportedInputFormat
        }
        let frameCount = firstPlane.bytes.count / Int(streamDescription.mBytesPerFrame)
        guard frameCount > 0,
              let inputBuffer = AVAudioPCMBuffer(
                  pcmFormat: inputFormat,
                  frameCapacity: AVAudioFrameCount(frameCount)
              ) else {
            throw AudioFrameConverterError.invalidInputPlanes
        }

        inputBuffer.frameLength = AVAudioFrameCount(frameCount)
        let destinations = UnsafeMutableAudioBufferListPointer(inputBuffer.mutableAudioBufferList)
        guard destinations.count == frame.planes.count else {
            throw AudioFrameConverterError.invalidInputPlanes
        }
        for index in destinations.indices {
            var destination = destinations[index]
            let plane = frame.planes[index]
            guard let destinationData = destination.mData,
                  plane.bytes.count <= Int(destination.mDataByteSize) else {
                throw AudioFrameConverterError.invalidInputPlanes
            }
            plane.bytes.withUnsafeBytes { source in
                if let sourceAddress = source.baseAddress, !source.isEmpty {
                    destinationData.copyMemory(from: sourceAddress, byteCount: source.count)
                }
            }
            destination.mDataByteSize = UInt32(plane.bytes.count)
            destinations[index] = destination
        }
        return inputBuffer
    }

    private func emitCompleteFrames() -> [ConvertedAudioFrame] {
        var emitted: [ConvertedAudioFrame] = []
        let byteCount = AudioFrame.payloadBytesPerFrame
        while pendingBytes.count >= byteCount, let timestamp = pendingCaptureNanos {
            emitted.append(ConvertedAudioFrame(
                captureMonotonicNanos: timestamp,
                pcmS16LE: Data(pendingBytes.prefix(byteCount))
            ))
            pendingBytes.removeFirst(byteCount)
            let advanced = timestamp.addingReportingOverflow(AudioFrame.durationNanos)
            pendingCaptureNanos = advanced.overflow ? UInt64.max : advanced.partialValue
        }
        if pendingBytes.isEmpty {
            pendingCaptureNanos = nil
        }
        return emitted
    }

    private func updateTimeline(
        _ frame: RealtimeIngressFrame,
        frameCount: AVAudioFrameCount
    ) {
        let roundedSampleRate = frame.format.mSampleRate.rounded()
        guard roundedSampleRate.isFinite, roundedSampleRate >= 1 else {
            lastInputEndNanos = frame.captureTimestampNanoseconds
            return
        }
        let duration = UInt64(frameCount) * 1_000_000_000
            / UInt64(roundedSampleRate)
        let end = frame.captureTimestampNanoseconds.addingReportingOverflow(duration)
        lastInputEndNanos = end.overflow ? UInt64.max : end.partialValue
    }
}
