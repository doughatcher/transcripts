#if os(macOS)
import Accelerate
import AVFoundation

/// Offline reference-based cancellation for the playback copy of a call. The two
/// source recordings stay available for transcription and speaker attribution.
enum CallEchoReduction {
    /// Returns true if the temporary microphone track contains any corrections.
    static func clean(microphone: URL, system: URL, systemOffset: Double, into output: URL) throws -> Bool {
        let mic = try AVAudioFile(forReading: microphone)
        let format = mic.processingFormat
        let rate = format.sampleRate
        let stride = max(1, Int(rate / 8_000))
        let block = max(32, Int(rate * 0.040) / stride) * stride
        // The two captures timestamp their first buffers independently. Allow a
        // little lookahead as well as the loudspeaker's positive acoustic delay.
        let history = Int(rate * 0.30) / stride * stride
        let lookahead = Int(rate * 0.050) / stride * stride
        let reference = try SystemReference(url: system, rate: rate,
                                            startTime: -Double(history) / rate - systemOffset)
        guard let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(block)),
              let channels = buffer.floatChannelData else { throw CocoaError(.fileReadCorruptFile) }
        let cleaned = try AVAudioFile(forWriting: output, settings: format.settings)
        defer { if #available(macOS 15, *) { cleaned.close() } }
        var window = try reference.read(history + lookahead)
        // A direct loudspeaker path plus early reflections. Fit each against
        // what remains after subtracting the previous path.
        var paths = Array(repeating: Array(repeating: EchoPath(), count: 3), count: Int(format.channelCount))
        var changed = false
        while mic.framePosition < mic.length {
            try Task.checkCancellation()
            let remaining = mic.length - mic.framePosition
            try mic.read(into: buffer, frameCount: AVAudioFrameCount(min(Int64(block), remaining)))
            let count = Int(buffer.frameLength)
            guard count > 0 else { throw CocoaError(.fileReadCorruptFile) }
            window += try reference.read(count)
            let coarse = downsample(window, by: stride)
            for channel in paths.indices {
                let samples = UnsafeMutableBufferPointer(start: channels[channel], count: count)
                for path in paths[channel].indices {
                    guard paths[channel][path].subtract(from: samples, reference: window, coarse: coarse,
                                                        stride: stride, canAcquire: count == block) else { break }
                    changed = true
                }
            }
            try cleaned.write(from: buffer)
            window.removeFirst(count)
        }
        return changed
    }

    /// Box-filter before decimating so a fractional delay at full rate still
    /// produces a peak in the coarse search.
    private static func downsample(_ samples: [Float], by stride: Int) -> [Float] {
        let count = samples.count / stride
        guard count > 0 else { return [] }
        let weights = Array(repeating: 1 / Float(stride), count: stride)
        var result = [Float](repeating: 0, count: count)
        vDSP_desamp(samples, vDSP_Stride(stride), weights, &result, vDSP_Length(count), vDSP_Length(stride))
        return result
    }

    private struct EchoPath {
        var lastIndex: Int?
        var lastGain: Float = 0
        var candidateIndex: Int?

        mutating func subtract(from samples: UnsafeMutableBufferPointer<Float>, reference: [Float],
                               coarse: [Float], stride: Int, canAcquire: Bool) -> Bool {
            guard let mic = samples.baseAddress, samples.count >= 2 else { return false }
            let count = vDSP_Length(samples.count)
            var micEnergy: Float = 0
            vDSP_svesq(mic, 1, &micEnergy, count)
            guard micEnergy > Float(count) * 1e-10 else { return false }
            let reducedMic = downsample(Array(samples), by: stride)
            guard reducedMic.count >= 64, coarse.count >= reducedMic.count else { return false }

            // Normalized cross-correlation gives a quiet passage the same
            // chance as a loud one. Refine the peak at the native mic rate.
            let candidates = coarse.count - reducedMic.count + 1
            var products = [Float](repeating: 0, count: candidates)
            vDSP_conv(coarse, 1, reducedMic, 1, &products, 1, vDSP_Length(candidates), vDSP_Length(reducedMic.count))
            var energy = coarse.prefix(reducedMic.count).reduce(0.0) { $0 + Double($1) * Double($1) }
            var bestScore = 0.0
            var peak = 0
            for i in products.indices {
                let dot = Double(products[i])
                let score = dot * dot / max(energy, 1e-12)
                if score > bestScore { bestScore = score; peak = i }
                if i + 1 < candidates {
                    let left = Double(coarse[i]), right = Double(coarse[i + reducedMic.count])
                    energy += right * right - left * left
                }
            }

            return reference.withUnsafeBufferPointer { ref in
                guard let base = ref.baseAddress else { return false }
                let last = ref.count - samples.count
                var bestIndex = 0
                var bestGain: Float = 0
                var explained: Float = 0
                func consider(_ i: Int) {
                    var dot: Float = 0, power: Float = 0
                    vDSP_dotpr(mic, 1, base + i, 1, &dot, count)
                    vDSP_svesq(base + i, 1, &power, count)
                    guard power > Float(count) * 1e-10 else { return }
                    let gain = dot / power
                    guard abs(gain) <= 2 else { return }
                    let fraction = gain * dot / micEnergy
                    if fraction > explained {
                        bestIndex = i; bestGain = gain; explained = fraction
                    }
                }
                let center = min(peak * stride, last)
                for i in max(0, center - stride)...min(last, center + stride) { consider(i) }
                var previousImprovement: Float = 0
                if let lastIndex {
                    consider(lastIndex)
                    var dot: Float = 0, power: Float = 0
                    vDSP_dotpr(mic, 1, base + lastIndex, 1, &dot, count)
                    vDSP_svesq(base + lastIndex, 1, &power, count)
                    // Fraction of mic energy removed by the established path.
                    previousImprovement = (2 * dot * lastGain - power * lastGain * lastGain) / micEnergy
                }

                // Two unrelated voices can briefly match on a vowel. A new
                // path needs either a near-copy or a repeatable delay.
                let confirmed = [lastIndex, candidateIndex].compactMap { $0 }.contains { abs($0 - bestIndex) <= stride * 3 }
                candidateIndex = canAcquire && explained >= 0.50 ? bestIndex : nil
                let convincing = candidateIndex != nil && (explained >= 0.85 || confirmed)
                // During double talk, avoid refitting the local voice. Apply
                // the old path only while it still reduces the residual.
                let similarFitAtAnotherDelay = lastIndex.map { abs($0 - bestIndex) > stride } == true
                    && previousImprovement > 0.92 * explained
                if !convincing || (previousImprovement > 0.015 && (explained < 0.60 || similarFitAtAnotherDelay)) {
                    guard let lastIndex, previousImprovement > 0.015 else { return false }
                    bestIndex = lastIndex
                    bestGain = lastGain
                }
                lastIndex = bestIndex
                lastGain = bestGain

                var negativeGain = -bestGain
                vDSP_vsma(base + bestIndex, 1, &negativeGain, mic, 1, mic, 1, count)
                return true
            }
        }
    }

    /// Decode the system track to mono at the mic's rate. Read just the
    /// reference window needed for each block, padding outside the capture.
    private final class SystemReference {
        private let file: ExtAudioFileRef
        private var leadingSilence: Int

        init(url: URL, rate: Double, startTime: Double) throws {
            var handle: ExtAudioFileRef?
            try Self.check(ExtAudioFileOpenURL(url as CFURL, &handle))
            guard let handle else { throw CocoaError(.fileReadCorruptFile) }
            do {
                guard let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate,
                                                 channels: 1, interleaved: true) else {
                    throw CocoaError(.fileReadCorruptFile)
                }
                let size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
                try Self.check(ExtAudioFileSetProperty(handle, kExtAudioFileProperty_ClientDataFormat,
                                                      size, format.streamDescription))
                if startTime > 0 {
                    var native = AudioStreamBasicDescription()
                    var nativeSize = size
                    try Self.check(ExtAudioFileGetProperty(handle, kExtAudioFileProperty_FileDataFormat,
                                                          &nativeSize, &native))
                    try Self.check(ExtAudioFileSeek(handle, Int64((startTime * native.mSampleRate).rounded())))
                }
            } catch {
                ExtAudioFileDispose(handle)
                throw error
            }
            file = handle
            leadingSilence = Int((max(0, -startTime) * rate).rounded())
        }

        deinit { ExtAudioFileDispose(file) }

        func read(_ count: Int) throws -> [Float] {
            var data = [Float](repeating: 0, count: count)
            let silent = min(leadingSilence, count)
            leadingSilence -= silent
            try data.withUnsafeMutableBufferPointer { samples in
                var cursor = silent
                while cursor < count {
                    var frames = UInt32(count - cursor)
                    var buffers = AudioBufferList(mNumberBuffers: 1, mBuffers: AudioBuffer(
                        mNumberChannels: 1, mDataByteSize: frames * UInt32(MemoryLayout<Float>.size),
                        mData: samples.baseAddress! + cursor))
                    try Self.check(ExtAudioFileRead(file, &frames, &buffers))
                    if frames == 0 { break }
                    cursor += Int(frames)
                }
            }
            return data
        }

        private static func check(_ status: OSStatus) throws {
            if status != noErr { throw NSError(domain: NSOSStatusErrorDomain, code: Int(status)) }
        }
    }
}
#endif
