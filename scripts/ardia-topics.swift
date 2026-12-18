// swiftc -O -framework NaturalLanguage scripts/ardia-topics.swift -o scripts/ardia-topics
import Foundation
import NaturalLanguage

// Only use the local model. Never request an asset download.
guard #available(macOS 11.0, *),
      let model = NLEmbedding.sentenceEmbedding(for: .english) else {
    exit(1)
}

let input = FileHandle.standardInput.readDataToEndOfFile()
let titles = try JSONDecoder().decode([String].self, from: input)
let vectors = titles.map { title -> [Double]? in
    guard let vector = model.vector(for: title) else { return nil }
    let norm = sqrt(vector.reduce(0.0) { $0 + $1 * $1 })
    guard norm.isFinite, norm > 0 else { return nil }
    return vector.map { $0 / norm }
}
FileHandle.standardOutput.write(try JSONEncoder().encode(vectors))
