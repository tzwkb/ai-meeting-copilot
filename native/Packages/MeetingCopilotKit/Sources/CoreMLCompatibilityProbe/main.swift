import CoreML
import CryptoKit
import Darwin
import Foundation

private struct Arguments {
    let model: URL
    let attestation: URL

    init(_ values: [String]) throws {
        guard values.count == 4,
              values[0] == "--model",
              values[2] == "--attestation" else {
            throw ProbeError.invalidArguments
        }
        model = URL(fileURLWithPath: values[1]).standardizedFileURL
        attestation = URL(fileURLWithPath: values[3]).standardizedFileURL
    }
}

private enum ProbeError: Error {
    case invalidArguments
    case unsupportedPlatform
    case invalidArtifact
    case incompatibleModel
    case outputExists
}

private func sha256(_ url: URL) throws -> String {
    let handle = try FileHandle(forReadingFrom: url)
    defer { try? handle.close() }
    var digest = SHA256()
    while true {
        let data = try handle.read(upToCount: 1_048_576) ?? Data()
        if data.isEmpty { break }
        digest.update(data: data)
    }
    return digest.finalize().map { String(format: "%02x", $0) }.joined()
}

private func artifactIdentity(_ root: URL) throws -> String {
    let manifestURL = root.appendingPathComponent("artifact-manifest.json")
    let value = try JSONSerialization.jsonObject(with: Data(contentsOf: manifestURL))
    guard let object = value as? [String: Any],
          Set(object.keys) == ["schema_version", "artifact", "macho_audit"],
          object["schema_version"] as? Int == 1,
          let artifact = object["artifact"] as? [String: Any],
          let distribution = artifact["distribution_zip"] as? [String: Any],
          let expectedSize = distribution["size"] as? Int,
          let expectedHash = distribution["sha256"] as? String else {
        throw ProbeError.invalidArtifact
    }
    let archive = root.appendingPathComponent("distribution.zip")
    let size = try archive.resourceValues(forKeys: [.fileSizeKey]).fileSize
    guard size == expectedSize, try sha256(archive) == expectedHash else {
        throw ProbeError.invalidArtifact
    }
    return expectedHash
}

private func modelURL(_ artifactRoot: URL) throws -> URL {
    let extracted = artifactRoot.appendingPathComponent("extracted", isDirectory: true)
    guard let enumerator = FileManager.default.enumerator(
        at: extracted,
        includingPropertiesForKeys: [.isDirectoryKey],
        options: [.skipsHiddenFiles]
    ) else {
        throw ProbeError.invalidArtifact
    }
    let candidates = enumerator.compactMap { value -> URL? in
        guard let url = value as? URL else { return nil }
        return ["mlmodel", "mlpackage", "mlmodelc"].contains(url.pathExtension) ? url : nil
    }
    guard candidates.count == 1 else { throw ProbeError.invalidArtifact }
    return candidates[0]
}

private func inputProvider(for description: MLModelDescription) throws -> MLFeatureProvider {
    var values: [String: MLFeatureValue] = [:]
    for (name, feature) in description.inputDescriptionsByName {
        switch feature.type {
        case .multiArray:
            guard let constraint = feature.multiArrayConstraint else {
                throw ProbeError.incompatibleModel
            }
            let array = try MLMultiArray(shape: constraint.shape, dataType: constraint.dataType)
            for index in 0..<array.count { array[index] = 0 }
            values[name] = MLFeatureValue(multiArray: array)
        case .int64:
            values[name] = MLFeatureValue(int64: 0)
        case .double:
            values[name] = MLFeatureValue(double: 0)
        case .string:
            values[name] = MLFeatureValue(string: "")
        default:
            throw ProbeError.incompatibleModel
        }
    }
    return try MLDictionaryFeatureProvider(dictionary: values)
}

private func schemaHash(_ description: MLModelDescription) throws -> String {
    let rows = description.outputDescriptionsByName.keys.sorted().map { name -> [String: Any] in
        let feature = description.outputDescriptionsByName[name]!
        var row: [String: Any] = ["name": name, "type": feature.type.rawValue]
        if let constraint = feature.multiArrayConstraint {
            row["shape"] = constraint.shape.map(\.intValue)
            row["data_type"] = constraint.dataType.rawValue
        }
        return row
    }
    let data = try JSONSerialization.data(withJSONObject: rows, options: [.sortedKeys])
    return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

private func validateSchema(_ description: MLModelDescription) throws {
    guard !description.inputDescriptionsByName.isEmpty,
          description.outputDescriptionsByName.count == 1,
          description.inputDescriptionsByName.values.allSatisfy({ $0.type == .multiArray }),
          let output = description.outputDescriptionsByName.values.first,
          output.type == .multiArray,
          let constraint = output.multiArrayConstraint,
          !constraint.shape.isEmpty,
          constraint.shape.allSatisfy({ $0.intValue > 0 }) else {
        throw ProbeError.incompatibleModel
    }
}

private func osBuild() throws -> String {
    var size = 0
    guard sysctlbyname("kern.osversion", nil, &size, nil, 0) == 0, size > 1 else {
        throw ProbeError.unsupportedPlatform
    }
    var value = [CChar](repeating: 0, count: size)
    guard sysctlbyname("kern.osversion", &value, &size, nil, 0) == 0 else {
        throw ProbeError.unsupportedPlatform
    }
    return String(cString: value)
}

private func run() throws {
    let arguments = try Arguments(Array(CommandLine.arguments.dropFirst()))
    let version = ProcessInfo.processInfo.operatingSystemVersion
    guard version.majorVersion == 14, version.minorVersion == 2 else {
        throw ProbeError.unsupportedPlatform
    }
#if !arch(arm64)
    throw ProbeError.unsupportedPlatform
#endif
    guard !FileManager.default.fileExists(atPath: arguments.attestation.path) else {
        throw ProbeError.outputExists
    }
    let inputHash = try artifactIdentity(arguments.model)
    let source = try modelURL(arguments.model)
    let compiled: URL
    if source.pathExtension == "mlmodelc" {
        compiled = source
    } else {
        compiled = try MLModel.compileModel(at: source)
    }
    let configuration = MLModelConfiguration()
    configuration.computeUnits = .all
    let model = try MLModel(contentsOf: compiled, configuration: configuration)
    try validateSchema(model.modelDescription)
    let provider = try inputProvider(for: model.modelDescription)
    _ = try model.prediction(from: provider)
    let outputHash = try schemaHash(model.modelDescription)
    let osVersion = "\(version.majorVersion).\(version.minorVersion).\(version.patchVersion)"
    let value: [String: Any] = [
        "schema_version": 1,
        "os": "macOS",
        "os_version": osVersion,
        "os_build": try osBuild(),
        "input_artifact_sha256": inputHash,
        "compile_status": "passed",
        "load_status": "passed",
        "inference_status": "passed",
        "output_schema_sha256": outputHash,
    ]
    let data = try JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys])
    try data.write(to: arguments.attestation, options: [.atomic, .withoutOverwriting])
}

do {
    try run()
} catch {
    FileHandle.standardError.write(Data("Core ML compatibility probe failed\n".utf8))
    exit(2)
}
